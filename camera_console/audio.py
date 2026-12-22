"""Live RTSP audio broadcast worker and Hikvision ISAPI two-way audio session."""

from __future__ import annotations

from collections import deque
import hashlib
import http.client
import os
import re
import select
import socket
import struct
import subprocess
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple
import urllib.parse

from .config import AppConfig, detect_ffmpeg_rtsp_timeout_args
from .xml_utils import redact

AUDIO_IDLE_STOP_SEC = 5.0
AUDIO_STALL_TIMEOUT_SEC = 10.0
TALK_IDLE_TIMEOUT_SEC = 10.0
_SEG_AEND = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)
_ENCODER_CACHE: Dict[str, Tuple[List[str], str]] = {}
_ENCODER_CACHE_LOCK = threading.Lock()


def _sample_to_alaw(sample: int) -> int:
    pcm_val = sample >> 3
    if pcm_val >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        pcm_val = -pcm_val - 1
    seg = 8
    for idx, end in enumerate(_SEG_AEND):
        if pcm_val <= end:
            seg = idx
            break
    if seg >= 8:
        return 0x7F ^ mask
    aval = seg << 4
    if seg < 2:
        aval |= (pcm_val >> 1) & 0x0F
    else:
        aval |= (pcm_val >> seg) & 0x0F
    return aval ^ mask


_ALAW_LUT: bytes = bytes(_sample_to_alaw(v << 3) for v in range(-4096, 4096))


def pcm16le_to_alaw(pcm_bytes: bytes) -> bytes:
    """Pure-Python ITU-T G.711 A-law encoder using an 8 KB LUT (Python 3.9-3.14+)."""
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return b""
    lut = _ALAW_LUT
    samples = struct.unpack(f"<{usable // 2}h", pcm_bytes[:usable])
    return bytes(lut[(s >> 3) + 4096] for s in samples)


def detect_audio_encoder(ffmpeg_bin: str) -> Tuple[List[str], str]:
    """Choose best browser-streamable audio encoder supported by ffmpeg."""
    with _ENCODER_CACHE_LOCK:
        cached = _ENCODER_CACHE.get(ffmpeg_bin)
        if cached is not None:
            return list(cached[0]), cached[1]
    has_mp3 = False
    try:
        out = subprocess.check_output(
            [ffmpeg_bin, "-hide_banner", "-encoders"],
            text=True,
            stderr=subprocess.STDOUT,
            timeout=3.0,
        )
        for line in out.splitlines():
            if " libmp3lame " in line:
                has_mp3 = True
                break
    except Exception:
        has_mp3 = False

    if has_mp3:
        result: Tuple[List[str], str] = (
            [
                "-c:a",
                "libmp3lame",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-b:a",
                "32k",
                "-flush_packets",
                "1",
                "-f",
                "mp3",
            ],
            "audio/mpeg",
        )
    else:
        result = (
            ["-c:a", "pcm_s16le", "-ar", "8000", "-ac", "1", "-f", "wav"],
            "audio/wav",
        )
    with _ENCODER_CACHE_LOCK:
        _ENCODER_CACHE[ffmpeg_bin] = result
    return list(result[0]), result[1]


