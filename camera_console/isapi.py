"""Thread-safe Hikvision ISAPI client with Digest auth and PTZ safety stop."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import hashlib
import http.client
import os
import queue
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from .config import (
    AppConfig,
    CAPS_CACHE_TTL_SEC,
    CONTINUOUS_SAFETY_TIMEOUT_SEC,
    DANGEROUS_PRESET_ID,
    DEFAULT_SPECIAL_PRESETS,
    FORBIDDEN_ENDPOINTS,
    allowed_streams_for_channel,
    format_stream_label,
    stream_labels_for_channel,
)
from .xml_utils import (
    NS,
    parse_bool_caps_xml,
    parse_field_detection_xml,
    parse_line_detection_xml,
    parse_motion_detection_xml,
    parse_stream_capabilities_xml,
    parse_xml,
    patch_field_detection_xml,
    patch_line_detection_xml,
    patch_motion_detection_xml,
    patch_stream_video_xml,
    redact,
    safe_bool_str,
    safe_enum,
    safe_int,
    set_xml_tag_text,
    xml_tag_int,
    xml_tag_text,
)


_DIGEST_PAIR_RE = re.compile(r'(\w+)=(?:"([^"]*)"|([^\s,]+))')
_STATUS_STR_RE = re.compile(r"<statusString>([^<]+)</statusString>")
_SUB_STATUS_RE = re.compile(r"<subStatusCode>([^<]+)</subStatusCode>")
_POOL_MAX_SIZE = 6
_POOL_IDLE_TTL_SEC = 25.0


def _parse_digest_challenge(header: str) -> Dict[str, str]:
    params: Dict[str, str] = {}
    if not header or not header.lower().startswith("digest "):
        return params
    rest = header[7:]
    for match in _DIGEST_PAIR_RE.finditer(rest):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        params[key] = val
    return params


def _build_digest_header(
    method: str,
    uri: str,
    username: str,
    password: str,
    challenge: Dict[str, str],
    nc_int: int,
) -> str:
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    opaque = challenge.get("opaque", "")
    qop_raw = challenge.get("qop", "")
    qop_opts = [p.strip() for p in qop_raw.split(",") if p.strip()]
    qop = "auth" if "auth" in qop_opts else ""
    nc = f"{nc_int:08x}"
    cnonce = os.urandom(8).hex()

    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode("utf-8")).hexdigest()
    if qop:
        response = hashlib.md5(
            f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode("utf-8")
        ).hexdigest()
    else:
        response = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
    ]
    if opaque:
        parts.append(f'opaque="{opaque}"')
    if qop:
        parts.append(f"qop={qop}")
        parts.append(f"nc={nc}")
        parts.append(f'cnonce="{cnonce}"')
    return "Digest " + ", ".join(parts)


def _extract_http_error_text(raw: bytes, reason: str) -> str:
    if not raw:
        return reason
    raw_txt = raw.decode("utf-8", errors="replace")
    m_str = _STATUS_STR_RE.search(raw_txt)
    m_sub = _SUB_STATUS_RE.search(raw_txt)
    if m_str or m_sub:
        parts = [
            p
            for p in (
                m_str.group(1) if m_str else "",
                m_sub.group(1) if m_sub else "",
            )
            if p
        ]
        return " / ".join(parts)
    return raw_txt.strip()[:240] or reason


class HikISAPI:
    def __init__(self, cfg: AppConfig) -> None:
        self.host = cfg.host
        self.http_port = cfg.http_port
        self.username = cfg.username
        self.password = cfg.password
        self.channel = cfg.channel
        self.base_url = f"http://{self.host}:{self.http_port}"
        self._lock = threading.Lock()
        self._config_gen = 0
        self._tls = threading.local()
        self._auth_lock = threading.Lock()
        self._digest_challenge: Optional[Dict[str, str]] = None
        self._digest_nc: int = 0
        self._digest_gen: int = -1
        self._pool: "queue.LifoQueue[Tuple[float, http.client.HTTPConnection]]" = (
            queue.LifoQueue(maxsize=_POOL_MAX_SIZE)
        )
        self._executor: Optional[ThreadPoolExecutor] = None
        self._executor_lock = threading.Lock()
        self._caps_cache: Optional[Dict[str, Any]] = None
        self._caps_ts: float = 0.0
        self._device_info_cache: Optional[Dict[str, str]] = None
        self._device_info_ts: float = 0.0
        self._stream_caps_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._bool_caps_cache: Dict[str, Tuple[float, Tuple[List[str], List[str]]]] = {}
        self._ptz_lock = threading.Lock()
        self._ptz_cache: Optional[Dict[str, Any]] = None
        self._ptz_ts: float = 0.0
        self._ptz_inflight: Optional[threading.Event] = None
        self._ptz_last_err: Optional[Exception] = None
        self._auto_stop_timer: Optional[threading.Timer] = None
        self._timer_lock = threading.Lock()
        self._moving = False
        self._move_gen = 0

    def _get_executor(self) -> ThreadPoolExecutor:
        if self._executor is None:
            with self._executor_lock:
                if self._executor is None:
                    self._executor = ThreadPoolExecutor(
                        max_workers=6, thread_name_prefix="isapi-io"
                    )
        return self._executor

    def _drain_pool(self) -> None:
        while True:
            try:
                _ts, conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def reconfigure(self, cfg: AppConfig) -> None:
        self._cancel_auto_stop()
        with self._lock:
            self.host = cfg.host
            self.http_port = cfg.http_port
            self.username = cfg.username
            self.password = cfg.password
            self.channel = cfg.channel
            self.base_url = f"http://{self.host}:{self.http_port}"
            self._config_gen += 1
            self._caps_cache = None
            self._caps_ts = 0.0
            self._device_info_cache = None
            self._device_info_ts = 0.0
            self._stream_caps_cache.clear()
            self._bool_caps_cache.clear()
        with self._auth_lock:
            self._digest_challenge = None
            self._digest_nc = 0
            self._digest_gen = -1
        self._drain_pool()
        self._invalidate_ptz_cache()
        with self._timer_lock:
            self._moving = False
            self._move_gen += 1

    def _invalidate_ptz_cache(self) -> None:
        with self._ptz_lock:
            self._ptz_ts = 0.0
            self._ptz_cache = None
            self._ptz_last_err = None

    def prewarm(self) -> None:
        """Warm Digest nonce, capabilities, device info, and PTZ cache asynchronously."""
        with self._lock:
            if not self.host or not self.password:
                return

        def _warm() -> None:
            try:
                # First request primes Digest challenge; remaining two reuse it in parallel
                self.get_capabilities()
                pool = self._get_executor()
                f1 = pool.submit(self.get_device_info)
                f2 = pool.submit(self.get_ptz_status)
                f1.result()
                f2.result()
            except Exception:
                pass

        threading.Thread(target=_warm, name="isapi-prewarm", daemon=True).start()

    def get_cached_digest_challenge(self) -> Optional[Dict[str, str]]:
        """Return a copy of the cached Digest challenge if fresh for current config."""
        with self._lock:
            gen = self._config_gen
        with self._auth_lock:
            if self._digest_challenge and self._digest_gen == gen:
                return dict(self._digest_challenge)
        return None

    def _acquire_conn(
        self, host: str, port: int, timeout: float
    ) -> Tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        while True:
            try:
                ts, conn = self._pool.get_nowait()
            except queue.Empty:
                break
            if (now - ts) > _POOL_IDLE_TTL_SEC or conn.sock is None:
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            try:
                conn.sock.settimeout(timeout)
                return conn, True
            except OSError:
                try:
                    conn.close()
                except Exception:
                    pass
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        return conn, False

    def _release_conn(
        self, conn: http.client.HTTPConnection, gen: int, reusable: bool
    ) -> None:
        if reusable:
            with self._lock:
                same_gen = self._config_gen == gen
            if same_gen and conn.sock is not None:
                try:
                    self._pool.put_nowait((time.monotonic(), conn))
                    return
                except queue.Full:
                    pass
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _build_opener(
        base_url: str, username: str, password: str
    ) -> urllib.request.OpenerDirector:
        pw_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        pw_mgr.add_password(None, f"{base_url}/", username, password)
        # Always bypass system/env HTTP proxies for direct LAN camera communication.
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPDigestAuthHandler(pw_mgr),
        )

    def _get_thread_opener(
        self, gen: int, base_url: str, username: str, password: str, *, force_new: bool = False
    ) -> urllib.request.OpenerDirector:
        """Maintain one OpenerDirector per thread to avoid HTTPDigestAuthHandler races."""
        cached_gen = getattr(self._tls, "gen", None)
        opener: Optional[urllib.request.OpenerDirector] = getattr(self._tls, "opener", None)
        if force_new or opener is None or cached_gen != gen:
            opener = self._build_opener(base_url, username, password)
            self._tls.gen = gen
            self._tls.opener = opener
        return opener

    def _request(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        content_type: str = "application/xml; charset=utf-8",
        timeout: float = 4.5,
    ) -> Tuple[int, str, bytes]:
        with self._lock:
            if not self.host or not self.password:
                raise RuntimeError("尚未配置摄像头连接信息，请先在「设备」面板完成配置")
            host = self.host
            port = self.http_port
            username = self.username
            password = self.password
            gen = self._config_gen

        base_headers: Dict[str, str] = {"Connection": "keep-alive"}
        if body is not None:
            base_headers["Content-Type"] = content_type

        def do_once(
            challenge: Optional[Dict[str, str]], nc_val: int, allow_pool: bool
        ) -> Tuple[int, str, bytes, str, str]:
            conn, from_pool = (
                self._acquire_conn(host, port, timeout)
                if allow_pool
                else (http.client.HTTPConnection(host, port, timeout=timeout), False)
            )
            reusable = False
            try:
                req_headers = dict(base_headers)
                if challenge:
                    req_headers["Authorization"] = _build_digest_header(
                        method, path, username, password, challenge, nc_val
                    )
                if conn.sock is None:
                    conn.connect()
                    if conn.sock is not None:
                        try:
                            conn.sock.setsockopt(
                                socket.IPPROTO_TCP, socket.TCP_NODELAY, 1
                            )
                        except OSError:
                            pass
                conn.request(method, path, body=body, headers=req_headers)
                resp = conn.getresponse()
                raw = resp.read()
                ctype = resp.getheader("Content-Type", "")
                www_auth = resp.getheader("WWW-Authenticate", "")
                conn_hdr = (resp.getheader("Connection") or "").lower()
                reusable = (not resp.will_close) and (conn_hdr != "close")
                return resp.status, ctype, raw, www_auth, resp.reason
            except (
                http.client.RemoteDisconnected,
                http.client.BadStatusLine,
                http.client.CannotSendRequest,
                BrokenPipeError,
                ConnectionResetError,
            ):
                if from_pool:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    return do_once(challenge, nc_val, allow_pool=False)
                raise
            finally:
                self._release_conn(conn, gen, reusable)

        def get_challenge_and_nc() -> Tuple[Optional[Dict[str, str]], int]:
            with self._auth_lock:
                if self._digest_challenge and self._digest_gen == gen:
                    self._digest_nc += 1
                    return dict(self._digest_challenge), self._digest_nc
            return None, 1

        try:
            challenge, nc_val = get_challenge_and_nc()
            status, ctype, raw, www_auth, reason = do_once(
                challenge, nc_val, allow_pool=True
            )
            if status == 401 and www_auth:
                new_challenge = _parse_digest_challenge(www_auth)
                if new_challenge:
                    with self._auth_lock:
                        self._digest_challenge = new_challenge
                        self._digest_nc = 1
                        self._digest_gen = gen
                        next_nc = 1
                    status, ctype, raw, _www2, reason = do_once(
                        new_challenge, next_nc, allow_pool=True
                    )
            if 200 <= status < 300:
                return status, ctype, raw
            err_body = _extract_http_error_text(raw, reason)
            raise RuntimeError(
                redact(
                    f"Camera HTTP {status} on {method} {path}: {err_body}",
                    password,
                )
            )
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(
                redact(f"Camera request failed ({path}): {exc}", password)
            ) from exc

    def _get_xml(self, path: str, timeout: float = 4.0) -> Tuple[str, ET.Element]:
        _, _, raw = self._request("GET", path, timeout=timeout)
        return parse_xml(raw)

    def _get_xml_root(self, path: str, timeout: float = 4.0) -> ET.Element:
        _, _, raw = self._request("GET", path, timeout=timeout)
        try:
            return ET.fromstring(raw)
        except ET.ParseError:
            return ET.fromstring(raw.decode("utf-8", errors="replace"))

    def _put_xml(self, path: str, text: str, timeout: float = 4.0) -> None:
        self._request("PUT", path, body=text.encode("utf-8"), timeout=timeout)

    def _patch_xml(
        self,
        path: str,
        mutate: Callable[[str], str],
        timeout: float = 4.0,
    ) -> None:
        raw_text, _ = self._get_xml(path, timeout=min(timeout, 3.5))
        updated = mutate(raw_text)
        self._put_xml(path, updated, timeout=timeout)

    def _put_xml_field(
        self,
        path: str,
        tag: str,
        value: str,
        after_marker: Optional[str] = None,
    ) -> None:
        self._patch_xml(
            path,
            lambda txt: set_xml_tag_text(txt, tag, value, after_marker=after_marker),
        )

    def _parse_bool_caps(
        self, path: str, force: bool = False
    ) -> Tuple[List[str], List[str]]:
        now = time.monotonic()
        if not force:
            cached = self._bool_caps_cache.get(path)
            if cached and (now - cached[0]) < CAPS_CACHE_TTL_SEC:
                return list(cached[1][0]), list(cached[1][1])
        _, root = self._get_xml(path, timeout=3.5)
        parsed = parse_bool_caps_xml(root)
        self._bool_caps_cache[path] = (now, parsed)
        return list(parsed[0]), list(parsed[1])

    # ------------------------------------------------------------------
    # Device & Capabilities
    # ------------------------------------------------------------------

    def get_device_info(self, force: bool = False) -> Dict[str, str]:
        now = time.monotonic()
        if (
            not force
            and self._device_info_cache
            and (now - self._device_info_ts) < CAPS_CACHE_TTL_SEC
        ):
            return dict(self._device_info_cache)
        _, root = self._get_xml("/ISAPI/System/deviceInfo")
        info = {
            "deviceName": xml_tag_text(root, "h:deviceName"),
            "model": xml_tag_text(root, "h:model"),
            "serialNumber": xml_tag_text(root, "h:serialNumber"),
            "macAddress": xml_tag_text(root, "h:macAddress"),
            "firmwareVersion": xml_tag_text(root, "h:firmwareVersion"),
            "firmwareReleasedDate": xml_tag_text(root, "h:firmwareReleasedDate"),
            "deviceType": xml_tag_text(root, "h:deviceType"),
        }
        self._device_info_cache = info
        self._device_info_ts = now
        return dict(info)

    def get_info_bundle(self) -> Dict[str, Any]:
        """Fetch device info, capabilities, PTZ status, and streams in parallel."""
        pool = self._get_executor()
        f_dev = pool.submit(self.get_device_info)
        f_caps = pool.submit(self.get_capabilities)
        f_ptz = pool.submit(self.get_ptz_status)
        f_streams = pool.submit(self.get_streams)
        return {
            "device": f_dev.result(),
            "capabilities": f_caps.result(),
            "ptz": f_ptz.result(),
            "streams": f_streams.result(),
        }

    def get_capabilities(self, force: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        if not force and self._caps_cache and (now - self._caps_ts) < CAPS_CACHE_TTL_SEC:
            return self._caps_cache
        _, root = self._get_xml(f"/ISAPI/PTZCtrl/channels/{self.channel}/capabilities")

        def range_of(parent_path: str, tag: str, dmin: int, dmax: int) -> Tuple[int, int]:
            lo = xml_tag_text(root, f"{parent_path}/{tag}/h:Min", str(dmin))
            hi = xml_tag_text(root, f"{parent_path}/{tag}/h:Max", str(dmax))
            try:
                return int(lo), int(hi)
            except ValueError:
                return dmin, dmax

        x_min, x_max = range_of("h:AbsolutePanTiltPositionSpace", "h:XRange", 0, 3600)
        y_min, y_max = range_of("h:AbsolutePanTiltPositionSpace", "h:YRange", 0, 900)
        z_min, z_max = range_of("h:AbsoluteZoomPositionSpace", "h:ZRange", 10, 40)

        special_el = root.find("h:PresetNameCap/h:specialNo", namespaces=NS)
        special_ids = set(DEFAULT_SPECIAL_PRESETS)
        if special_el is not None and special_el.attrib.get("opt"):
            parsed = {
                int(part.strip())
                for part in special_el.attrib["opt"].split(",")
                if part.strip().isdigit()
            }
            if parsed:
                # Always preserve built-in protected presets (e.g. 94 reboot)
                special_ids |= parsed

        max_preset_num = xml_tag_int(root, "h:maxPresetNum", 300)
        max_name_el = root.find("h:PresetNameCap/h:maxPresetNameLen", namespaces=NS)
        max_name_len = 20
        if max_name_el is not None:
            try:
                max_name_len = max(1, int(max_name_el.attrib.get("max", "20")))
            except ValueError:
                max_name_len = 20

        caps = {
            "pan_min": x_min,
            "pan_max": x_max,
            "tilt_min": y_min,
            "tilt_max": y_max,
            "zoom_min": z_min,
            "zoom_max": z_max,
            "max_preset_num": max_preset_num,
            "max_preset_name_len": max_name_len,
            "max_patrol_num": xml_tag_int(root, "h:maxPatrolNum", 8),
            "max_pattern_num": xml_tag_int(root, "h:maxPatternNum", 0),
            "support_3d_pos": xml_tag_text(root, "h:isSupportPosition3D") == "true",
            "support_limits": xml_tag_text(root, "h:isSpportPtzlimiteds") == "true",
            "special_preset_ids": sorted(special_ids),
        }
        self._caps_cache = caps
        self._caps_ts = now
        return caps

    def get_streams(self) -> List[Dict[str, Any]]:
        _, root = self._get_xml("/ISAPI/Streaming/channels")
        labels = stream_labels_for_channel(self.channel)
        allowed = allowed_streams_for_channel(self.channel)
        streams: List[Dict[str, Any]] = []
        for ch in root.findall("h:StreamingChannel", namespaces=NS):
            sid = xml_tag_text(ch, "h:id")
            if sid not in labels:
                continue
            width = xml_tag_text(ch, "h:Video/h:videoResolutionWidth")
            height = xml_tag_text(ch, "h:Video/h:videoResolutionHeight")
            fps_val = round(xml_tag_int(ch, "h:Video/h:maxFrameRate", 0) / 100.0, 1)
            qct = xml_tag_text(ch, "h:Video/h:videoQualityControlType") or "CBR"
            cbr = xml_tag_text(ch, "h:Video/h:constantBitRate")
            vbr = xml_tag_text(ch, "h:Video/h:vbrUpperCap")
            bitrate = (vbr if qct.upper() == "VBR" and vbr else cbr) or vbr
            streams.append(
                {
                    "id": sid,
                    "label": format_stream_label(sid, width, height, self.channel),
                    "enabled": xml_tag_text(ch, "h:enabled") == "true",
                    "codec": xml_tag_text(ch, "h:Video/h:videoCodecType"),
                    "width": width,
                    "height": height,
                    "max_fps": fps_val,
                    "bitrate_kbps": bitrate,
                    "quality_control": qct,
                    "h264_profile": xml_tag_text(ch, "h:Video/h:H264Profile"),
                    "gov_length": xml_tag_int(ch, "h:Video/h:GovLength", 25),
                }
            )
        order = {sid: idx for idx, sid in enumerate(allowed)}
        streams.sort(key=lambda s: order.get(s["id"], 99))
        return streams

    def get_stream_capabilities(
        self, stream_id: str, force: bool = False
    ) -> Dict[str, Any]:
        allowed = allowed_streams_for_channel(self.channel)
        if stream_id not in allowed:
            raise ValueError(f"不支持的码流: {stream_id}")
        now = time.monotonic()
        if not force:
            cached = self._stream_caps_cache.get(stream_id)
            if cached and (now - cached[0]) < CAPS_CACHE_TTL_SEC:
                return dict(cached[1])
        _, root = self._get_xml(f"/ISAPI/Streaming/channels/{stream_id}/capabilities")
        caps = parse_stream_capabilities_xml(root)
        caps["stream_id"] = stream_id
        self._stream_caps_cache[stream_id] = (now, caps)
        return dict(caps)

    def update_stream_video(
        self, stream_id: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        allowed = allowed_streams_for_channel(self.channel)
        if stream_id not in allowed:
            raise ValueError(f"不支持的码流: {stream_id}")
        caps = self.get_stream_capabilities(stream_id)
        updates: Dict[str, Any] = {}

        if "width" in payload or "height" in payload:
            w = safe_int(payload.get("width"), 160, 7680, "width")
            h = safe_int(payload.get("height"), 120, 4320, "height")
            valid_pairs = {(r["width"], r["height"]) for r in caps["resolutions"]}
            if valid_pairs and (w, h) not in valid_pairs:
                opts = ", ".join(f"{r['width']}×{r['height']}" for r in caps["resolutions"])
                raise ValueError(f"码流 {stream_id} 不支持 {w}×{h}，仅支持：{opts}")
            updates["width"] = w
            updates["height"] = h

        if "codec" in payload:
            codec_opts = caps["codecs"] or ["H.264", "H.265"]
            updates["codec"] = safe_enum(payload["codec"], codec_opts, "codec")

        if "quality_control" in payload:
            qct_opts = caps["quality_control_types"] or ["CBR", "VBR"]
            updates["quality_control"] = safe_enum(
                payload["quality_control"], qct_opts, "quality_control"
            )

        if "bitrate_kbps" in payload:
            br_min = int(caps.get("bitrate_min", 32))
            br_max = int(caps.get("bitrate_max", 16384))
            updates["bitrate_kbps"] = safe_int(
                payload["bitrate_kbps"], br_min, br_max, "bitrate_kbps"
            )

        if "max_fps" in payload:
            fps_opts = caps["fps_options"] or [25.0, 20.0, 15.0, 10.0, 6.0]
            try:
                req_fps = float(payload["max_fps"])
            except (TypeError, ValueError) as exc:
                raise ValueError("无效的帧率 max_fps") from exc
            nearest = min(fps_opts, key=lambda x: abs(x - req_fps))
            updates["max_frame_rate_raw"] = int(round(nearest * 100))

        if "h264_profile" in payload and payload["h264_profile"]:
            prof_opts = caps["h264_profiles"] or ["Baseline", "Main", "High"]
            updates["h264_profile"] = safe_enum(
                payload["h264_profile"], prof_opts, "h264_profile"
            )

        if updates:
            self._patch_xml(
                f"/ISAPI/Streaming/channels/{stream_id}",
                lambda txt: patch_stream_video_xml(txt, updates),
            )

        streams = self.get_streams()
        current = next((s for s in streams if s["id"] == stream_id), None)
        return {
            "stream_id": stream_id,
            "stream": current,
            "streams": streams,
            "capabilities": caps,
        }

    # ------------------------------------------------------------------
    # PTZ & Presets
    # ------------------------------------------------------------------

    def get_ptz_status(self, max_age_sec: float = 0.0) -> Dict[str, Any]:
        now = time.monotonic()
        wait_ev: Optional[threading.Event] = None
        with self._ptz_lock:
            if (
                max_age_sec > 0
                and self._ptz_cache is not None
                and (now - self._ptz_ts) <= max_age_sec
            ):
                snap = dict(self._ptz_cache)
                with self._timer_lock:
                    snap["moving"] = self._moving
                return snap
            if self._ptz_inflight is not None:
                wait_ev = self._ptz_inflight
            else:
                self._ptz_inflight = threading.Event()
                self._ptz_last_err = None

        if wait_ev is not None:
            wait_ev.wait(timeout=3.5)
            with self._ptz_lock:
                if self._ptz_cache is not None and self._ptz_ts > 0:
                    snap = dict(self._ptz_cache)
                    with self._timer_lock:
                        snap["moving"] = self._moving
                    return snap
                if self._ptz_last_err is not None:
                    raise self._ptz_last_err

        try:
            root = self._get_xml_root(
                f"/ISAPI/PTZCtrl/channels/{self.channel}/status", timeout=3.0
            )
            elev = xml_tag_int(root, "h:AbsoluteHigh/h:elevation", 0)
            azim = xml_tag_int(root, "h:AbsoluteHigh/h:azimuth", 0)
            zoom = xml_tag_int(root, "h:AbsoluteHigh/h:absoluteZoom", 10)
            with self._timer_lock:
                moving = self._moving
            data = {
                "azimuth_raw": azim,
                "elevation_raw": elev,
                "zoom_raw": zoom,
                "azimuth_deg": round(azim / 10.0, 1),
                "elevation_deg": round(elev / 10.0, 1),
                "zoom_x": round(zoom / 10.0, 1),
                "moving": moving,
            }
            with self._ptz_lock:
                self._ptz_cache = data
                self._ptz_ts = time.monotonic()
                self._ptz_last_err = None
            return dict(data)
        except Exception as exc:
            with self._ptz_lock:
                self._ptz_last_err = exc
            raise
        finally:
            with self._ptz_lock:
                ev = self._ptz_inflight
                self._ptz_inflight = None
                if ev is not None:
                    ev.set()

    def get_ptz_status_swr(
        self, stale_ttl_sec: float = 4.0, refresh_after_sec: float = 0.8
    ) -> Dict[str, Any]:
        """Stale-while-revalidate PTZ status for non-blocking UI polling."""
        now = time.monotonic()
        trigger_refresh = False
        with self._ptz_lock:
            if self._ptz_cache is not None and self._ptz_ts > 0:
                age = now - self._ptz_ts
                if age <= stale_ttl_sec:
                    snap = dict(self._ptz_cache)
                    if age >= refresh_after_sec and self._ptz_inflight is None:
                        trigger_refresh = True
                    with self._timer_lock:
                        snap["moving"] = self._moving
                    if trigger_refresh:
                        self._get_executor().submit(self._refresh_ptz_quiet)
                    return snap
        return self.get_ptz_status(max_age_sec=0.3)

    def _refresh_ptz_quiet(self) -> None:
        try:
            self.get_ptz_status(max_age_sec=0.0)
        except Exception:
            pass

    def _validate_preset_id(
        self, preset_id: Any, *, action: str, allow_special: bool = False
    ) -> Tuple[int, Dict[str, Any]]:
        caps = self.get_capabilities()
        try:
            pid = int(preset_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("无效的预置位编号") from exc
        max_num = caps["max_preset_num"]
        if pid < 1 or pid > max_num:
            raise ValueError(f"预置位编号必须在 1–{max_num} 之间")
        if not allow_special and pid in set(caps["special_preset_ids"]):
            raise ValueError(f"编号 {pid} 是设备内置指令预置位，禁止{action}")
        return pid, caps

    def get_presets(self) -> Dict[str, Any]:
        caps = self.get_capabilities()
        special_ids = set(caps["special_preset_ids"])
        _, root = self._get_xml(f"/ISAPI/PTZCtrl/channels/{self.channel}/presets")
        user_presets: List[Dict[str, Any]] = []
        special_presets: List[Dict[str, Any]] = []
        for p in root.findall("h:PTZPreset", namespaces=NS):
            pid_str = xml_tag_text(p, "h:id")
            if not pid_str.isdigit():
                continue
            pid = int(pid_str)
            item = {
                "id": pid,
                "name": xml_tag_text(p, "h:presetName", f"预置位 {pid}"),
                "enabled": xml_tag_text(p, "h:enabled", "false") == "true",
                "azimuth_deg": round(
                    xml_tag_int(p, "h:AbsoluteHigh/h:azimuth", 0) / 10.0, 1
                ),
                "elevation_deg": round(
                    xml_tag_int(p, "h:AbsoluteHigh/h:elevation", 0) / 10.0, 1
                ),
                "zoom_x": round(
                    xml_tag_int(p, "h:AbsoluteHigh/h:absoluteZoom", 10) / 10.0, 1
                ),
                "dangerous": pid == DANGEROUS_PRESET_ID,
            }
            if pid in special_ids:
                special_presets.append(item)
            else:
                user_presets.append(item)
        user_presets.sort(key=lambda x: x["id"])
        special_presets.sort(key=lambda x: x["id"])
        return {
            "user_presets": user_presets,
            "special_presets": special_presets,
            "max_preset_num": caps["max_preset_num"],
            "max_preset_name_len": caps["max_preset_name_len"],
        }

    def _cancel_auto_stop(self) -> None:
        with self._timer_lock:
            if self._auto_stop_timer is not None:
                self._auto_stop_timer.cancel()
                self._auto_stop_timer = None

    def _send_continuous_xml(
        self, pan: int, tilt: int, zoom: int, timeout: float = 3.0
    ) -> None:
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f"<PTZData><pan>{pan}</pan><tilt>{tilt}</tilt><zoom>{zoom}</zoom></PTZData>"
        )
        self._put_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/continuous", xml, timeout=timeout
        )

    def continuous_move(
        self, pan: int, tilt: int, zoom: int, duration_ms: Optional[int] = None
    ) -> None:
        pan = safe_int(pan, -100, 100, "pan")
        tilt = safe_int(tilt, -100, 100, "tilt")
        zoom = safe_int(zoom, -100, 100, "zoom")
        self._cancel_auto_stop()

        if pan == 0 and tilt == 0 and zoom == 0:
            self.stop_move()
            return

        with self._timer_lock:
            self._move_gen += 1
            my_gen = self._move_gen

        self._send_continuous_xml(pan, tilt, zoom)
        self._invalidate_ptz_cache()
        if duration_ms is not None:
            delay = max(
                0.05, min(CONTINUOUS_SAFETY_TIMEOUT_SEC, float(duration_ms) / 1000.0)
            )
        else:
            delay = CONTINUOUS_SAFETY_TIMEOUT_SEC

        def auto_stop() -> None:
            with self._timer_lock:
                if self._move_gen != my_gen:
                    return
            try:
                self._send_continuous_xml(0, 0, 0)
            except Exception:
                pass
            finally:
                with self._timer_lock:
                    if self._move_gen == my_gen:
                        self._moving = False
                        self._auto_stop_timer = None

        timer = threading.Timer(delay, auto_stop)
        timer.daemon = True
        with self._timer_lock:
            if self._move_gen != my_gen:
                return
            self._moving = True
            self._auto_stop_timer = timer
        timer.start()

    def stop_move(self, timeout: float = 3.0) -> None:
        self._cancel_auto_stop()
        with self._timer_lock:
            self._move_gen += 1
        try:
            self._send_continuous_xml(0, 0, 0, timeout=timeout)
        finally:
            self._invalidate_ptz_cache()
            with self._timer_lock:
                self._moving = False

    def absolute_move(
        self, azimuth_deg: float, elevation_deg: float, zoom_x: float
    ) -> Dict[str, float]:
        caps = self.get_capabilities()
        az = safe_int(
            float(azimuth_deg) * 10.0, caps["pan_min"], caps["pan_max"], "azimuth"
        )
        el = safe_int(
            float(elevation_deg) * 10.0, caps["tilt_min"], caps["tilt_max"], "elevation"
        )
        zm = safe_int(
            float(zoom_x) * 10.0, caps["zoom_min"], caps["zoom_max"], "zoom"
        )
        self._cancel_auto_stop()
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<PTZData><AbsoluteHigh>"
            f"<elevation>{el}</elevation>"
            f"<azimuth>{az}</azimuth>"
            f"<absoluteZoom>{zm}</absoluteZoom>"
            "</AbsoluteHigh></PTZData>"
        )
        self._put_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/absolute", xml, timeout=4.0
        )
        self._invalidate_ptz_cache()
        with self._timer_lock:
            self._moving = False
        return {
            "azimuth_deg": az / 10.0,
            "elevation_deg": el / 10.0,
            "zoom_x": zm / 10.0,
        }

    def goto_preset(self, preset_id: int) -> None:
        pid, _ = self._validate_preset_id(preset_id, action="调用", allow_special=True)
        self._cancel_auto_stop()
        with self._timer_lock:
            self._move_gen += 1
        self._request(
            "PUT",
            f"/ISAPI/PTZCtrl/channels/{self.channel}/presets/{pid}/goto",
            body=b"",
            timeout=4.0,
        )
        self._invalidate_ptz_cache()
        with self._timer_lock:
            self._moving = False

    def set_preset(self, preset_id: int, name: str) -> Dict[str, Any]:
        pid, caps = self._validate_preset_id(preset_id, action="覆盖")
        clean_name = (name or f"预置位{pid}").strip()
        if len(clean_name) > caps["max_preset_name_len"]:
            clean_name = clean_name[: caps["max_preset_name_len"]]
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<PTZPreset>"
            "<enabled>true</enabled>"
            f"<id>{pid}</id>"
            f"<presetName>{xml_escape(clean_name)}</presetName>"
            "</PTZPreset>"
        )
        self._put_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/presets/{pid}", xml, timeout=4.0
        )
        return {"id": pid, "name": clean_name}

    def delete_preset(self, preset_id: int) -> None:
        pid, _ = self._validate_preset_id(preset_id, action="删除")
        self._request(
            "DELETE",
            f"/ISAPI/PTZCtrl/channels/{self.channel}/presets/{pid}",
            timeout=4.0,
        )

    def position_3d(
        self, start_x: int, start_y: int, end_x: int, end_y: int
    ) -> Dict[str, int]:
        sx = safe_int(start_x, 0, 255, "start_x")
        sy = safe_int(start_y, 0, 255, "start_y")
        ex = safe_int(end_x, 0, 255, "end_x")
        ey = safe_int(end_y, 0, 255, "end_y")
        self._cancel_auto_stop()
        with self._timer_lock:
            self._move_gen += 1
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<position3D version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            f"<StartPoint><positionX>{sx}</positionX><positionY>{sy}</positionY></StartPoint>"
            f"<EndPoint><positionX>{ex}</positionX><positionY>{ey}</positionY></EndPoint>"
            "</position3D>"
        )
        self._put_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/position3D", xml, timeout=4.0
        )
        self._invalidate_ptz_cache()
        with self._timer_lock:
            self._moving = False
        return {"start_x": sx, "start_y": sy, "end_x": ex, "end_y": ey}

    # ------------------------------------------------------------------
    # Patrols (巡航路径)
    # ------------------------------------------------------------------

    def _validate_patrol_id(self, patrol_id: Any) -> int:
        caps = self.get_capabilities()
        max_patrol = max(1, int(caps.get("max_patrol_num", 8)))
        try:
            pid = int(patrol_id)
        except (TypeError, ValueError) as exc:
            raise ValueError("无效的巡航编号") from exc
        if pid < 1 or pid > max_patrol:
            raise ValueError(f"巡航编号必须在 1–{max_patrol} 之间")
        return pid

    def get_patrols(self) -> List[Dict[str, Any]]:
        _, root = self._get_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/patrols", timeout=3.5
        )
        patrols: List[Dict[str, Any]] = []
        for p in root.findall("h:PTZPatrol", namespaces=NS):
            pid_str = xml_tag_text(p, "h:id")
            if not pid_str.isdigit():
                continue
            seqs: List[Dict[str, int]] = []
            for seq in p.findall("h:PatrolSequenceList/h:PatrolSequence", namespaces=NS):
                preset_id = xml_tag_int(seq, "h:presetID", 0)
                if preset_id <= 0:
                    continue
                seqs.append(
                    {
                        "preset_id": preset_id,
                        "speed": xml_tag_int(seq, "h:seqSpeed", 15),
                        "delay": xml_tag_int(seq, "h:delay", 15),
                    }
                )
            patrols.append(
                {
                    "id": int(pid_str),
                    "name": xml_tag_text(p, "h:patrolName", f"巡航 {pid_str}"),
                    "enabled": xml_tag_text(p, "h:enabled", "true") == "true",
                    "sequences": seqs,
                }
            )
        patrols.sort(key=lambda item: item["id"])
        return patrols

    def save_patrol(
        self,
        patrol_id: int,
        name: str,
        sequences: List[Dict[str, Any]],
        enabled: bool = True,
    ) -> Dict[str, Any]:
        pid = self._validate_patrol_id(patrol_id)
        caps = self.get_capabilities()
        max_preset = caps["max_preset_num"]
        if not isinstance(sequences, list) or not sequences:
            raise ValueError("请至少添加 1 个预置位节点")
        if len(sequences) > 32:
            raise ValueError("单条巡航路径最多支持 32 个节点")

        clean_seqs: List[Dict[str, int]] = []
        seq_xml_parts: List[str] = []
        for idx, item in enumerate(sequences, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"第 {idx} 个巡航节点格式无效")
            preset_id = safe_int(item.get("preset_id"), 1, max_preset, "preset_id")
            speed = safe_int(item.get("speed", 15), 1, 40, "speed")
            delay = safe_int(item.get("delay", 15), 15, 3600, "delay")
            clean_seqs.append({"preset_id": preset_id, "speed": speed, "delay": delay})
            seq_xml_parts.append(
                "<PatrolSequence>"
                f"<presetID>{preset_id}</presetID>"
                f"<seqSpeed>{speed}</seqSpeed>"
                f"<delay>{delay}</delay>"
                "</PatrolSequence>"
            )

        clean_name = (name or f"巡航{pid}").strip()[:20]
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<PTZPatrol version="2.0" xmlns="http://www.hikvision.com/ver20/XMLSchema">'
            f"<enabled>{safe_bool_str(enabled)}</enabled>"
            f"<id>{pid}</id>"
            f"<patrolName>{xml_escape(clean_name)}</patrolName>"
            "<PatrolSequenceList>"
            + "".join(seq_xml_parts)
            + "</PatrolSequenceList>"
            "</PTZPatrol>"
        )
        self._put_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/patrols/{pid}", xml, timeout=4.0
        )
        return {
            "id": pid,
            "name": clean_name,
            "enabled": bool(enabled),
            "sequences": clean_seqs,
        }

    def start_patrol(self, patrol_id: int) -> None:
        pid = self._validate_patrol_id(patrol_id)
        self._cancel_auto_stop()
        self._request(
            "PUT",
            f"/ISAPI/PTZCtrl/channels/{self.channel}/patrols/{pid}/start",
            body=b"",
            timeout=4.0,
        )

    def stop_patrol(self, patrol_id: int) -> None:
        pid = self._validate_patrol_id(patrol_id)
        self._request(
            "PUT",
            f"/ISAPI/PTZCtrl/channels/{self.channel}/patrols/{pid}/stop",
            body=b"",
            timeout=4.0,
        )

    def delete_patrol(self, patrol_id: int) -> None:
        pid = self._validate_patrol_id(patrol_id)
        self._request(
            "DELETE",
            f"/ISAPI/PTZCtrl/channels/{self.channel}/patrols/{pid}",
            timeout=4.0,
        )

    def get_snapshot(self, stream_id: Optional[str] = None) -> bytes:
        allowed = allowed_streams_for_channel(self.channel)
        sid = stream_id if stream_id in allowed else allowed[0]
        _, _, raw = self._request(
            "GET", f"/ISAPI/Streaming/channels/{sid}/picture", timeout=5.0
        )
        if not raw.startswith(b"\xff\xd8"):
            raise RuntimeError("摄像头返回了非 JPEG 抓拍数据")
        return raw

    # ------------------------------------------------------------------
    # Targeted Read Helpers (avoid full overview fan-out on single writes)
    # ------------------------------------------------------------------

    def get_system_status(self) -> Dict[str, Any]:
        try:
            _, root = self._get_xml("/ISAPI/System/status", timeout=3.0)
            cpu = xml_tag_text(root, "h:CPUList/h:CPU/h:cpuUtilization", "")
            mem_used = xml_tag_text(root, "h:MemoryList/h:Memory/h:memoryUsage", "")
            mem_avail = xml_tag_text(root, "h:MemoryList/h:Memory/h:memoryAvailable", "")
            return {
                "device_time": xml_tag_text(root, "h:currentDeviceTime"),
                "uptime_sec": xml_tag_int(root, "h:deviceUpTime", 0),
                "cpu_pct": int(cpu) if cpu.isdigit() else None,
                "memory_usage_pct": int(mem_used) if mem_used.isdigit() else None,
                "memory_available_kb": int(mem_avail) if mem_avail.isdigit() else None,
            }
        except Exception as exc:
            return {"error": str(exc)}

    def get_time_info(self) -> Dict[str, Any]:
        try:
            _, root = self._get_xml("/ISAPI/System/time", timeout=3.0)
            return {
                "mode": xml_tag_text(root, "h:timeMode"),
                "local_time": xml_tag_text(root, "h:localTime"),
                "time_zone": xml_tag_text(root, "h:timeZone"),
            }
        except Exception:
            return {}

    def get_network_interfaces(self) -> List[Dict[str, Any]]:
        try:
            _, root = self._get_xml("/ISAPI/System/Network/interfaces", timeout=3.0)
            return [
                {
                    "id": xml_tag_text(nic, "h:id"),
                    "ip": xml_tag_text(nic, "h:IPAddress/h:ipAddress"),
                    "mac": xml_tag_text(nic, "h:Link/h:MACAddress"),
                    "speed": xml_tag_text(nic, "h:Link/h:speed"),
                    "duplex": xml_tag_text(nic, "h:Link/h:duplex"),
                }
                for nic in root.findall("h:NetworkInterface", namespaces=NS)
            ]
        except Exception:
            return []

    def get_image_settings(self) -> Dict[str, Any]:
        try:
            _, root = self._get_xml(
                f"/ISAPI/Image/channels/{self.channel}", timeout=3.5
            )
            return {
                "brightness": xml_tag_int(root, "h:Color/h:brightnessLevel", 50),
                "contrast": xml_tag_int(root, "h:Color/h:contrastLevel", 50),
                "saturation": xml_tag_int(root, "h:Color/h:saturationLevel", 50),
                "sharpness": xml_tag_int(root, "h:Sharpness/h:SharpnessLevel", 50),
                "ircut_type": xml_tag_text(
                    root, "h:IrcutFilter/h:IrcutFilterType", "day"
                ),
                "ircut_level": xml_tag_int(
                    root, "h:IrcutFilter/h:nightToDayFilterLevel", 2
                ),
                "ir_light_mode": xml_tag_text(root, "h:IrLight/h:mode", "auto"),
                "wdr_mode": xml_tag_text(root, "h:WDR/h:mode", "close"),
                "wdr_level": xml_tag_int(root, "h:WDR/h:WDRLevel", 50),
                "blc_enabled": xml_tag_text(root, "h:BLC/h:enabled") == "true",
                "hlc_enabled": xml_tag_text(root, "h:HLC/h:enabled") == "true",
                "hlc_level": xml_tag_int(root, "h:HLC/h:HLCLevel", 0),
                "noise_mode": xml_tag_text(root, "h:NoiseReduce/h:mode", "general"),
                "noise_level": xml_tag_int(
                    root, "h:NoiseReduce/h:GeneralMode/h:generalLevel", 50
                ),
                "white_balance": xml_tag_text(
                    root, "h:WhiteBalance/h:WhiteBalanceStyle", "auto"
                ),
                "flip_enabled": xml_tag_text(root, "h:ImageFlip/h:enabled") == "true",
                "flip_style": xml_tag_text(
                    root, "h:ImageFlip/h:ImageFlipStyle", "CENTER"
                ),
                "focus_style": xml_tag_text(
                    root, "h:FocusConfiguration/h:focusStyle", "SEMIAUTOMATIC"
                ),
                "exposure_type": xml_tag_text(
                    root, "h:Exposure/h:ExposureType", "auto"
                ),
                "exposure_level": xml_tag_int(root, "h:Exposure/h:exposureLevel", 4),
                "dehaze_mode": xml_tag_text(root, "h:Dehaze/h:DehazeMode", "close"),
                "eis_enabled": xml_tag_text(root, "h:EIS/h:enabled") == "true",
                "power_line_freq": xml_tag_text(
                    root, "h:powerLineFrequency/h:powerLineFrequencyMode", "50hz"
                ),
            }
        except Exception as exc:
            return {"error": str(exc)}

    def get_overlays(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {}
        try:
            _, root = self._get_xml(
                f"/ISAPI/System/Video/inputs/channels/{self.channel}/overlays",
                timeout=3.0,
            )
            info = {
                "date_time_enabled": xml_tag_text(
                    root, "h:DateTimeOverlay/h:enabled"
                )
                == "true",
                "date_style": xml_tag_text(root, "h:DateTimeOverlay/h:dateStyle"),
                "time_style": xml_tag_text(root, "h:DateTimeOverlay/h:timeStyle"),
                "display_week": xml_tag_text(root, "h:DateTimeOverlay/h:displayWeek")
                == "true",
                "channel_name_enabled": xml_tag_text(
                    root, "h:channelNameOverlay/h:enabled"
                )
                == "true",
            }
        except Exception:
            pass
        try:
            _, root = self._get_xml(
                f"/ISAPI/System/Video/inputs/channels/{self.channel}/privacyMask",
                timeout=3.0,
            )
            info["privacy_mask_enabled"] = xml_tag_text(root, "h:enabled") == "true"
        except Exception:
            info["privacy_mask_enabled"] = False
        return info

    def get_motion_enabled(self) -> bool:
        try:
            _, root = self._get_xml(
                f"/ISAPI/System/Video/inputs/channels/{self.channel}/motionDetection",
                timeout=3.0,
            )
            return xml_tag_text(root, "h:enabled") == "true"
        except Exception:
            return False

    def get_motion_detection(self) -> Dict[str, Any]:
        _, root = self._get_xml(
            f"/ISAPI/System/Video/inputs/channels/{self.channel}/motionDetection",
            timeout=3.5,
        )
        return parse_motion_detection_xml(root)

    def get_line_detection(self) -> Dict[str, Any]:
        _, root = self._get_xml(
            f"/ISAPI/Smart/LineDetection/{self.channel}",
            timeout=3.5,
        )
        return parse_line_detection_xml(root)

    def get_field_detection(self) -> Dict[str, Any]:
        _, root = self._get_xml(
            f"/ISAPI/Smart/FieldDetection/{self.channel}",
            timeout=3.5,
        )
        return parse_field_detection_xml(root)

    def get_smart_zones(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {"line": None, "field": None, "motion": None}
        pool = self._get_executor()
        futs = {
            "line": pool.submit(self.get_line_detection),
            "field": pool.submit(self.get_field_detection),
            "motion": pool.submit(self.get_motion_detection),
        }
        for key, fut in futs.items():
            try:
                result[key] = fut.result()
            except Exception as exc:
                result[f"{key}_error"] = redact(str(exc), self.password)
        return result

    def get_parkaction(self) -> Dict[str, Any]:
        try:
            _, root = self._get_xml(
                f"/ISAPI/PTZCtrl/channels/{self.channel}/parkaction", timeout=3.0
            )
            return {
                "enabled": xml_tag_text(root, "h:enabled") == "true",
                "parktime": xml_tag_int(root, "h:Parktime", 5),
                "action_type": xml_tag_text(root, "h:Action/h:ActionType", "preset"),
                "action_num": xml_tag_int(root, "h:Action/h:ActionNum", 32),
            }
        except Exception:
            return {}

    def get_ptz_advanced(self) -> Dict[str, Any]:
        ptz_adv: Dict[str, Any] = {
            "max_patrol_num": 8,
            "max_pattern_num": 0,
            "max_preset_num": 300,
            "patrols": [],
        }
        try:
            caps = self.get_capabilities()
            ptz_adv["max_patrol_num"] = caps["max_patrol_num"]
            ptz_adv["max_pattern_num"] = caps["max_pattern_num"]
            ptz_adv["max_preset_num"] = caps["max_preset_num"]
            ptz_adv["support_3d_pos"] = caps["support_3d_pos"]
            ptz_adv["support_limits"] = caps["support_limits"]
        except Exception:
            pass
        try:
            ptz_adv["patrols"] = self.get_patrols()
        except Exception:
            pass
        park = self.get_parkaction()
        if park:
            ptz_adv["parkaction"] = park
        return ptz_adv

    def get_smart_detection(self) -> Dict[str, bool]:
        result: Dict[str, bool] = {"line_enabled": False, "field_enabled": False}
        try:
            _, root = self._get_xml(
                f"/ISAPI/Smart/LineDetection/{self.channel}", timeout=3.0
            )
            result["line_enabled"] = xml_tag_text(root, "h:enabled") == "true" or (
                (root.findtext("enabled") or "").strip() == "true"
            )
        except Exception:
            pass
        try:
            _, root = self._get_xml(
                f"/ISAPI/Smart/FieldDetection/{self.channel}", timeout=3.0
            )
            result["field_enabled"] = xml_tag_text(root, "h:enabled") == "true" or (
                (root.findtext("enabled") or "").strip() == "true"
            )
        except Exception:
            pass
        return result

    def get_events_overview(self) -> Dict[str, Any]:
        events: Dict[str, Any] = {"motion_enabled": self.get_motion_enabled()}
        events.update(self.get_smart_detection())
        try:
            _, root = self._get_xml(
                f"/ISAPI/System/Video/inputs/channels/{self.channel}/tamperDetection",
                timeout=3.0,
            )
            events["tamper_enabled"] = xml_tag_text(root, "h:enabled") == "true"
        except Exception:
            events["tamper_enabled"] = False
        try:
            s_on, s_off = self._parse_bool_caps("/ISAPI/Smart/capabilities")
            events["smart_supported"], events["smart_unsupported"] = s_on, s_off
        except Exception:
            events["smart_supported"], events["smart_unsupported"] = [], []
        try:
            e_on, e_off = self._parse_bool_caps("/ISAPI/Event/capabilities")
            events["event_supported"], events["event_unsupported"] = e_on, e_off
        except Exception:
            events["event_supported"], events["event_unsupported"] = [], []
        return events

    def get_audio_info(self) -> Dict[str, Any]:
        info: Dict[str, Any] = {}
        try:
            _, root = self._get_xml("/ISAPI/System/Audio/channels", timeout=3.0)
            info["audio_enabled"] = (
                xml_tag_text(root, "h:AudioChannel/h:enabled") == "true"
            )
        except Exception:
            pass
        try:
            _, root = self._get_xml("/ISAPI/System/TwoWayAudio/channels", timeout=3.0)
            ch = root.find("h:TwoWayAudioChannel", namespaces=NS)
            if ch is not None:
                info["two_way"] = {
                    "enabled": xml_tag_text(ch, "h:enabled") == "true",
                    "codec": xml_tag_text(ch, "h:audioCompressionType"),
                    "input_type": xml_tag_text(ch, "h:audioInputType"),
                    "speaker_volume": xml_tag_int(ch, "h:speakerVolume", 0),
                }
        except Exception:
            pass
        try:
            _, root = self._get_xml(
                f"/ISAPI/Streaming/channels/{self.channel}01", timeout=3.0
            )
            info["stream_audio_enabled"] = (
                xml_tag_text(root, "h:Audio/h:enabled") == "true"
            )
            info["stream_audio_codec"] = xml_tag_text(
                root, "h:Audio/h:audioCompressionType"
            )
        except Exception:
            pass
        return info

    def get_storage_info(self) -> Dict[str, Any]:
        try:
            _, root = self._get_xml("/ISAPI/ContentMgmt/Storage", timeout=3.0)
            return {
                "work_mode": xml_tag_text(root, "h:workMode"),
                "hdd_count": len(root.findall("h:hddList/h:hdd", namespaces=NS)),
                "nas_count": len(root.findall("h:nasList/h:nas", namespaces=NS)),
            }
        except Exception:
            return {}

    def get_capabilities_overview(self) -> Dict[str, Any]:
        # Probe system status first; fail fast when camera is unreachable instead of 14x timeouts.
        sys_status = self.get_system_status()
        if "error" in sys_status and "Camera HTTP" not in str(sys_status["error"]):
            raise RuntimeError(str(sys_status["error"]))

        ch = self.channel
        pool = self._get_executor()

        def _safe_xml(path: str, timeout: float = 3.0) -> Optional[ET.Element]:
            try:
                _, root = self._get_xml(path, timeout=timeout)
                return root
            except Exception:
                return None

        def _safe_bool_caps(path: str) -> Tuple[List[str], List[str]]:
            try:
                return self._parse_bool_caps(path)
            except Exception:
                return [], []

        # Submit all independent ISAPI requests flat into the pool (avoids nested serial chains)
        f_time = pool.submit(self.get_time_info)
        f_net = pool.submit(self.get_network_interfaces)
        f_img = pool.submit(self.get_image_settings)
        f_ov_main = pool.submit(
            _safe_xml, f"/ISAPI/System/Video/inputs/channels/{ch}/overlays", 3.0
        )
        f_ov_mask = pool.submit(
            _safe_xml, f"/ISAPI/System/Video/inputs/channels/{ch}/privacyMask", 3.0
        )
        f_caps = pool.submit(self.get_capabilities)
        f_patrols = pool.submit(self.get_patrols)
        f_park = pool.submit(self.get_parkaction)
        f_motion = pool.submit(self.get_motion_enabled)
        f_line = pool.submit(_safe_xml, f"/ISAPI/Smart/LineDetection/{ch}", 3.0)
        f_field = pool.submit(_safe_xml, f"/ISAPI/Smart/FieldDetection/{ch}", 3.0)
        f_tamper = pool.submit(
            _safe_xml, f"/ISAPI/System/Video/inputs/channels/{ch}/tamperDetection", 3.0
        )
        f_smart_caps = pool.submit(_safe_bool_caps, "/ISAPI/Smart/capabilities")
        f_event_caps = pool.submit(_safe_bool_caps, "/ISAPI/Event/capabilities")
        f_aud_ch = pool.submit(_safe_xml, "/ISAPI/System/Audio/channels", 3.0)
        f_aud_tw = pool.submit(_safe_xml, "/ISAPI/System/TwoWayAudio/channels", 3.0)
        f_aud_st = pool.submit(_safe_xml, f"/ISAPI/Streaming/channels/{ch}01", 3.0)
        f_storage = pool.submit(self.get_storage_info)

        def _get_or(fut: Any, default: Any) -> Any:
            try:
                return fut.result()
            except Exception:
                return default

        # Assemble overlays
        overlays: Dict[str, Any] = {}
        ov_root = _get_or(f_ov_main, None)
        if ov_root is not None:
            overlays = {
                "date_time_enabled": xml_tag_text(ov_root, "h:DateTimeOverlay/h:enabled") == "true",
                "date_style": xml_tag_text(ov_root, "h:DateTimeOverlay/h:dateStyle"),
                "time_style": xml_tag_text(ov_root, "h:DateTimeOverlay/h:timeStyle"),
                "display_week": xml_tag_text(ov_root, "h:DateTimeOverlay/h:displayWeek") == "true",
                "channel_name_enabled": xml_tag_text(ov_root, "h:channelNameOverlay/h:enabled") == "true",
            }
        mask_root = _get_or(f_ov_mask, None)
        overlays["privacy_mask_enabled"] = (
            xml_tag_text(mask_root, "h:enabled") == "true" if mask_root is not None else False
        )

        # Assemble ptz_advanced
        ptz_adv: Dict[str, Any] = {
            "max_patrol_num": 8,
            "max_pattern_num": 0,
            "max_preset_num": 300,
            "patrols": _get_or(f_patrols, []),
        }
        caps = _get_or(f_caps, None)
        if isinstance(caps, dict):
            ptz_adv["max_patrol_num"] = caps["max_patrol_num"]
            ptz_adv["max_pattern_num"] = caps["max_pattern_num"]
            ptz_adv["max_preset_num"] = caps["max_preset_num"]
            ptz_adv["support_3d_pos"] = caps["support_3d_pos"]
            ptz_adv["support_limits"] = caps["support_limits"]
        park = _get_or(f_park, {})
        if park:
            ptz_adv["parkaction"] = park

        # Assemble events
        line_root = _get_or(f_line, None)
        field_root = _get_or(f_field, None)
        tamper_root = _get_or(f_tamper, None)
        s_on, s_off = _get_or(f_smart_caps, ([], []))
        e_on, e_off = _get_or(f_event_caps, ([], []))
        events: Dict[str, Any] = {
            "motion_enabled": bool(_get_or(f_motion, False)),
            "line_enabled": bool(
                line_root is not None
                and (
                    xml_tag_text(line_root, "h:enabled") == "true"
                    or (line_root.findtext("enabled") or "").strip() == "true"
                )
            ),
            "field_enabled": bool(
                field_root is not None
                and (
                    xml_tag_text(field_root, "h:enabled") == "true"
                    or (field_root.findtext("enabled") or "").strip() == "true"
                )
            ),
            "tamper_enabled": bool(
                tamper_root is not None and xml_tag_text(tamper_root, "h:enabled") == "true"
            ),
            "smart_supported": s_on,
            "smart_unsupported": s_off,
            "event_supported": e_on,
            "event_unsupported": e_off,
        }

        # Assemble audio
        audio: Dict[str, Any] = {}
        aud_root = _get_or(f_aud_ch, None)
        if aud_root is not None:
            audio["audio_enabled"] = xml_tag_text(aud_root, "h:AudioChannel/h:enabled") == "true"
        tw_root = _get_or(f_aud_tw, None)
        if tw_root is not None:
            tw_ch = tw_root.find("h:TwoWayAudioChannel", namespaces=NS)
            if tw_ch is not None:
                audio["two_way"] = {
                    "enabled": xml_tag_text(tw_ch, "h:enabled") == "true",
                    "codec": xml_tag_text(tw_ch, "h:audioCompressionType"),
                    "input_type": xml_tag_text(tw_ch, "h:audioInputType"),
                    "speaker_volume": xml_tag_int(tw_ch, "h:speakerVolume", 0),
                }
        st_root = _get_or(f_aud_st, None)
        if st_root is not None:
            audio["stream_audio_enabled"] = xml_tag_text(st_root, "h:Audio/h:enabled") == "true"
            audio["stream_audio_codec"] = xml_tag_text(st_root, "h:Audio/h:audioCompressionType")

        return {
            "system": sys_status,
            "time": _get_or(f_time, {}),
            "network": _get_or(f_net, []),
            "image": _get_or(f_img, {}),
            "overlays": overlays,
            "ptz_advanced": ptz_adv,
            "events": events,
            "audio": audio,
            "storage": _get_or(f_storage, {}),
            "forbidden_endpoints": list(FORBIDDEN_ENDPOINTS),
        }

    # ------------------------------------------------------------------
    # Write Helpers (targeted read-back instead of full overview)
    # ------------------------------------------------------------------

    def update_image_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        ch = self.channel
        if any(k in payload for k in ("brightness", "contrast", "saturation")):
            def mutate_color(txt: str) -> str:
                if "brightness" in payload:
                    txt = set_xml_tag_text(
                        txt, "brightnessLevel", str(safe_int(payload["brightness"], 0, 100, "brightness"))
                    )
                if "contrast" in payload:
                    txt = set_xml_tag_text(
                        txt, "contrastLevel", str(safe_int(payload["contrast"], 0, 100, "contrast"))
                    )
                if "saturation" in payload:
                    txt = set_xml_tag_text(
                        txt, "saturationLevel", str(safe_int(payload["saturation"], 0, 100, "saturation"))
                    )
                return txt
            self._patch_xml(f"/ISAPI/Image/channels/{ch}/color", mutate_color)

        if "sharpness" in payload:
            val = str(safe_int(payload["sharpness"], 0, 100, "sharpness"))
            self._put_xml_field(f"/ISAPI/Image/channels/{ch}/sharpness", "SharpnessLevel", val)

        if "ircut_type" in payload:
            mode = safe_enum(payload["ircut_type"], ("day", "night", "auto"), "ircut_type")
            self._put_xml_field(f"/ISAPI/Image/channels/{ch}/ircutFilter", "IrcutFilterType", mode)

        if "wdr_mode" in payload or "wdr_level" in payload:
            def mutate_wdr(txt: str) -> str:
                if "wdr_mode" in payload:
                    m = safe_enum(payload["wdr_mode"], ("open", "close"), "wdr_mode")
                    txt = set_xml_tag_text(txt, "mode", m)
                if "wdr_level" in payload:
                    txt = set_xml_tag_text(
                        txt, "WDRLevel", str(safe_int(payload["wdr_level"], 0, 100, "wdr_level"))
                    )
                return txt
            self._patch_xml(f"/ISAPI/Image/channels/{ch}/WDR", mutate_wdr)

        if "hlc_enabled" in payload or "hlc_level" in payload:
            def mutate_hlc(txt: str) -> str:
                if "hlc_enabled" in payload:
                    txt = set_xml_tag_text(txt, "enabled", safe_bool_str(payload["hlc_enabled"]))
                if "hlc_level" in payload:
                    txt = set_xml_tag_text(
                        txt, "HLCLevel", str(safe_int(payload["hlc_level"], 0, 100, "hlc_level"))
                    )
                return txt
            self._patch_xml(f"/ISAPI/Image/channels/{ch}/HLC", mutate_hlc)

        if "noise_level" in payload:
            val = str(safe_int(payload["noise_level"], 0, 100, "noise_level"))
            self._put_xml_field(f"/ISAPI/Image/channels/{ch}/noiseReduce", "generalLevel", val)

        if "white_balance" in payload:
            wb = safe_enum(payload["white_balance"], ("auto", "manual"), "white_balance")
            self._put_xml_field(f"/ISAPI/Image/channels/{ch}/whiteBalance", "WhiteBalanceStyle", wb)

        if "flip_enabled" in payload:
            self._put_xml_field(
                f"/ISAPI/Image/channels/{ch}/imageFlip",
                "enabled",
                safe_bool_str(payload["flip_enabled"]),
            )

        if "focus_style" in payload:
            fs = safe_enum(payload["focus_style"], ("AUTO", "SEMIAUTOMATIC", "MANUAL"), "focus_style")
            self._put_xml_field(
                f"/ISAPI/Image/channels/{ch}/focusConfiguration", "focusStyle", fs
            )

        if "exposure_level" in payload:
            val = str(safe_int(payload["exposure_level"], 0, 10, "exposure_level"))
            self._put_xml_field(f"/ISAPI/Image/channels/{ch}/exposure", "exposureLevel", val)

        return self.get_image_settings()

    def update_overlays(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        ch = self.channel
        if any(k in payload for k in ("date_time_enabled", "display_week", "channel_name_enabled")):
            def mutate_overlays(txt: str) -> str:
                if "date_time_enabled" in payload:
                    txt = set_xml_tag_text(
                        txt,
                        "enabled",
                        safe_bool_str(payload["date_time_enabled"]),
                        after_marker="<DateTimeOverlay",
                    )
                if "display_week" in payload:
                    txt = set_xml_tag_text(
                        txt,
                        "displayWeek",
                        safe_bool_str(payload["display_week"]),
                        after_marker="<DateTimeOverlay",
                    )
                if "channel_name_enabled" in payload:
                    txt = set_xml_tag_text(
                        txt,
                        "enabled",
                        safe_bool_str(payload["channel_name_enabled"]),
                        after_marker="<channelNameOverlay",
                    )
                return txt
            self._patch_xml(
                f"/ISAPI/System/Video/inputs/channels/{ch}/overlays", mutate_overlays
            )

        if "privacy_mask_enabled" in payload:
            self._put_xml_field(
                f"/ISAPI/System/Video/inputs/channels/{ch}/privacyMask",
                "enabled",
                safe_bool_str(payload["privacy_mask_enabled"]),
            )

        return self.get_overlays()

    def update_motion_detection(
        self,
        enabled: Optional[bool] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        path = f"/ISAPI/System/Video/inputs/channels/{self.channel}/motionDetection"
        if payload is not None and any(
            k in payload for k in ("sensitivity", "grid_map", "cells", "rect")
        ):
            patch_data = dict(payload)
            if enabled is not None:
                patch_data["enabled"] = enabled
            self._patch_xml(path, lambda txt: patch_motion_detection_xml(txt, patch_data))
            motion = self.get_motion_detection()
            return {"motion_enabled": motion["enabled"], "motion": motion}
        flag = enabled if enabled is not None else bool((payload or {}).get("enabled", False))
        self._put_xml_field(path, "enabled", safe_bool_str(flag))
        return {"motion_enabled": self.get_motion_enabled()}

    def update_line_detection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._patch_xml(
            f"/ISAPI/Smart/LineDetection/{self.channel}",
            lambda txt: patch_line_detection_xml(txt, payload),
        )
        return self.get_line_detection()

    def update_field_detection(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._patch_xml(
            f"/ISAPI/Smart/FieldDetection/{self.channel}",
            lambda txt: patch_field_detection_xml(txt, payload),
        )
        return self.get_field_detection()

    def update_parkaction(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        def mutate_park(txt: str) -> str:
            if "enabled" in payload:
                txt = set_xml_tag_text(txt, "enabled", safe_bool_str(payload["enabled"]))
            if "parktime" in payload:
                txt = set_xml_tag_text(
                    txt, "Parktime", str(safe_int(payload["parktime"], 1, 720, "parktime"))
                )
            if "action_num" in payload:
                txt = set_xml_tag_text(
                    txt, "ActionNum", str(safe_int(payload["action_num"], 1, 300, "action_num"))
                )
            return txt

        self._patch_xml(
            f"/ISAPI/PTZCtrl/channels/{self.channel}/parkaction", mutate_park
        )
        return self.get_parkaction()

    def update_smart_detection(self, payload: Dict[str, Any]) -> Dict[str, bool]:
        if "line_enabled" in payload:
            self._put_xml_field(
                f"/ISAPI/Smart/LineDetection/{self.channel}",
                "enabled",
                safe_bool_str(payload["line_enabled"]),
            )
        if "field_enabled" in payload:
            self._put_xml_field(
                f"/ISAPI/Smart/FieldDetection/{self.channel}",
                "enabled",
                safe_bool_str(payload["field_enabled"]),
            )
        return self.get_smart_detection()

    def update_audio_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if "audio_enabled" in payload:
            self._put_xml_field(
                f"/ISAPI/System/Audio/channels/{self.channel}",
                "enabled",
                safe_bool_str(payload["audio_enabled"]),
            )
        if "two_way_enabled" in payload or "speaker_volume" in payload:
            def mutate_two_way(txt: str) -> str:
                if "two_way_enabled" in payload:
                    txt = set_xml_tag_text(
                        txt, "enabled", safe_bool_str(payload["two_way_enabled"])
                    )
                if "speaker_volume" in payload:
                    vol = str(safe_int(payload["speaker_volume"], 0, 100, "speaker_volume"))
                    txt = set_xml_tag_text(txt, "speakerVolume", vol)
                return txt

            self._patch_xml(
                f"/ISAPI/System/TwoWayAudio/channels/{self.channel}", mutate_two_way
            )
        if "stream_audio_enabled" in payload:
            allowed = allowed_streams_for_channel(self.channel)
            sid = str(payload.get("stream_id", f"{self.channel}01"))
            if sid not in allowed:
                sid = f"{self.channel}01"
            self._patch_xml(
                f"/ISAPI/Streaming/channels/{sid}",
                lambda txt: set_xml_tag_text(
                    txt,
                    "enabled",
                    safe_bool_str(payload["stream_audio_enabled"]),
                    after_marker="<Audio",
                ),
            )
        return self.get_audio_info()

    def sync_system_time(self) -> Dict[str, Any]:
        now = datetime.now().astimezone()
        iso_local = now.strftime("%Y-%m-%dT%H:%M:%S")
        offset = now.strftime("%z")
        if len(offset) == 5:
            iso_local = f"{iso_local}{offset[:3]}:{offset[3:]}"

        def mutate_time(txt: str) -> str:
            txt = set_xml_tag_text(txt, "timeMode", "manual")
            txt = set_xml_tag_text(txt, "localTime", iso_local)
            return txt

        self._patch_xml("/ISAPI/System/time", mutate_time)
        return self.get_time_info()
