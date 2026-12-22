"""Lossless RTSP -> MP4 recorder, timelapse capture scheduler, and media file helpers."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import heapq
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .config import (
    AppConfig,
    CAPTURES_DIR,
    RECORDINGS_DIR,
    allowed_streams_for_channel,
    detect_ffmpeg_rtsp_timeout_args,
)
from .xml_utils import redact

MIN_FREE_DISK_BYTES = 500 * 1024 * 1024  # 500 MB safety floor


def disk_free_bytes(path: Path) -> int:
    target = path if path.exists() else path.parent
    try:
        return shutil.disk_usage(str(target)).free
    except OSError:
        return 0


class RTSPRecorder:
    """Lossless (-c:v copy) fragmented MP4 recorder backed by an independent ffmpeg process."""

    def __init__(
        self,
        cfg: AppConfig,
        ffmpeg_bin: str,
        recordings_dir: Path = RECORDINGS_DIR,
    ) -> None:
        self.host = cfg.host
        self.rtsp_port = cfg.rtsp_port
        self.username = cfg.username
        self.password = cfg.password
        self.channel = cfg.channel
        self._configured = cfg.is_configured
        self.ffmpeg_bin = ffmpeg_bin
        self.recordings_dir = recordings_dir
        self._rtsp_timeout_args = detect_ffmpeg_rtsp_timeout_args(ffmpeg_bin)

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._active = False
        self._stream_id = cfg.default_stream
        self._filename = ""
        self._filepath: Optional[Path] = None
        self._segment_sec = 0
        self._started_ts = 0.0
        self._error = ""
        self._stderr_lines: Deque[str] = deque(maxlen=6)

    def reconfigure(self, cfg: AppConfig) -> None:
        self.stop()
        with self._lock:
            self.host = cfg.host
            self.rtsp_port = cfg.rtsp_port
            self.username = cfg.username
            self.password = cfg.password
            self.channel = cfg.channel
            self._configured = cfg.is_configured
            valid = allowed_streams_for_channel(self.channel)
            if self._stream_id not in valid:
                self._stream_id = cfg.default_stream if cfg.default_stream in valid else valid[0]

    def _rtsp_url(self, stream_id: str) -> str:
        user = urllib.parse.quote(self.username, safe="")
        pwd = urllib.parse.quote(self.password, safe="")
        return f"rtsp://{user}:{pwd}@{self.host}:{self.rtsp_port}/Streaming/Channels/{stream_id}"

    def start(
        self, stream_id: Optional[str] = None, segment_sec: int = 0
    ) -> Dict[str, Any]:
        with self._lock:
            if not self._configured:
                raise RuntimeError("尚未配置摄像头连接信息，无法录像")
            if self._proc is not None and self._proc.poll() is None:
                return self._status_locked()

            self.recordings_dir.mkdir(parents=True, exist_ok=True)
            free_b = disk_free_bytes(self.recordings_dir)
            if free_b > 0 and free_b < MIN_FREE_DISK_BYTES:
                raise RuntimeError("磁盘剩余空间不足 500 MB，已阻止启动录像")

            valid = allowed_streams_for_channel(self.channel)
            sid = stream_id if stream_id in valid else valid[0]
            seg = max(0, min(7200, int(segment_sec)))
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")

            cmd = [
                self.ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "warning",
                "-rtsp_transport",
                "tcp",
            ]
            cmd.extend(self._rtsp_timeout_args)

            if seg >= 60:
                fname = f"rec_{ts}_{sid}_%03d.mp4"
                out_path = self.recordings_dir / fname
                cmd.extend(
                    [
                        "-i",
                        self._rtsp_url(sid),
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-f",
                        "segment",
                        "-segment_time",
                        str(seg),
                        "-reset_timestamps",
                        "1",
                        "-segment_format",
                        "mp4",
                        "-segment_format_options",
                        "movflags=+frag_keyframe+empty_moov+default_base_moof",
                        "-y",
                        str(out_path),
                    ]
                )
            else:
                fname = f"rec_{ts}_{sid}.mp4"
                out_path = self.recordings_dir / fname
                idx = 1
                while out_path.exists():
                    fname = f"rec_{ts}_{sid}_{idx}.mp4"
                    out_path = self.recordings_dir / fname
                    idx += 1
                cmd.extend(
                    [
                        "-i",
                        self._rtsp_url(sid),
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-movflags",
                        "+frag_keyframe+empty_moov+default_base_moof",
                        "-f",
                        "mp4",
                        "-y",
                        str(out_path),
                    ]
                )

            self._stderr_lines.clear()
            self._error = ""
            secret = self.password
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._proc = proc
            self._active = True
            self._stream_id = sid
            self._segment_sec = seg if seg >= 60 else 0
            self._filename = fname
            self._filepath = out_path
            self._started_ts = time.monotonic()

            threading.Thread(
                target=self._watch_proc,
                args=(proc, secret),
                name="rtsp-recorder-watch",
                daemon=True,
            ).start()
            threading.Thread(
                target=self._disk_guard_loop,
                args=(proc,),
                name="rtsp-recorder-disk-guard",
                daemon=True,
            ).start()
            return self._status_locked()

    def _disk_guard_loop(self, proc: subprocess.Popen[bytes]) -> None:
        while proc.poll() is None:
            time.sleep(10.0)
            with self._lock:
                if self._proc is not proc or not self._active:
                    return
            free_b = disk_free_bytes(self.recordings_dir)
            if free_b > 0 and free_b < MIN_FREE_DISK_BYTES:
                with self._lock:
                    self._error = "磁盘剩余空间低于 500 MB，已自动停止录像"
                self.stop()
                return

    def _watch_proc(self, proc: subprocess.Popen[bytes], secret: str) -> None:
        try:
            if proc.stderr is not None:
                for raw in iter(proc.stderr.readline, b""):
                    line = raw.decode("utf-8", errors="replace").strip()
                    if line:
                        with self._lock:
                            self._stderr_lines.append(redact(line, secret))
        except Exception:
            pass
        finally:
            rc = proc.wait()
            for pipe in (proc.stdin, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            with self._lock:
                if self._proc is proc:
                    was_active = self._active
                    self._proc = None
                    self._active = False
                    if was_active and rc != 0:
                        self._error = (
                            " | ".join(self._stderr_lines)[:240]
                            if self._stderr_lines
                            else f"录像进程异常退出 (code={rc})"
                        )

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            proc = self._proc
            self._active = False
            self._proc = None
            last_file = self._filename
            last_path = self._filepath
        if proc is not None:
            try:
                if proc.poll() is None:
                    # Send graceful 'q' to ffmpeg so MP4 trailer is flushed cleanly
                    if proc.stdin is not None:
                        try:
                            proc.stdin.write(b"q\n")
                            proc.stdin.flush()
                        except Exception:
                            pass
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
            except Exception:
                pass
            finally:
                for pipe in (proc.stdin, proc.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except Exception:
                            pass
        size = last_path.stat().st_size if (last_path and last_path.exists()) else 0
        with self._lock:
            st = self._status_locked()
        st["last_filename"] = last_file
        st["last_bytes"] = size
        return st

    def shutdown(self) -> None:
        self.stop()

    def _status_locked(self) -> Dict[str, Any]:
        running = self._proc is not None and self._proc.poll() is None and self._active
        duration_sec = round(time.monotonic() - self._started_ts, 1) if running else 0.0
        size = 0
        if self._filepath and self._filepath.exists():
            try:
                size = self._filepath.stat().st_size
            except OSError:
                size = 0
        return {
            "recording": running,
            "stream_id": self._stream_id,
            "segment_sec": self._segment_sec,
            "filename": self._filename if running else "",
            "duration_sec": duration_sec,
            "bytes": size if running else 0,
            "error": self._error,
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked()


class TimelapseWorker:
    """Periodic snapshot capture scheduler writing JPEGs into captures/."""

    def __init__(
        self,
        capture_fn: Callable[[], Tuple[bytes, str]],
        captures_dir: Path = CAPTURES_DIR,
    ) -> None:
        self._capture_fn = capture_fn
        self._captures_dir = captures_dir
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._interval_sec = 30
        self._count = 0
        self._last_file = ""
        self._last_capture_time = ""
        self._error = ""

    def start(self, interval_sec: int = 30) -> Dict[str, Any]:
        interval = max(5, min(3600, int(interval_sec)))
        with self._lock:
            if self._running:
                self._interval_sec = interval
                return self._status_locked()
            self._interval_sec = interval
            self._running = True
            self._count = 0
            self._error = ""
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="timelapse-worker", daemon=True
            )
            self._thread.start()
            return self._status_locked()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._running = False
            self._stop_event.set()
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            return self._status_locked()

    def shutdown(self) -> None:
        self.stop()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                jpg, _source = self._capture_fn()
                self._captures_dir.mkdir(parents=True, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                fname = f"tl_{ts}.jpg"
                out_path = self._captures_dir / fname
                idx = 1
                while out_path.exists():
                    fname = f"tl_{ts}_{idx}.jpg"
                    out_path = self._captures_dir / fname
                    idx += 1
                out_path.write_bytes(jpg)
                with self._lock:
                    self._count += 1
                    self._last_file = fname
                    self._last_capture_time = datetime.now().strftime("%H:%M:%S")
                    self._error = ""
            except Exception as exc:
                with self._lock:
                    self._error = str(exc)[:200]
            with self._lock:
                wait_sec = self._interval_sec
                if not self._running:
                    break
            self._stop_event.wait(timeout=wait_sec)

    def _status_locked(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "interval_sec": self._interval_sec,
            "count": self._count,
            "last_filename": self._last_file,
            "last_capture_time": self._last_capture_time,
            "error": self._error,
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked()


def list_media_files(
    directory: Path, allowed_exts: Tuple[str, ...], limit: int = 60
) -> List[Dict[str, Any]]:
    if not directory.is_dir():
        return []
    items: List[Tuple[float, str, int]] = []
    try:
        with os.scandir(directory) as it:
            for entry in it:
                name = entry.name
                dot = name.rfind(".")
                if dot < 0 or name[dot:].lower() not in allowed_exts:
                    continue
                try:
                    if not entry.is_file():
                        continue
                    st = entry.stat()
                except OSError:
                    continue
                items.append((st.st_mtime, name, st.st_size))
    except OSError:
        return []
    top = heapq.nlargest(limit, items, key=lambda x: x[0])
    return [
        {
            "name": name,
            "bytes": size,
            "mtime": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }
        for mtime, name, size in top
    ]


def resolve_safe_media_path(
    directory: Path, filename: str, allowed_exts: Tuple[str, ...]
) -> Path:
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("无效的文件名")
    root = directory.resolve()
    target = (root / filename).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("非法文件路径") from exc
    if target.suffix.lower() not in allowed_exts:
        raise ValueError("不支持的文件类型")
    return target


class AlertStreamWorker:
    """Opt-in listener for Hikvision /ISAPI/Event/notification/alertStream."""

    def __init__(
        self,
        cfg: AppConfig,
        capture_fn: Optional[Callable[[], Tuple[bytes, str]]] = None,
        captures_dir: Path = CAPTURES_DIR,
    ) -> None:
        self._cfg = cfg
        self._capture_fn = capture_fn
        self._captures_dir = captures_dir
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._connected = False
        self._error = ""
        self._events: Deque[Dict[str, Any]] = deque(maxlen=50)
        self._event_seq = 0
        self._auto_snapshot = False
        self._cooldown_sec = 10
        self._last_snapshot_ts: Optional[float] = None
        self._resp: Any = None

    def reconfigure(self, cfg: AppConfig) -> None:
        was_running = self.status()["running"]
        self.stop()
        with self._lock:
            self._cfg = cfg
        if was_running and cfg.is_configured:
            self.start()

    def configure(
        self,
        auto_snapshot: Optional[bool] = None,
        cooldown_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if auto_snapshot is not None:
                self._auto_snapshot = bool(auto_snapshot)
            if cooldown_sec is not None:
                self._cooldown_sec = max(3, min(300, int(cooldown_sec)))
            return self._status_locked()

    def start(
        self,
        auto_snapshot: Optional[bool] = None,
        cooldown_sec: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if auto_snapshot is not None:
                self._auto_snapshot = bool(auto_snapshot)
            if cooldown_sec is not None:
                self._cooldown_sec = max(3, min(300, int(cooldown_sec)))
            if not self._cfg.is_configured:
                raise RuntimeError("尚未配置摄像头连接信息")
            if self._running:
                return self._status_locked()
            self._running = True
            self._connected = False
            self._error = ""
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop, name="alert-stream", daemon=True
            )
            self._thread.start()
            return self._status_locked()

    def stop(self) -> Dict[str, Any]:
        with self._lock:
            self._running = False
            self._connected = False
            self._stop_event.set()
            resp = self._resp
            self._resp = None
            thread = self._thread
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            return self._status_locked()

    def shutdown(self) -> None:
        self.stop()

    def clear_events(self) -> None:
        with self._lock:
            self._events.clear()

    @staticmethod
    def parse_alert_xml(xml_text: str) -> Optional[Dict[str, Any]]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return None

        def find_local(tag: str) -> str:
            for el in root.iter():
                if el.tag.split("}", 1)[-1] == tag and el.text:
                    return el.text.strip()
            return ""

        event_type = find_local("eventType")
        event_state = find_local("eventState")
        if not event_type or event_type.lower() == "videoloss":
            return None
        if event_state and event_state.lower() != "active":
            return None
        return {
            "time": datetime.now().strftime("%H:%M:%S"),
            "type": event_type,
            "state": event_state or "active",
            "description": find_local("eventDescription") or event_type,
            "channel": find_local("channelID") or "1",
        }

    def _record_event(self, ev: Dict[str, Any]) -> Dict[str, Any]:
        do_snap = False
        with self._lock:
            self._event_seq += 1
            ev["id"] = self._event_seq
            self._events.appendleft(ev)
            now = time.monotonic()
            if (
                self._auto_snapshot
                and self._capture_fn is not None
                and (
                    self._last_snapshot_ts is None
                    or (now - self._last_snapshot_ts) >= self._cooldown_sec
                )
            ):
                self._last_snapshot_ts = now
                do_snap = True
        if do_snap:
            threading.Thread(
                target=self._capture_for_event,
                args=(ev,),
                name="alert-auto-snap",
                daemon=True,
            ).start()
        return ev

    def _capture_for_event(self, ev: Dict[str, Any]) -> None:
        cap_fn = self._capture_fn
        if cap_fn is None:
            return
        try:
            jpg, _ = cap_fn()
            self._captures_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_type = "".join(
                ch for ch in str(ev.get("type", "event")) if ch.isalnum() or ch in ("_", "-")
            )[:24] or "event"
            fname = f"alert_{ts}_{safe_type}.jpg"
            out_path = self._captures_dir / fname
            idx = 1
            while out_path.exists():
                fname = f"alert_{ts}_{safe_type}_{idx}.jpg"
                out_path = self._captures_dir / fname
                idx += 1
            out_path.write_bytes(jpg)
            with self._lock:
                ev["snapshot"] = fname
        except Exception:
            pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                cfg = self._cfg
                if not self._running or not cfg.is_configured:
                    return
            base = f"http://{cfg.host}:{cfg.http_port}"
            pw_mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            pw_mgr.add_password(None, f"{base}/", cfg.username, cfg.password)
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                urllib.request.HTTPDigestAuthHandler(pw_mgr),
            )
            url = f"{base}/ISAPI/Event/notification/alertStream"
            resp = None
            try:
                req = urllib.request.Request(url, method="GET")
                resp = opener.open(req, timeout=15.0)
                with self._lock:
                    self._resp = resp
                    self._connected = True
                    self._error = ""
                buf = ""
                while not self._stop_event.is_set():
                    chunk = resp.read(2048)
                    if not chunk:
                        break
                    buf += chunk.decode("utf-8", errors="replace")
                    if len(buf) > 131072:
                        buf = buf[-32768:]
                    while "<EventNotificationAlert" in buf and "</EventNotificationAlert>" in buf:
                        s = buf.find("<EventNotificationAlert")
                        e = buf.find("</EventNotificationAlert>", s) + len("</EventNotificationAlert>")
                        xml_chunk = buf[s:e]
                        buf = buf[e:]
                        ev = self.parse_alert_xml(xml_chunk)
                        if ev:
                            self._record_event(ev)
            except Exception as exc:
                if not self._stop_event.is_set():
                    with self._lock:
                        self._connected = False
                        self._error = redact(str(exc), cfg.password)[:200]
            finally:
                with self._lock:
                    if self._resp is resp:
                        self._resp = None
                    self._connected = False
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
            if not self._stop_event.is_set():
                self._stop_event.wait(timeout=3.0)

    def _status_locked(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "connected": self._connected,
            "error": self._error,
            "auto_snapshot": self._auto_snapshot,
            "cooldown_sec": self._cooldown_sec,
            "events": list(self._events),
        }

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return self._status_locked()