class RTSPAudioWorker:
    """Shared single ffmpeg RTSP -> audio stream broadcaster for browser listeners."""

    def __init__(self, cfg: AppConfig, ffmpeg_bin: str) -> None:
        self.host = cfg.host
        self.rtsp_port = cfg.rtsp_port
        self.username = cfg.username
        self.password = cfg.password
        self.channel = cfg.channel
        self.ffmpeg_bin = ffmpeg_bin
        self._configured = cfg.is_configured
        self._rtsp_timeout_args = detect_ffmpeg_rtsp_timeout_args(ffmpeg_bin)
        self._encoder_args, self.content_type = detect_audio_encoder(ffmpeg_bin)

        self._stream_id = f"{self.channel}01"
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._chunks: Deque[Tuple[int, bytes]] = deque(maxlen=64)
        self._chunk_seq = 0
        self._last_chunk_ts = 0.0
        self._state = "idle" if self._configured else "unconfigured"
        self._error = "" if self._configured else "尚未配置摄像头密码"
        self._listeners = 0
        self._last_listener_ts = 0.0
        self._restart_generation = 0
        self._desired_running = False
        self._shutdown = False
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None

    def reconfigure(self, cfg: AppConfig) -> None:
        with self._cond:
            self.host = cfg.host
            self.rtsp_port = cfg.rtsp_port
            self.username = cfg.username
            self.password = cfg.password
            self.channel = cfg.channel
            self._configured = cfg.is_configured
            self._stream_id = f"{self.channel}01"
            self._restart_generation += 1
            self._chunks.clear()
            self._last_chunk_ts = 0.0
            proc = self._proc
            self._proc = None
            if self._configured:
                self._state = "connecting" if self._listeners > 0 else "idle"
                self._error = ""
                if self._listeners > 0:
                    self._ensure_thread_locked()
            else:
                self._desired_running = False
                self._state = "unconfigured"
                self._error = "尚未配置摄像头密码"
            self._cond.notify_all()
        self._kill_proc(proc)

    def _rtsp_url(self, stream_id: str) -> str:
        user = urllib.parse.quote(self.username, safe="")
        pwd = urllib.parse.quote(self.password, safe="")
        return f"rtsp://{user}:{pwd}@{self.host}:{self.rtsp_port}/Streaming/Channels/{stream_id}"

    def _build_ffmpeg_cmd(self, stream_id: str) -> List[str]:
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "warning",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-avioflags",
            "direct",
            "-max_delay",
            "0",
            "-analyzeduration",
            "150000",
            "-probesize",
            "65536",
            "-rtsp_transport",
            "tcp",
        ]
        cmd.extend(self._rtsp_timeout_args)
        cmd.extend(["-i", self._rtsp_url(stream_id), "-vn"])
        cmd.extend(self._encoder_args)
        cmd.append("-")
        return cmd

    def _ensure_thread_locked(self) -> None:
        if self._shutdown or not self._configured:
            return
        self._desired_running = True
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run_loop, name="rtsp-audio-worker", daemon=True
            )
            self._thread.start()

    def register_listener(self) -> None:
        with self._cond:
            self._listeners += 1
            self._last_listener_ts = time.monotonic()
            if self._configured:
                if self._state in ("idle", "error", "no_audio"):
                    self._state = "connecting"
                    self._error = ""
                self._ensure_thread_locked()
            self._cond.notify_all()

    def unregister_listener(self) -> None:
        with self._cond:
            self._listeners = max(0, self._listeners - 1)
            self._last_listener_ts = time.monotonic()
            self._cond.notify_all()

    def wait_next_chunk(
        self, last_seq: int, timeout: float = 2.0
    ) -> Tuple[int, Optional[bytes]]:
        deadline = time.monotonic() + timeout
        with self._cond:
            while not self._shutdown:
                if self._chunks and self._chunk_seq > last_seq:
                    if last_seq < 0:
                        seq, data = self._chunks[-1]
                        return seq, data
                    # Deliver oldest unread chunk in buffer to avoid skipping audio frames
                    for seq, data in self._chunks:
                        if seq > last_seq:
                            return seq, data
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return last_seq, None
                self._cond.wait(timeout=remaining)
            return last_seq, None

    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def status(self) -> Dict[str, Any]:
        with self._lock:
            age_ms = (
                int((time.monotonic() - self._last_chunk_ts) * 1000)
                if self._last_chunk_ts > 0
                else None
            )
            return {
                "state": self._state,
                "stream_id": self._stream_id,
                "content_type": self.content_type,
                "listeners": self._listeners,
                "last_chunk_age_ms": age_ms,
                "error": self._error,
            }

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._desired_running = False
            proc = self._proc
            self._proc = None
            thread = self._thread
            self._cond.notify_all()
        self._kill_proc(proc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    @staticmethod
    def _kill_proc(proc: Optional[subprocess.Popen[bytes]]) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=1.0)
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def _run_loop(self) -> None:
        while True:
            with self._cond:
                if self._shutdown or not self._configured:
                    self._state = "unconfigured" if not self._configured else "idle"
                    self._desired_running = False
                    return
                if self._listeners == 0:
                    elapsed = time.monotonic() - self._last_listener_ts
                    if elapsed >= AUDIO_IDLE_STOP_SEC:
                        self._desired_running = False
                        self._state = "idle"
                        self._error = ""
                        self._chunks.clear()
                        self._last_chunk_ts = 0.0
                        return
                gen = self._restart_generation
                sid = self._stream_id
                secret = self.password
                cmd = self._build_ffmpeg_cmd(sid)
                self._state = "connecting"
                self._error = ""

            proc: Optional[subprocess.Popen[bytes]] = None
            stderr_lines: Deque[str] = deque(maxlen=6)
            saw_chunk = False
            stalled = False
            no_audio = False

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
                with self._cond:
                    if self._shutdown or gen != self._restart_generation:
                        self._kill_proc(proc)
                        continue
                    self._proc = proc

                def drain_stderr(p: subprocess.Popen[bytes]) -> None:
                    try:
                        if p.stderr is not None:
                            for raw in iter(p.stderr.readline, b""):
                                line = raw.decode("utf-8", errors="replace").strip()
                                if line:
                                    stderr_lines.append(redact(line, secret))
                    except Exception:
                        pass

                stderr_thread = threading.Thread(
                    target=drain_stderr, args=(proc,), name="rtsp-audio-stderr", daemon=True
                )
                stderr_thread.start()

                assert proc.stdout is not None
                last_data_ts = time.monotonic()
                while True:
                    with self._cond:
                        if self._shutdown or gen != self._restart_generation:
                            break
                        if (
                            self._listeners == 0
                            and (time.monotonic() - self._last_listener_ts) >= AUDIO_IDLE_STOP_SEC
                        ):
                            break
                    if (time.monotonic() - last_data_ts) >= AUDIO_STALL_TIMEOUT_SEC:
                        stalled = True
                        break
                    fd = proc.stdout.fileno()
                    readable, _, _ = select.select([fd], [], [], 0.5)
                    if not readable:
                        if proc.poll() is not None:
                            break
                        continue
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break
                    now = time.monotonic()
                    last_data_ts = now
                    saw_chunk = True
                    with self._cond:
                        self._chunk_seq += 1
                        self._chunks.append((self._chunk_seq, chunk))
                        self._last_chunk_ts = now
                        self._state = "streaming"
                        self._error = ""
                        self._cond.notify_all()

                stderr_thread.join(timeout=0.3)
            except Exception as exc:
                with self._cond:
                    self._error = redact(str(exc), secret)[:200]
            finally:
                with self._cond:
                    if self._proc is proc:
                        self._proc = None
                self._kill_proc(proc)

            stderr_joined = " | ".join(stderr_lines)
            lower_err = stderr_joined.lower()
            if (
                "does not contain any stream" in lower_err
                or "matches no streams" in lower_err
                or "output file #0 does not contain any stream" in lower_err
            ):
                no_audio = True

            with self._cond:
                if self._shutdown:
                    self._state = "idle"
                    return
                if gen != self._restart_generation:
                    continue
                if self._listeners == 0 and (time.monotonic() - self._last_listener_ts) >= AUDIO_IDLE_STOP_SEC:
                    self._desired_running = False
                    self._state = "idle"
                    self._error = ""
                    self._chunks.clear()
                    self._last_chunk_ts = 0.0
                    return
                if no_audio:
                    self._state = "no_audio"
                    self._error = (
                        "当前码流未封装音频轨，请先在「进阶 → 音频与双向对讲」开启「主码流封装音频」"
                    )
                    self._cond.notify_all()
                elif stalled:
                    self._state = "error"
                    self._error = "音频流超时无数据，正在重试..."
                    self._cond.notify_all()
                elif not saw_chunk:
                    self._state = "error"
                    self._error = stderr_joined[:200] if stderr_joined else "音频流连接失败，正在重试..."
                    self._cond.notify_all()
                else:
                    self._state = "connecting"
                    self._cond.notify_all()

            wait_sec = 3.0 if no_audio else 1.5
            with self._cond:
                if not self._shutdown:
                    self._cond.wait(timeout=wait_sec)


