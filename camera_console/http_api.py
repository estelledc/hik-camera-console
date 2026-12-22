"""Local HTTP server, API routing, CSRF guard, and MJPEG streaming handler."""

from __future__ import annotations

import atexit
from datetime import datetime
import errno
import gzip
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import select
import signal
import socket
import sys
import threading
from typing import Any, Callable, Dict, Optional, Tuple
import urllib.parse

from .audio import RTSPAudioWorker, TwoWayAudioSession
from .config import (
    AppConfig,
    CAPTURES_DIR,
    CONFIG_PATH,
    INDEX_PATH,
    MAX_REQUEST_BODY_BYTES,
    RECORDINGS_DIR,
    STATIC_DIR,
    allowed_streams_for_channel,
    find_ffmpeg,
    load_config,
    save_config,
)
from .discovery import discover_cameras, normalize_mac
from .isapi import HikISAPI
from .media import (
    AlertStreamWorker,
    RTSPRecorder,
    TimelapseWorker,
    disk_free_bytes,
    list_media_files,
    resolve_safe_media_path,
)
from .worker import RTSPMjpegWorker
from .xml_utils import redact, safe_int

STATIC_MIME_TYPES: Dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}

_STATIC_CACHE: Dict[Path, Tuple[int, int, bytes, bytes, str]] = {}
_STATIC_CACHE_LOCK = threading.Lock()
_STATIC_ROOT_RESOLVED = STATIC_DIR.resolve()
_INDEX_PATH_RESOLVED = INDEX_PATH.resolve()
_KEEPALIVE_IDLE_TIMEOUT_SEC = 60.0


class AppState:
    def __init__(
        self,
        cfg: AppConfig,
        ffmpeg_bin: str,
        config_path: Path = CONFIG_PATH,
        captures_dir: Path = CAPTURES_DIR,
        recordings_dir: Path = RECORDINGS_DIR,
    ) -> None:
        self.cfg = cfg
        self.config_path = config_path
        self.captures_dir = captures_dir
        self.recordings_dir = recordings_dir
        self._cfg_lock = threading.Lock()
        self.isapi = HikISAPI(cfg)
        self.worker = RTSPMjpegWorker(cfg, ffmpeg_bin)
        self.recorder = RTSPRecorder(cfg, ffmpeg_bin, recordings_dir=recordings_dir)
        self.timelapse = TimelapseWorker(
            self.capture_snapshot, captures_dir=captures_dir
        )
        self.alerts = AlertStreamWorker(
            cfg, capture_fn=self.capture_snapshot, captures_dir=captures_dir
        )
        self.audio_worker = RTSPAudioWorker(cfg, ffmpeg_bin)
        self.talk = TwoWayAudioSession(cfg, self.isapi)
        self.enforce_host_check = cfg.listen_host in (
            "127.0.0.1",
            "localhost",
            "::1",
        )
        self.allowed_hosts = {
            f"127.0.0.1:{cfg.listen_port}",
            f"localhost:{cfg.listen_port}",
            f"[::1]:{cfg.listen_port}",
        }
        if cfg.listen_port == 80:
            self.allowed_hosts.update({"127.0.0.1", "localhost", "[::1]"})
        if cfg.listen_host not in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
            self.allowed_hosts.add(f"{cfg.listen_host}:{cfg.listen_port}")

    def reconfigure(self, new_cfg: AppConfig, persist: bool = True) -> None:
        with self._cfg_lock:
            if persist:
                save_config(new_cfg, self.config_path)
            self.cfg = new_cfg
            self.isapi.reconfigure(new_cfg)
            self.worker.reconfigure(new_cfg)
            self.recorder.reconfigure(new_cfg)
            self.alerts.reconfigure(new_cfg)
            self.audio_worker.reconfigure(new_cfg)
            self.talk.reconfigure(new_cfg)
        if new_cfg.is_configured:
            self.isapi.prewarm()

    def capture_snapshot(self) -> Tuple[bytes, str]:
        ch = self.cfg.channel
        try:
            return self.isapi.get_snapshot(f"{ch}01"), f"isapi_{ch}01"
        except Exception:
            frame = self.worker.get_latest_frame()
            if not frame:
                raise
            return frame, "mjpeg_frame"


class ConsoleServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self, server_address: Tuple[str, int], handler_cls: type, app: AppState
    ) -> None:
        self.app = app
        super().__init__(server_address, handler_cls)


