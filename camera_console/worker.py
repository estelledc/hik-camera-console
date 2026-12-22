"""Shared ffmpeg RTSP -> MJPEG pipeline fanned out to browser viewers."""

from __future__ import annotations

from collections import deque
import os
import select
import subprocess
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple
import urllib.parse

from .config import (
    AppConfig,
    IDLE_STOP_SEC,
    STREAM_STALL_TIMEOUT_SEC,
    allowed_streams_for_channel,
    detect_ffmpeg_rtsp_timeout_args,
    stream_labels_for_channel,
)
from .xml_utils import redact


class RTSPMjpegWorker:
    """Single shared ffmpeg RTSP -> MJPEG worker."""

    def __init__(self, cfg: AppConfig, ffmpeg_bin: str) -> None:
        self.host = cfg.host
        self.rtsp_port = cfg.rtsp_port
        self.username = cfg.username
        self.password = cfg.password
        self.channel = cfg.channel
        self.quality = cfg.mjpeg_quality
        self.ffmpeg_bin = ffmpeg_bin
        self._configured = cfg.is_configured
        self._rtsp_timeout_args = detect_ffmpeg_rtsp_timeout_args(ffmpeg_bin)

        self._stream_id = cfg.default_stream
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest_frame: Optional[bytes] = None
        self._latest_mjpeg_part: Optional[bytes] = None
        self._frame_seq = 0
        self._last_frame_ts = 0.0
        self._frame_times: Deque[float] = deque(maxlen=40)
        self._state = "idle" if self._configured else "unconfigured"
        self._error = "" if self._configured else "尚未配置摄像头密码"
        self._viewers = 0
        self._last_viewer_ts = 0.0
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
            self.quality = cfg.mjpeg_quality
            self._configured = cfg.is_configured
            valid = allowed_streams_for_channel(self.channel)
            if self._stream_id not in valid:
                self._stream_id = cfg.default_stream if cfg.default_stream in valid else valid[0]
            self._restart_generation += 1
            self._latest_frame = None
            self._latest_mjpeg_part = None
            self._last_frame_ts = 0.0
            self._frame_times.clear()
            proc = self._proc
            self._proc = None
            if self._configured:
                self._state = "connecting" if self._viewers > 0 else "idle"
                self._error = ""
                if self._viewers > 0:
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
            "+nobuffer+discardcorrupt",
            "-flags",
            "low_delay",
            "-avioflags",
            "direct",
            "-max_delay",
            "0",
            "-thread_type",
            "slice",
            "-threads",
            "2",
            "-analyzeduration",
            "150000",
            "-probesize",
            "65536",
            "-rtsp_transport",
            "tcp",
        ]
        cmd.extend(self._rtsp_timeout_args)
        cmd.extend(
            [
                "-i",
                self._rtsp_url(stream_id),
                "-an",
                "-vsync",
                "0",
                "-flush_packets",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-thread_type",
                "slice",
                "-threads",
                "2",
                "-huffman",
                "default",
                "-q:v",
                str(self.quality),
                "-",
            ]
        )
        return cmd

    def _ensure_thread_locked(self) -> None:
        if not self._configured or self._shutdown:
            return
        self._desired_running = True
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._run_loop, name="rtsp-mjpeg", daemon=True
            )
            self._thread.start()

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
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass

    def register_viewer(self) -> None:
        with self._cond:
            self._viewers += 1
            self._last_viewer_ts = time.monotonic()
            self._ensure_thread_locked()
            self._cond.notify_all()

    def unregister_viewer(self) -> None:
        with self._cond:
            self._viewers = max(0, self._viewers - 1)
            self._last_viewer_ts = time.monotonic()
            self._cond.notify_all()

    def switch_stream(self, stream_id: str) -> None:
        with self._cond:
            allowed = allowed_streams_for_channel(self.channel)
            if stream_id not in allowed:
                raise ValueError(f"不支持的码流: {stream_id}")
            if (
                self._stream_id == stream_id
                and self._desired_running
                and self._state == "streaming"
            ):
                return
            self._stream_id = stream_id
            self._restart_generation += 1
            self._latest_frame = None
            self._latest_mjpeg_part = None
            self._last_frame_ts = 0.0
            self._frame_times.clear()
            self._state = "connecting" if self._configured else "unconfigured"
            self._error = "" if self._configured else "尚未配置摄像头密码"
            proc = self._proc
            self._proc = None
            self._ensure_thread_locked()
            self._cond.notify_all()
        self._kill_proc(proc)

    def set_quality(self, quality: int) -> bool:
        q = max(1, min(15, int(quality)))
        with self._cond:
            if self.quality == q:
                return False
            self.quality = q
            self._restart_generation += 1
            self._state = "connecting" if self._configured else "unconfigured"
            self._error = "" if self._configured else "尚未配置摄像头密码"
            self._frame_times.clear()
            proc = self._proc
            self._proc = None
            if self._viewers > 0:
                self._ensure_thread_locked()
            self._cond.notify_all()
        self._kill_proc(proc)
        return True

    def restart(self) -> None:
        with self._cond:
            self._restart_generation += 1
            self._state = "connecting" if self._configured else "unconfigured"
            self._error = "" if self._configured else "尚未配置摄像头密码"
            self._frame_times.clear()
            proc = self._proc
            self._proc = None
            self._ensure_thread_locked()
            self._cond.notify_all()
        self._kill_proc(proc)

    def is_shutdown(self) -> bool:
        with self._lock:
            return self._shutdown

    def shutdown(self) -> None:
        with self._cond:
            self._shutdown = True
            self._desired_running = False
            self._restart_generation += 1
            proc = self._proc
            self._proc = None
            thread = self._thread
            self._cond.notify_all()
        self._kill_proc(proc)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    def get_latest_frame(self) -> Optional[bytes]:
        with self._lock:
            return self._latest_frame

    def get_latest_frame_with_seq(self) -> Tuple[int, Optional[bytes]]:
        with self._lock:
            return self._frame_seq, self._latest_frame

    def get_latest_mjpeg_part_with_seq(self) -> Tuple[int, Optional[bytes]]:
        with self._lock:
            return self._frame_seq, self._latest_mjpeg_part

    def wait_next_frame(
        self, last_seq: int, timeout: float = 2.0
    ) -> Tuple[int, Optional[bytes]]:
        with self._cond:
            if self._frame_seq == last_seq and not self._shutdown:
                self._cond.wait(timeout=timeout)
            if self._frame_seq != last_seq and self._latest_frame is not None:
                return self._frame_seq, self._latest_frame
            return self._frame_seq, None

    def wait_next_mjpeg_part(
        self, last_seq: int, timeout: float = 2.0
    ) -> Tuple[int, Optional[bytes]]:
        with self._cond:
            if self._frame_seq == last_seq and not self._shutdown:
                self._cond.wait(timeout=timeout)
            if self._frame_seq != last_seq and self._latest_mjpeg_part is not None:
                return self._frame_seq, self._latest_mjpeg_part
            return self._frame_seq, None

    def status(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            fps = 0.0
            age_ms: Optional[int] = None
            if self._last_frame_ts > 0:
                age_ms = int((now - self._last_frame_ts) * 1000)
            if len(self._frame_times) >= 2 and (age_ms is None or age_ms < 3000):
                span = self._frame_times[-1] - self._frame_times[0]
                if span > 0:
                    fps = round((len(self._frame_times) - 1) / span, 1)
            labels = stream_labels_for_channel(self.channel)
            return {
                "state": self._state,
                "stream_id": self._stream_id,
                "stream_label": labels.get(self._stream_id, self._stream_id),
                "viewers": self._viewers,
                "fps": fps,
                "frame_seq": self._frame_seq,
                "last_frame_age_ms": age_ms,
                "mjpeg_quality": self.quality,
                "error": self._error,
            }

    def _run_loop(self) -> None:
        backoff = 1.0
        while True:
            with self._cond:
                if self._shutdown or not self._configured:
                    self._state = "idle" if self._configured else "unconfigured"
                    self._desired_running = False
                    return
                if self._viewers == 0:
                    idle_elapsed = time.monotonic() - self._last_viewer_ts
                    if self._last_viewer_ts > 0 and idle_elapsed >= IDLE_STOP_SEC:
                        self._desired_running = False
                        self._state = "idle"
                        self._frame_times.clear()
                        return
                gen = self._restart_generation
                stream_id = self._stream_id
                password_snapshot = self.password
                if self._state != "reconnecting":
                    self._state = "connecting"
                self._error = ""
                cmd = self._build_ffmpeg_cmd(stream_id)

            stderr_lines: Deque[str] = deque(maxlen=8)
            stderr_lock = threading.Lock()
            proc: Optional[subprocess.Popen[bytes]] = None
            got_frame = False
            stalled = False
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    bufsize=0,
                )
                with self._cond:
                    if self._shutdown or not self._configured or self._restart_generation != gen:
                        self._kill_proc(proc)
                        continue
                    self._proc = proc

                def drain_stderr(pipe: Any, secret: str) -> None:
                    try:
                        for raw_line in iter(pipe.readline, b""):
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if line:
                                with stderr_lock:
                                    stderr_lines.append(redact(line, secret))
                    except Exception:
                        pass

                threading.Thread(
                    target=drain_stderr,
                    args=(proc.stderr, password_snapshot),
                    daemon=True,
                ).start()

                buf = bytearray()
                scan_pos = 2
                stdout = proc.stdout
                assert stdout is not None
                stdout_fd = stdout.fileno()
                last_activity = time.monotonic()
                last_idle_check = last_activity
                while True:
                    if self._shutdown or not self._configured or self._restart_generation != gen:
                        break
                    now_loop = time.monotonic()
                    if (now_loop - last_idle_check) >= 1.0:
                        last_idle_check = now_loop
                        with self._cond:
                            if (
                                self._viewers == 0
                                and (now_loop - self._last_viewer_ts) >= IDLE_STOP_SEC
                            ):
                                break
                    ready, _, _ = select.select([stdout_fd], [], [], 1.0)
                    if not ready:
                        if (time.monotonic() - last_activity) >= STREAM_STALL_TIMEOUT_SEC:
                            stalled = True
                            break
                        continue
                    chunk = os.read(stdout_fd, 131072)
                    if not chunk:
                        break
                    last_activity = time.monotonic()
                    buf.extend(chunk)
                    if len(buf) > 4 * 1024 * 1024:
                        buf.clear()
                        scan_pos = 2
                        continue
                    latest_in_chunk: Optional[bytes] = None
                    while True:
                        if len(buf) < 2:
                            scan_pos = 2
                            break
                        if buf[0] != 0xFF or buf[1] != 0xD8:
                            soi = buf.find(b"\xff\xd8")
                            if soi < 0:
                                del buf[:-1]
                                scan_pos = 2
                                break
                            del buf[:soi]
                            scan_pos = 2
                        eoi = buf.find(b"\xff\xd9", scan_pos)
                        if eoi < 0:
                            # Resume scanning near the boundary of what we already checked
                            scan_pos = max(2, len(buf) - 1)
                            break
                        latest_in_chunk = bytes(buf[: eoi + 2])
                        del buf[: eoi + 2]
                        scan_pos = 2
                    if latest_in_chunk is not None:
                        now = time.monotonic()
                        got_frame = True
                        backoff = 1.0
                        mjpeg_part = (
                            b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                            + str(len(latest_in_chunk)).encode("ascii")
                            + b"\r\n\r\n"
                            + latest_in_chunk
                            + b"\r\n"
                        )
                        with self._cond:
                            self._latest_frame = latest_in_chunk
                            self._latest_mjpeg_part = mjpeg_part
                            self._frame_seq += 1
                            self._last_frame_ts = now
                            self._frame_times.append(now)
                            self._state = "streaming"
                            self._error = ""
                            self._cond.notify_all()
            except Exception as exc:
                with stderr_lock:
                    stderr_lines.append(redact(str(exc), password_snapshot))
            finally:
                with self._cond:
                    if self._proc is proc:
                        self._proc = None
                self._kill_proc(proc)

            with self._cond:
                if self._shutdown or not self._configured:
                    self._state = "idle" if self._configured else "unconfigured"
                    self._desired_running = False
                    return
                if self._restart_generation != gen:
                    backoff = 1.0
                    continue
                if (
                    self._viewers == 0
                    and (time.monotonic() - self._last_viewer_ts) >= IDLE_STOP_SEC
                ):
                    self._desired_running = False
                    self._state = "idle"
                    self._frame_times.clear()
                    return
                with stderr_lock:
                    err_snapshot = list(stderr_lines)
                if stalled:
                    err_msg = "视频流超时无画面，正在自动重连"
                elif err_snapshot:
                    err_msg = " | ".join(err_snapshot)
                else:
                    err_msg = "流已断开" if got_frame else "无法连接到 RTSP 码流"
                self._state = "reconnecting"
                self._error = err_msg[:260]
                self._cond.notify_all()
                wait_sec = backoff
                backoff = min(8.0, backoff * 1.5)

            end_wait = time.monotonic() + wait_sec
            with self._cond:
                while (
                    not self._shutdown
                    and self._restart_generation == gen
                    and time.monotonic() < end_wait
                ):
                    self._cond.wait(timeout=max(0.05, end_wait - time.monotonic()))