def _parse_digest_challenge(header: str) -> Dict[str, str]:
    params: Dict[str, str] = {}
    if not header.lower().startswith("digest "):
        return params
    rest = header[7:]
    for match in re.finditer(r'(\w+)=(?:"([^"]*)"|([^\s,]+))', rest):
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
) -> str:
    realm = challenge.get("realm", "")
    nonce = challenge.get("nonce", "")
    opaque = challenge.get("opaque", "")
    qop_raw = challenge.get("qop", "")
    qop_opts = [p.strip() for p in qop_raw.split(",") if p.strip()]
    qop = "auth" if "auth" in qop_opts else ""
    nc = "00000001"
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


class TwoWayAudioSession:
    """ISAPI TwoWayAudio push session (open -> chunked audioData -> close).

    Never holds HikISAPI._lock while streaming chunks so PTZ/status stay responsive.
    """

    def __init__(self, cfg: AppConfig, isapi: Any) -> None:
        self._cfg = cfg
        self._isapi = isapi
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._active = False
        self._connected = False
        self._error = ""
        self._bytes_sent = 0
        self._chunks_sent = 0
        self._last_push_ts = 0.0
        self._queue: Deque[bytes] = deque(maxlen=32)
        self._thread: Optional[threading.Thread] = None
        self._gen = 0
        self._shutdown = False

    def reconfigure(self, cfg: AppConfig) -> None:
        self.stop()
        with self._lock:
            self._cfg = cfg

    def _status_locked(self) -> Dict[str, Any]:
        return {
            "active": self._active,
            "connected": self._connected,
            "bytes_sent": self._bytes_sent,
            "chunks_sent": self._chunks_sent,
            "error": self._error,
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked()

    def start(self) -> Dict[str, Any]:
        with self._cond:
            if not self._cfg.is_configured:
                raise RuntimeError("尚未配置摄像头连接信息，无法开启对讲")
            if self._active:
                return self._status_locked()
            cfg = self._cfg
            ch = cfg.channel

        # Briefly open camera two-way audio channel via HikISAPI.
        # If disabled on camera, auto-enable two_way_enabled and retry once.
        try:
            self._isapi._request(
                "PUT",
                f"/ISAPI/System/TwoWayAudio/channels/{ch}/open",
                body=b"",
                timeout=4.0,
            )
        except Exception as first_exc:
            try:
                self._isapi.update_audio_settings({"two_way_enabled": True})
                self._isapi._request(
                    "PUT",
                    f"/ISAPI/System/TwoWayAudio/channels/{ch}/open",
                    body=b"",
                    timeout=4.0,
                )
            except Exception as exc:
                msg = redact(str(exc or first_exc), cfg.password)
                with self._lock:
                    self._error = msg
                raise RuntimeError(f"无法开启摄像头对讲通道: {msg}") from exc

        with self._cond:
            self._active = True
            self._connected = False
            self._error = ""
            self._bytes_sent = 0
            self._chunks_sent = 0
            self._last_push_ts = time.monotonic()
            self._queue.clear()
            self._gen += 1
            gen = self._gen
            self._thread = threading.Thread(
                target=self._send_loop, args=(gen, cfg), name="two-way-audio", daemon=True
            )
            self._thread.start()
            return self._status_locked()

    def push_audio(self, raw: bytes, fmt: str = "alaw") -> Dict[str, Any]:
        if not raw:
            raise ValueError("音频数据为空")
        if fmt not in ("alaw", "pcm16le"):
            raise ValueError("format 仅支持 alaw 或 pcm16le")
        payload = pcm16le_to_alaw(raw) if fmt == "pcm16le" else raw
        if not payload:
            raise ValueError("音频数据长度不足")
        with self._cond:
            if not self._active:
                raise ValueError("对讲会话未开启")
            self._queue.append(payload)
            self._last_push_ts = time.monotonic()
            self._cond.notify_all()
            return self._status_locked()

    def stop(self) -> Dict[str, Any]:
        with self._cond:
            was_active = self._active
            self._active = False
            self._connected = False
            self._gen += 1
            self._queue.clear()
            thread = self._thread
            self._thread = None
            ch = self._cfg.channel
            self._cond.notify_all()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if was_active and self._cfg.is_configured:
            try:
                self._isapi._request(
                    "PUT",
                    f"/ISAPI/System/TwoWayAudio/channels/{ch}/close",
                    body=b"",
                    timeout=2.0,
                )
            except Exception:
                pass
        with self._lock:
            return self._status_locked()

    def shutdown(self) -> None:
        with self._lock:
            self._shutdown = True
        self.stop()

    def _open_chunked_audio_conn(
        self, cfg: AppConfig, uri: str
    ) -> http.client.HTTPConnection:
        # Reuse cached Digest challenge from HikISAPI when available to avoid extra RTT
        challenge: Dict[str, str] = {}
        get_cached = getattr(self._isapi, "get_cached_digest_challenge", None)
        if callable(get_cached):
            cached = get_cached()
            if cached:
                challenge = cached
        if not challenge:
            probe = http.client.HTTPConnection(cfg.host, cfg.http_port, timeout=4.0)
            try:
                probe.request("PUT", uri, body=b"", headers={"Content-Length": "0"})
                resp = probe.getresponse()
                resp.read()
                auth_hdr = resp.getheader("WWW-Authenticate", "")
                if resp.status == 401 and auth_hdr:
                    challenge = _parse_digest_challenge(auth_hdr)
            finally:
                try:
                    probe.close()
                except Exception:
                    pass

        conn = http.client.HTTPConnection(cfg.host, cfg.http_port, timeout=5.0)
        conn.connect()
        if conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        conn.putrequest("PUT", uri)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Transfer-Encoding", "chunked")
        if challenge:
            digest = _build_digest_header("PUT", uri, cfg.username, cfg.password, challenge)
            conn.putheader("Authorization", digest)
        conn.endheaders()
        return conn

    def _send_loop(self, gen: int, cfg: AppConfig) -> None:
        uri = f"/ISAPI/System/TwoWayAudio/channels/{cfg.channel}/audioData"
        conn: Optional[http.client.HTTPConnection] = None
        should_close_channel = False
        try:
            conn = self._open_chunked_audio_conn(cfg, uri)
            with self._cond:
                if not self._active or self._gen != gen:
                    return
                self._connected = True
                self._error = ""

            while True:
                chunk: Optional[bytes] = None
                with self._cond:
                    while self._active and self._gen == gen and not self._queue:
                        idle = time.monotonic() - self._last_push_ts
                        if idle >= TALK_IDLE_TIMEOUT_SEC:
                            self._active = False
                            self._connected = False
                            self._error = "对讲超过 10 秒无音频输入，已自动关闭"
                            should_close_channel = True
                            break
                        self._cond.wait(timeout=min(0.5, max(0.05, TALK_IDLE_TIMEOUT_SEC - idle)))
                    if not self._active or self._gen != gen:
                        break
                    chunk = self._queue.popleft()

                assert chunk is not None
                frame = f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n"
                conn.send(frame)
                with self._lock:
                    self._bytes_sent += len(chunk)
                    self._chunks_sent += 1
        except Exception as exc:
            with self._cond:
                if self._active and self._gen == gen:
                    self._error = redact(str(exc), cfg.password)[:200]
                    self._active = False
                    self._connected = False
                    should_close_channel = True
        finally:
            if conn is not None:
                try:
                    conn.send(b"0\r\n\r\n")
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
            with self._lock:
                if self._gen == gen:
                    self._connected = False
            if should_close_channel:
                try:
                    self._isapi._request(
                        "PUT",
                        f"/ISAPI/System/TwoWayAudio/channels/{cfg.channel}/close",
                        body=b"",
                        timeout=2.0,
                    )
                except Exception:
                    pass