class ConsoleHandler(BaseHTTPRequestHandler):
    server: ConsoleServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        super().setup()
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.settimeout(_KEEPALIVE_IDLE_TIMEOUT_SEC)
        except OSError:
            pass

    def log_message(self, fmt: str, *args: Any) -> None:
        if args and len(args) >= 2 and str(args[1]).startswith(("4", "5")):
            sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {fmt % args}\n")

    def _check_origin(self) -> bool:
        allowed = {h.lower() for h in self.server.app.allowed_hosts}
        if self.server.app.enforce_host_check:
            req_host = (self.headers.get("Host") or "").strip().lower()
            if req_host and req_host not in allowed:
                self._send_json(
                    {"ok": False, "error": "Forbidden host"}, status=HTTPStatus.FORBIDDEN
                )
                return False
        origin = self.headers.get("Origin")
        if not origin:
            return True
        parsed = urllib.parse.urlparse(origin)
        host = parsed.netloc.lower()
        if host in allowed:
            return True
        self._send_json(
            {"ok": False, "error": "Forbidden origin"}, status=HTTPStatus.FORBIDDEN
        )
        return False

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _accepts_gzip(self) -> bool:
        ae = self.headers.get("Accept-Encoding") or ""
        return "gzip" in ae.lower()

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = HTTPStatus.OK,
        extra_headers: Optional[Dict[str, str]] = None,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        self._send_security_headers()
        if extra_headers:
            for key, val in extra_headers.items():
                self.send_header(key, val)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _send_json(self, payload: Dict[str, Any], status: int = HTTPStatus.OK) -> None:
        body = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        extra: Optional[Dict[str, str]] = None
        if len(body) > 1024 and self._accepts_gzip():
            body = gzip.compress(body, compresslevel=1)
            extra = {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self._send_bytes(
            body,
            "application/json; charset=utf-8",
            status=status,
            extra_headers=extra,
        )

    def _serve_cached_file(self, target: Path, mime: str) -> None:
        try:
            st = target.stat()
        except OSError as exc:
            self._send_json(
                {"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR
            )
            return
        mtime_ns = st.st_mtime_ns
        size = st.st_size
        with _STATIC_CACHE_LOCK:
            cached = _STATIC_CACHE.get(target)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            _, _, raw, gz_body, etag = cached
        else:
            try:
                raw = target.read_bytes()
            except OSError as exc:
                self._send_json(
                    {"ok": False, "error": str(exc)},
                    status=HTTPStatus.INTERNAL_SERVER_ERROR,
                )
                return
            gz_body = gzip.compress(raw, compresslevel=5) if len(raw) > 512 else b""
            etag = f'W/"{mtime_ns:x}-{size:x}"'
            with _STATIC_CACHE_LOCK:
                _STATIC_CACHE[target] = (mtime_ns, size, raw, gz_body, etag)

        inm = (self.headers.get("If-None-Match") or "").strip()
        if inm == etag:
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self._send_security_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        extra: Dict[str, str] = {"ETag": etag}
        if gz_body and self._accepts_gzip():
            extra["Content-Encoding"] = "gzip"
            extra["Vary"] = "Accept-Encoding"
            self._send_bytes(
                gz_body, mime, extra_headers=extra, cache_control="no-cache"
            )
            return
        self._send_bytes(raw, mime, extra_headers=extra, cache_control="no-cache")

    def _read_json(self) -> Dict[str, Any]:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length") from exc
        if length <= 0:
            return {}
        if length > MAX_REQUEST_BODY_BYTES:
            raise ValueError("Request body too large")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _serve_static(self, rel_path: str) -> None:
        if ".." in rel_path or rel_path.startswith("/"):
            self._send_json(
                {"ok": False, "error": "Forbidden"}, status=HTTPStatus.FORBIDDEN
            )
            return
        static_root = _STATIC_ROOT_RESOLVED
        target = (static_root / rel_path).resolve()
        try:
            target.relative_to(static_root)
        except ValueError:
            self._send_json(
                {"ok": False, "error": "Forbidden"}, status=HTTPStatus.FORBIDDEN
            )
            return
        if not target.is_file():
            self._send_json(
                {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        mime = STATIC_MIME_TYPES.get(target.suffix.lower())
        if not mime:
            self._send_json(
                {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        self._serve_cached_file(target, mime)

    # ------------------------------------------------------------------
    # GET routes
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._check_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._serve_cached_file(_INDEX_PATH_RESOLVED, "text/html; charset=utf-8")
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path.startswith("/static/"):
            self._serve_static(path[len("/static/") :])
            return

        if path.startswith("/media/captures/"):
            self._serve_media_file(
                self.server.app.captures_dir,
                urllib.parse.unquote(path[len("/media/captures/") :]),
                (".jpg", ".jpeg"),
                "image/jpeg",
                qs,
            )
            return

        if path.startswith("/media/recordings/"):
            self._serve_media_file(
                self.server.app.recordings_dir,
                urllib.parse.unquote(path[len("/media/recordings/") :]),
                (".mp4",),
                "video/mp4",
                qs,
            )
            return

        if path == "/stream.mjpg":
            self._serve_mjpeg()
            return

        if path == "/stream.audio":
            self._serve_audio()
            return

        routes: Dict[str, Callable[[Dict[str, list]], None]] = {
            "/api/health": self._get_health,
            "/api/config": self._get_config,
            "/api/discover": self._get_discover,
            "/api/info": self._get_info,
            "/api/status": self._get_status,
            "/api/presets": self._get_presets,
            "/api/patrols": self._get_patrols,
            "/api/media": self._get_media,
            "/api/alerts": self._get_alerts,
            "/api/audio/status": self._get_audio_status,
            "/api/smart/zones": self._get_smart_zones,
            "/api/stream/video": self._get_stream_video,
            "/api/capabilities/overview": self._get_capabilities_overview,
            "/api/snapshot": self._get_snapshot,
        }
        handler = routes.get(path)
        if handler is None:
            self._send_json(
                {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        try:
            handler(qs)
        except Exception as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_GATEWAY)

    def _serve_media_file(
        self,
        directory: Path,
        filename: str,
        allowed_exts: Tuple[str, ...],
        mime: str,
        qs: Dict[str, list],
    ) -> None:
        try:
            target = resolve_safe_media_path(directory, filename, allowed_exts)
        except ValueError as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.FORBIDDEN)
            return
        if not target.is_file():
            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return
        file_size = target.stat().st_size
        download = qs.get("download", ["0"])[0] == "1"
        range_header = self.headers.get("Range")
        start = 0
        end = max(0, file_size - 1)
        status = HTTPStatus.OK
        if range_header and range_header.startswith("bytes=") and file_size > 0:
            spec = range_header[len("bytes=") :].split(",", 1)[0].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                if len(parts) > 1 and parts[1]:
                    end = min(file_size - 1, int(parts[1]))
                if start < 0 or start > end or start >= file_size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT
            except ValueError:
                start, end = 0, file_size - 1

        length = (end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if length <= 0:
            return
        try:
            with target.open("rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _get_health(self, _qs: Dict[str, list]) -> None:
        app = self.server.app
        self._send_json(
            {
                "ok": True,
                "configured": app.cfg.is_configured,
                "stream_worker": app.worker.status(),
                "audio_worker": app.audio_worker.status(),
                "talk": app.talk.status(),
                "recorder": app.recorder.status(),
                "timelapse": app.timelapse.status(),
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    def _get_config(self, _qs: Dict[str, list]) -> None:
        self._send_json({"ok": True, "config": self.server.app.cfg.public_dict()})

    def _get_discover(self, qs: Dict[str, list]) -> None:
        timeout = 2.0
        raw_t = qs.get("timeout", [""])[0]
        if raw_t:
            try:
                timeout = max(0.5, min(5.0, float(raw_t)))
            except ValueError:
                timeout = 2.0
        devices = discover_cameras(timeout=timeout, target_mac=self.server.app.cfg.mac)
        self._send_json({"ok": True, "devices": devices})

    def _get_info(self, _qs: Dict[str, list]) -> None:
        app = self.server.app
        bundle = app.isapi.get_info_bundle()
        self._send_json(
            {
                "ok": True,
                "host": app.cfg.host,
                "http_port": app.cfg.http_port,
                "rtsp_port": app.cfg.rtsp_port,
                "device": bundle["device"],
                "capabilities": bundle["capabilities"],
                "ptz": bundle["ptz"],
                "streams": bundle["streams"],
                "stream_worker": app.worker.status(),
            }
        )

    def _get_status(self, qs: Dict[str, list]) -> None:
        app = self.server.app
        ptz_error = ""
        ptz_data: Optional[Dict[str, Any]] = None
        use_swr = qs.get("swr", ["0"])[0] == "1"
        if not app.cfg.is_configured:
            ptz_error = "尚未配置摄像头连接信息"
        else:
            try:
                ptz_data = (
                    app.isapi.get_ptz_status_swr()
                    if use_swr
                    else app.isapi.get_ptz_status(max_age_sec=0.3)
                )
            except Exception as exc:
                ptz_error = redact(str(exc), app.cfg.password)
        self._send_json(
            {
                "ok": True,
                "configured": app.cfg.is_configured,
                "host": app.cfg.host,
                "ptz": ptz_data,
                "ptz_error": ptz_error,
                "stream_worker": app.worker.status(),
                "audio_worker": app.audio_worker.status(),
                "talk": app.talk.status(),
                "recorder": app.recorder.status(),
                "timelapse": app.timelapse.status(),
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        )

    def _get_presets(self, _qs: Dict[str, list]) -> None:
        presets = self.server.app.isapi.get_presets()
        self._send_json({"ok": True, **presets})

    def _get_patrols(self, _qs: Dict[str, list]) -> None:
        patrols = self.server.app.isapi.get_patrols()
        self._send_json({"ok": True, "patrols": patrols})

    def _get_media(self, _qs: Dict[str, list]) -> None:
        app = self.server.app
        captures = list_media_files(app.captures_dir, (".jpg", ".jpeg"))
        recordings = list_media_files(app.recordings_dir, (".mp4",))
        self._send_json(
            {
                "ok": True,
                "captures": captures,
                "recordings": recordings,
                "captures_bytes": sum(f["bytes"] for f in captures),
                "recordings_bytes": sum(f["bytes"] for f in recordings),
                "disk_free_bytes": disk_free_bytes(app.recordings_dir),
                "recorder": app.recorder.status(),
                "timelapse": app.timelapse.status(),
            }
        )

    def _get_alerts(self, _qs: Dict[str, list]) -> None:
        self._send_json({"ok": True, "alerts": self.server.app.alerts.status()})

    def _get_audio_status(self, _qs: Dict[str, list]) -> None:
        app = self.server.app
        self._send_json(
            {
                "ok": True,
                "listen": app.audio_worker.status(),
                "talk": app.talk.status(),
            }
        )

    def _get_smart_zones(self, _qs: Dict[str, list]) -> None:
        self._send_json({"ok": True, **self.server.app.isapi.get_smart_zones()})

    def _get_stream_video(self, qs: Dict[str, list]) -> None:
        app = self.server.app
        allowed = allowed_streams_for_channel(app.cfg.channel)
        sid = (qs.get("stream_id", [""])[0] or "").strip() or app.worker.status()["stream_id"]
        if sid not in allowed:
            sid = allowed[0]
        pool = app.isapi._get_executor()
        f_streams = pool.submit(app.isapi.get_streams)
        f_caps = pool.submit(app.isapi.get_stream_capabilities, sid)
        streams = f_streams.result()
        caps = f_caps.result()
        current = next((s for s in streams if s["id"] == sid), None)
        self._send_json(
            {
                "ok": True,
                "stream_id": sid,
                "stream": current,
                "streams": streams,
                "capabilities": caps,
                "mjpeg_quality": app.cfg.mjpeg_quality,
            }
        )

    def _get_capabilities_overview(self, _qs: Dict[str, list]) -> None:
        overview = self.server.app.isapi.get_capabilities_overview()
        self._send_json({"ok": True, **overview})

    def _get_snapshot(self, qs: Dict[str, list]) -> None:
        app = self.server.app
        stream_id = app.worker.status()["stream_id"]
        jpg, _ = app.capture_snapshot()
        extra: Dict[str, str] = {}
        if qs.get("download", ["0"])[0] == "1":
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            extra["Content-Disposition"] = f'attachment; filename="hik_{ts}_{stream_id}.jpg"'
        self._send_bytes(jpg, "image/jpeg", extra_headers=extra)

    def _is_client_disconnected(self) -> bool:
        try:
            sock = self.connection
            readable, _, _ = select.select([sock], [], [], 0)
            if readable:
                peeked = sock.recv(1, socket.MSG_PEEK)
                if not peeked:
                    return True
        except OSError:
            return True
        return False

    def _serve_mjpeg(self) -> None:
        worker = self.server.app.worker
        self.close_connection = True
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.settimeout(None)
        except OSError:
            pass
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        worker.register_viewer()
        last_seq = -1
        try:
            init_seq, initial_part = worker.get_latest_mjpeg_part_with_seq()
            if initial_part:
                self.wfile.write(initial_part)
                self.wfile.flush()
                last_seq = init_seq
            while not worker.is_shutdown():
                seq, part = worker.wait_next_mjpeg_part(last_seq, timeout=2.5)
                if part is None:
                    if worker.is_shutdown() or self._is_client_disconnected():
                        break
                    continue
                last_seq = seq
                self.wfile.write(part)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            worker.unregister_viewer()

    def _serve_audio(self) -> None:
        worker = self.server.app.audio_worker
        self.close_connection = True
        try:
            self.connection.settimeout(None)
        except OSError:
            pass
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", worker.content_type)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, private")
        self.send_header("Pragma", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        worker.register_listener()
        last_seq = -1
        try:
            while not worker.is_shutdown():
                seq, chunk = worker.wait_next_chunk(last_seq, timeout=2.0)
                if chunk is None:
                    if worker.is_shutdown() or self._is_client_disconnected():
                        break
                    continue
                last_seq = seq
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass
        finally:
            worker.unregister_listener()

    # ------------------------------------------------------------------
    # POST routes
    # ------------------------------------------------------------------

    def do_POST(self) -> None:
        if not self._check_origin():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/talk/chunk":
            self._post_talk_chunk(urllib.parse.parse_qs(parsed.query))
            return
        routes: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
            "/api/config": self._post_config,
            "/api/ptz/continuous": self._post_ptz_continuous,
            "/api/ptz/stop": self._post_ptz_stop,
            "/api/ptz/absolute": self._post_ptz_absolute,
            "/api/ptz/3d": self._post_ptz_3d,
            "/api/ptz/preset/goto": self._post_preset_goto,
            "/api/ptz/preset/set": self._post_preset_set,
            "/api/ptz/patrol/save": self._post_patrol_save,
            "/api/ptz/patrol/start": self._post_patrol_start,
            "/api/ptz/patrol/stop": self._post_patrol_stop,
            "/api/stream": self._post_stream,
            "/api/stream/restart": self._post_stream_restart,
            "/api/stream/video": self._post_stream_video,
            "/api/record/start": self._post_record_start,
            "/api/record/stop": self._post_record_stop,
            "/api/timelapse/start": self._post_timelapse_start,
            "/api/timelapse/stop": self._post_timelapse_stop,
            "/api/media/clear": self._post_media_clear,
            "/api/alerts/start": self._post_alerts_start,
            "/api/alerts/stop": self._post_alerts_stop,
            "/api/alerts/clear": self._post_alerts_clear,
            "/api/alerts/config": self._post_alerts_config,
            "/api/talk/start": self._post_talk_start,
            "/api/talk/stop": self._post_talk_stop,
            "/api/smart/line": self._post_smart_line,
            "/api/smart/field": self._post_smart_field,
            "/api/image": self._post_image,
            "/api/overlays": self._post_overlays,
            "/api/events/motion": self._post_motion,
            "/api/events/smart": self._post_smart,
            "/api/audio": self._post_audio,
            "/api/system/time/sync": self._post_time_sync,
            "/api/ptz/parkaction": self._post_parkaction,
            "/api/snapshot/save": self._post_snapshot_save,
        }
        handler = routes.get(path)
        if handler is None:
            self._send_json(
                {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
            )
            return
        try:
            data = self._read_json()
            result = handler(data)
            self._send_json({"ok": True, **result})
        except (ValueError, KeyError, TypeError) as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_GATEWAY)

    def _post_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        app = self.server.app
        cur = app.cfg
        host = str(data.get("host", cur.host)).strip()
        if not host or any(c.isspace() for c in host) or "/" in host:
            raise ValueError("无效的摄像头 IP 或主机名")
        http_port = safe_int(data.get("http_port", cur.http_port), 1, 65535, "http_port")
        rtsp_port = safe_int(data.get("rtsp_port", cur.rtsp_port), 1, 65535, "rtsp_port")
        username = str(data.get("username", cur.username)).strip() or "admin"
        raw_pwd = data.get("password")
        password = cur.password if (raw_pwd is None or str(raw_pwd) == "") else str(raw_pwd)
        if not password:
            raise ValueError("请输入摄像头密码")
        channel = safe_int(data.get("channel", cur.channel), 1, 64, "channel")
        valid_streams = allowed_streams_for_channel(channel)
        default_stream = str(data.get("default_stream", cur.default_stream)).strip()
        if default_stream not in valid_streams:
            default_stream = valid_streams[0]
        mjpeg_quality = safe_int(
            data.get("mjpeg_quality", cur.mjpeg_quality), 1, 15, "mjpeg_quality"
        )
        mac = normalize_mac(str(data.get("mac", cur.mac))) if "mac" in data else cur.mac

        new_cfg = AppConfig(
            host=host,
            http_port=http_port,
            rtsp_port=rtsp_port,
            username=username,
            password=password,
            channel=channel,
            listen_host=cur.listen_host,
            listen_port=cur.listen_port,
            default_stream=default_stream,
            mjpeg_quality=mjpeg_quality,
            mac=mac,
        )
        app.reconfigure(new_cfg, persist=True)
        return {
            "config": new_cfg.public_dict(),
            "stream_worker": app.worker.status(),
        }

    def _post_ptz_continuous(self, data: Dict[str, Any]) -> Dict[str, Any]:
        dur = data.get("duration_ms")
        duration_ms = int(dur) if dur is not None else None
        self.server.app.isapi.continuous_move(
            data.get("pan", 0),
            data.get("tilt", 0),
            data.get("zoom", 0),
            duration_ms=duration_ms,
        )
        return {}

    def _post_ptz_stop(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        self.server.app.isapi.stop_move()
        return {}

    def _post_ptz_absolute(self, data: Dict[str, Any]) -> Dict[str, Any]:
        target = self.server.app.isapi.absolute_move(
            float(data["azimuth_deg"]),
            float(data["elevation_deg"]),
            float(data["zoom_x"]),
        )
        return {"target": target}

    def _post_ptz_3d(self, data: Dict[str, Any]) -> Dict[str, Any]:
        box = self.server.app.isapi.position_3d(
            data["start_x"], data["start_y"], data["end_x"], data["end_y"]
        )
        return {"box": box}

    def _post_preset_goto(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.server.app.isapi.goto_preset(int(data["id"]))
        return {}

    def _post_preset_set(self, data: Dict[str, Any]) -> Dict[str, Any]:
        saved = self.server.app.isapi.set_preset(
            int(data["id"]), str(data.get("name", ""))
        )
        return {"preset": saved}

    def _post_patrol_save(self, data: Dict[str, Any]) -> Dict[str, Any]:
        saved = self.server.app.isapi.save_patrol(
            int(data["id"]),
            str(data.get("name", "")),
            data.get("sequences", []),
            enabled=bool(data.get("enabled", True)),
        )
        return {"patrol": saved}

    def _post_patrol_start(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.server.app.isapi.start_patrol(int(data["id"]))
        return {}

    def _post_patrol_stop(self, data: Dict[str, Any]) -> Dict[str, Any]:
        self.server.app.isapi.stop_patrol(int(data["id"]))
        return {}

    def _post_record_start(self, data: Dict[str, Any]) -> Dict[str, Any]:
        app = self.server.app
        sid = data.get("stream_id") or app.worker.status()["stream_id"]
        seg = safe_int(data.get("segment_sec", 0), 0, 7200, "segment_sec")
        return {"recorder": app.recorder.start(str(sid), segment_sec=seg)}

    def _post_record_stop(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"recorder": self.server.app.recorder.stop()}

    def _post_timelapse_start(self, data: Dict[str, Any]) -> Dict[str, Any]:
        interval = safe_int(data.get("interval_sec", 30), 5, 3600, "interval_sec")
        return {"timelapse": self.server.app.timelapse.start(interval)}

    def _post_timelapse_stop(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"timelapse": self.server.app.timelapse.stop()}

    def _post_media_clear(self, data: Dict[str, Any]) -> Dict[str, Any]:
        app = self.server.app
        kind = str(data.get("kind", ""))
        if kind == "captures":
            directory, exts, active_name = app.captures_dir, (".jpg", ".jpeg"), ""
        elif kind == "recordings":
            rec_st = app.recorder.status()
            active_name = rec_st["filename"] if rec_st["recording"] else ""
            directory, exts = app.recordings_dir, (".mp4",)
        else:
            raise ValueError("kind 仅支持 captures 或 recordings")
        removed = 0
        if directory.is_dir():
            for entry in directory.iterdir():
                if not entry.is_file() or entry.suffix.lower() not in exts:
                    continue
                if active_name and entry.name == active_name:
                    continue
                try:
                    entry.unlink()
                    removed += 1
                except OSError:
                    pass
        return {"removed": removed}

    def _post_alerts_start(self, data: Dict[str, Any]) -> Dict[str, Any]:
        auto_snap = bool(data["auto_snapshot"]) if "auto_snapshot" in data else None
        cooldown = (
            safe_int(data["cooldown_sec"], 3, 300, "cooldown_sec")
            if "cooldown_sec" in data
            else None
        )
        return {
            "alerts": self.server.app.alerts.start(
                auto_snapshot=auto_snap, cooldown_sec=cooldown
            )
        }

    def _post_alerts_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        auto_snap = bool(data["auto_snapshot"]) if "auto_snapshot" in data else None
        cooldown = (
            safe_int(data["cooldown_sec"], 3, 300, "cooldown_sec")
            if "cooldown_sec" in data
            else None
        )
        return {
            "alerts": self.server.app.alerts.configure(
                auto_snapshot=auto_snap, cooldown_sec=cooldown
            )
        }

    def _post_talk_start(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"talk": self.server.app.talk.start()}

    def _post_talk_stop(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"talk": self.server.app.talk.stop()}

    def _post_talk_chunk(self, qs: Dict[str, list]) -> None:
        try:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("Invalid Content-Length") from exc
            if length <= 0 or length > MAX_REQUEST_BODY_BYTES:
                raise ValueError("Invalid audio chunk size")
            raw = self.rfile.read(length)
            fmt = qs.get("format", ["alaw"])[0]
            talk = self.server.app.talk.push_audio(raw, fmt=fmt)
            self._send_json({"ok": True, "talk": talk})
        except (ValueError, TypeError) as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_GATEWAY)

    def _post_smart_line(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"line": self.server.app.isapi.update_line_detection(data)}

    def _post_smart_field(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"field": self.server.app.isapi.update_field_detection(data)}

    def _post_alerts_stop(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"alerts": self.server.app.alerts.stop()}

    def _post_alerts_clear(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        self.server.app.alerts.clear_events()
        return {"alerts": self.server.app.alerts.status()}

    def _post_smart(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"smart": self.server.app.isapi.update_smart_detection(data)}

    def _post_audio(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"audio": self.server.app.isapi.update_audio_settings(data)}

    def _post_time_sync(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        return {"time": self.server.app.isapi.sync_system_time()}

    def _post_stream(self, data: Dict[str, Any]) -> Dict[str, Any]:
        worker = self.server.app.worker
        worker.switch_stream(str(data.get("stream_id", "")))
        return {"stream_worker": worker.status()}

    def _post_stream_restart(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        worker = self.server.app.worker
        worker.restart()
        return {"stream_worker": worker.status()}

    def _post_stream_video(self, data: Dict[str, Any]) -> Dict[str, Any]:
        app = self.server.app
        allowed = allowed_streams_for_channel(app.cfg.channel)
        sid = str(data.get("stream_id") or app.worker.status()["stream_id"]).strip()
        if sid not in allowed:
            raise ValueError(f"不支持的码流: {sid}")

        video_keys = ("width", "height", "codec", "max_fps", "bitrate_kbps", "quality_control", "h264_profile")
        has_video_updates = any(k in data for k in video_keys)
        if has_video_updates:
            res = app.isapi.update_stream_video(sid, data)
        else:
            streams = app.isapi.get_streams()
            res = {
                "stream_id": sid,
                "stream": next((s for s in streams if s["id"] == sid), None),
                "streams": streams,
                "capabilities": app.isapi.get_stream_capabilities(sid),
            }

        quality_changed = False
        if "mjpeg_quality" in data:
            new_q = safe_int(data["mjpeg_quality"], 1, 15, "mjpeg_quality")
            with app._cfg_lock:
                if new_q != app.cfg.mjpeg_quality:
                    cur = app.cfg
                    new_cfg = AppConfig(
                        host=cur.host,
                        http_port=cur.http_port,
                        rtsp_port=cur.rtsp_port,
                        username=cur.username,
                        password=cur.password,
                        channel=cur.channel,
                        listen_host=cur.listen_host,
                        listen_port=cur.listen_port,
                        default_stream=cur.default_stream,
                        mjpeg_quality=new_q,
                        mac=cur.mac,
                    )
                    app.cfg = new_cfg
                    if app.config_path is not None and new_cfg.is_configured:
                        save_config(new_cfg, app.config_path)
                    quality_changed = app.worker.set_quality(new_q)

        if has_video_updates and app.worker.status()["stream_id"] == sid and not quality_changed:
            app.worker.restart()

        return {
            **res,
            "mjpeg_quality": app.cfg.mjpeg_quality,
            "stream_worker": app.worker.status(),
        }

    def _post_image(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"image": self.server.app.isapi.update_image_settings(data)}

    def _post_overlays(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"overlays": self.server.app.isapi.update_overlays(data)}

    def _post_motion(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return self.server.app.isapi.update_motion_detection(payload=data)

    def _post_parkaction(self, data: Dict[str, Any]) -> Dict[str, Any]:
        return {"parkaction": self.server.app.isapi.update_parkaction(data)}

    def _post_snapshot_save(self, _data: Dict[str, Any]) -> Dict[str, Any]:
        cap_dir = self.server.app.captures_dir
        cap_dir.mkdir(parents=True, exist_ok=True)
        jpg, source = self.server.app.capture_snapshot()
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        fname = f"hik_{ts}.jpg"
        out_path: Path = cap_dir / fname
        idx = 1
        while out_path.exists():
            fname = f"hik_{ts}_{idx}.jpg"
            out_path = cap_dir / fname
            idx += 1
        out_path.write_bytes(jpg)
        return {
            "filename": fname,
            "path": str(out_path),
            "bytes": len(jpg),
            "source": source,
        }

    # ------------------------------------------------------------------
    # DELETE routes
    # ------------------------------------------------------------------

    def do_DELETE(self) -> None:
        if not self._check_origin():
            return
        path = urllib.parse.urlparse(self.path).path
        app = self.server.app
        try:
            if path.startswith("/api/ptz/preset/"):
                raw_id = path[len("/api/ptz/preset/") :].strip("/")
                if not raw_id.isdigit():
                    raise ValueError("无效的预置位编号")
                app.isapi.delete_preset(int(raw_id))
                self._send_json({"ok": True})
                return
            if path.startswith("/api/ptz/patrol/"):
                raw_id = path[len("/api/ptz/patrol/") :].strip("/")
                if not raw_id.isdigit():
                    raise ValueError("无效的巡航编号")
                app.isapi.delete_patrol(int(raw_id))
                self._send_json({"ok": True})
                return
            if path.startswith("/api/media/captures/"):
                fname = urllib.parse.unquote(path[len("/api/media/captures/") :])
                target = resolve_safe_media_path(
                    app.captures_dir, fname, (".jpg", ".jpeg")
                )
                if not target.is_file():
                    self._send_json(
                        {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                target.unlink()
                self._send_json({"ok": True})
                return
            if path.startswith("/api/media/recordings/"):
                fname = urllib.parse.unquote(path[len("/api/media/recordings/") :])
                rec_st = app.recorder.status()
                if rec_st["recording"] and rec_st["filename"] == fname:
                    raise ValueError("该录像正在录制中，请先停止录像")
                target = resolve_safe_media_path(app.recordings_dir, fname, (".mp4",))
                if not target.is_file():
                    self._send_json(
                        {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
                    )
                    return
                target.unlink()
                self._send_json({"ok": True})
                return
            self._send_json(
                {"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND
            )
        except (ValueError, TypeError) as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            msg = redact(str(exc), self.server.app.cfg.password)
            self._send_json({"ok": False, "error": msg}, status=HTTPStatus.BAD_GATEWAY)


def main() -> None:
    cfg = load_config(allow_incomplete=True)
    ffmpeg_bin = find_ffmpeg()
    app = AppState(cfg, ffmpeg_bin)

    try:
        server = ConsoleServer(
            (cfg.listen_host, cfg.listen_port), ConsoleHandler, app
        )
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            sys.stderr.write(
                f"启动失败: {cfg.listen_host}:{cfg.listen_port} 已被占用。"
                f"可先运行 ./start.sh stop 或更换 HIK_PORT。\n"
            )
        else:
            sys.stderr.write(
                f"启动失败: 无法监听 {cfg.listen_host}:{cfg.listen_port}: {exc}\n"
            )
        sys.exit(1)

    cleanup_lock = threading.Lock()
    cleaned_up = False

    def cleanup() -> None:
        nonlocal cleaned_up
        with cleanup_lock:
            if cleaned_up:
                return
            cleaned_up = True
        try:
            if app.cfg.is_configured:
                app.isapi.stop_move(timeout=1.2)
        except Exception:
            pass
        app.talk.shutdown()
        app.audio_worker.shutdown()
        app.alerts.shutdown()
        app.timelapse.shutdown()
        app.recorder.shutdown()
        app.worker.shutdown()

    atexit.register(cleanup)

    shutdown_started = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        if shutdown_started.is_set():
            return
        shutdown_started.set()
        sig_name = signal.Signals(signum).name
        sys.stderr.write(f"\n收到 {sig_name}，正在停止服务...\n")
        sys.stderr.flush()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    url = f"http://{cfg.listen_host}:{cfg.listen_port}"
    print(f"Hikvision Camera Console running at {url}", flush=True)
    if cfg.is_configured:
        app.isapi.prewarm()
        print(
            f"Camera target: {cfg.host} (HTTP:{cfg.http_port}, RTSP:{cfg.rtsp_port})",
            flush=True,
        )
    else:
        print(
            "Camera not configured yet. Open the web console -> 「设备」 tab to scan & save config.local.json.",
            flush=True,
        )
    print(f"ffmpeg: {ffmpeg_bin}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        cleanup()
