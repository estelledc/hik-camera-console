"""Configuration loading, constants, and environment discovery."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Dict, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.local.json"
INDEX_PATH = BASE_DIR / "index.html"
STATIC_DIR = BASE_DIR / "static"
CAPTURES_DIR = BASE_DIR / "captures"
RECORDINGS_DIR = BASE_DIR / "recordings"

DEFAULT_SPECIAL_PRESETS = frozenset(
    {34, 35, 36, 37, 38, 39, 40, 45, 92, 93, 94, 95, 102, 103, 104, 105}
)
DANGEROUS_PRESET_ID = 94

STREAM_LABELS: Dict[str, str] = {
    "101": "主码流 1080P (1920×1080)",
    "103": "均衡 576P (704×576)",
    "102": "流畅 288P (352×288)",
}
ALLOWED_STREAMS: Tuple[str, ...] = tuple(STREAM_LABELS.keys())

QUALITY_PRESETS: Dict[str, Dict[str, Any]] = {
    "ultra1080": {
        "label": "极限原画 1080P",
        "width": 1920,
        "height": 1080,
        "codec": "H.265",
        "max_fps": 25,
        "bitrate_kbps": 8192,
        "quality_control": "CBR",
        "mjpeg_quality": 1,
    },
    "fine1080_265": {
        "label": "极清 1080P (H.265)",
        "width": 1920,
        "height": 1080,
        "codec": "H.265",
        "max_fps": 25,
        "bitrate_kbps": 4096,
        "quality_control": "CBR",
        "mjpeg_quality": 2,
    },
    "hd1080_264": {
        "label": "推荐 1080P (1M 甜点)",
        "width": 1920,
        "height": 1080,
        "codec": "H.264",
        "h264_profile": "High",
        "max_fps": 20,
        "bitrate_kbps": 1024,
        "quality_control": "CBR",
        "mjpeg_quality": 2,
    },
    "hd960": {
        "label": "高清 960P (4:3)",
        "width": 1280,
        "height": 960,
        "codec": "H.264",
        "h264_profile": "Main",
        "max_fps": 20,
        "bitrate_kbps": 3072,
        "quality_control": "CBR",
        "mjpeg_quality": 3,
    },
    "std720": {
        "label": "标准 720P",
        "width": 1280,
        "height": 720,
        "codec": "H.264",
        "h264_profile": "Main",
        "max_fps": 15,
        "bitrate_kbps": 2048,
        "quality_control": "CBR",
        "mjpeg_quality": 4,
    },
    "eco720": {
        "label": "省流 720P",
        "width": 1280,
        "height": 720,
        "codec": "H.264",
        "h264_profile": "Main",
        "max_fps": 10,
        "bitrate_kbps": 1024,
        "quality_control": "CBR",
        "mjpeg_quality": 5,
    },
}

CONTINUOUS_SAFETY_TIMEOUT_SEC = 8.0
IDLE_STOP_SEC = 15.0
STREAM_STALL_TIMEOUT_SEC = 12.0
RTSP_IO_TIMEOUT_US = 5_000_000
MAX_REQUEST_BODY_BYTES = 65536
CAPS_CACHE_TTL_SEC = 300.0


def stream_labels_for_channel(channel: int = 1) -> Dict[str, str]:
    ch = max(1, int(channel))
    if ch == 1:
        return dict(STREAM_LABELS)
    return {
        f"{ch}01": f"主码流 ({ch}01)",
        f"{ch}03": f"第三码流 ({ch}03)",
        f"{ch}02": f"子码流 ({ch}02)",
    }


def format_stream_label(
    stream_id: str, width: str = "", height: str = "", channel: int = 1
) -> str:
    ch = max(1, int(channel))
    role_map = {
        f"{ch}01": "主码流",
        f"{ch}03": "第三码流",
        f"{ch}02": "子码流",
    }
    role = role_map.get(stream_id, f"码流 {stream_id}")
    if width.isdigit() and height.isdigit():
        w, h = int(width), int(height)
        return f"{role} {h}P ({w}×{h})"
    return stream_labels_for_channel(ch).get(stream_id, role)


def allowed_streams_for_channel(channel: int = 1) -> Tuple[str, ...]:
    return tuple(stream_labels_for_channel(channel).keys())

FORBIDDEN_ENDPOINTS: Tuple[str, ...] = (
    "/ISAPI/System/Network/ports",
    "/ISAPI/System/Network/wireless",
    "/ISAPI/Streaming/capabilities",
    "/ISAPI/Image/channels/1/supplementLight",
    "/ISAPI/PTZCtrl/channels/1/homeposition",
    "/ISAPI/PTZCtrl/channels/1/PTZOSDCfg",
    "/ISAPI/PTZCtrl/channels/1/onepushfoucs/status",
    "/ISAPI/PTZCtrl/channels/1/limit",
    "/ISAPI/PTZCtrl/channels/1/prioritize",
    "/ISAPI/PTZCtrl/channels/1/focus",
    "/ISAPI/PTZCtrl/channels/1/iris",
)


@dataclass(frozen=True)
class AppConfig:
    host: str = "192.168.1.64"
    http_port: int = 80
    rtsp_port: int = 554
    username: str = "admin"
    password: str = ""
    channel: int = 1
    listen_host: str = "127.0.0.1"
    listen_port: int = 8765
    default_stream: str = "101"
    mjpeg_quality: int = 2
    mac: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self.host.strip() and self.username.strip() and self.password)

    def public_dict(self) -> Dict[str, object]:
        """Return safe config summary without ever exposing the password."""
        return {
            "host": self.host,
            "http_port": self.http_port,
            "rtsp_port": self.rtsp_port,
            "username": self.username,
            "has_password": bool(self.password),
            "configured": self.is_configured,
            "channel": self.channel,
            "listen_host": self.listen_host,
            "listen_port": self.listen_port,
            "default_stream": self.default_stream,
            "mjpeg_quality": self.mjpeg_quality,
            "mac": self.mac,
        }


def load_config(
    config_path: Path = CONFIG_PATH, *, allow_incomplete: bool = False
) -> AppConfig:
    raw: Dict[str, object] = {
        "host": "192.168.1.64",
        "http_port": 80,
        "rtsp_port": 554,
        "username": "admin",
        "password": "",
        "channel": 1,
        "listen_host": "127.0.0.1",
        "listen_port": 8765,
        "default_stream": "101",
        "mjpeg_quality": 2,
        "mac": "",
    }
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as f:
            file_cfg = json.load(f)
        if isinstance(file_cfg, dict):
            raw.update(file_cfg)

    env_map = {
        "HIK_HOST": ("host", str),
        "HIK_HTTP_PORT": ("http_port", int),
        "HIK_RTSP_PORT": ("rtsp_port", int),
        "HIK_USER": ("username", str),
        "HIK_PASSWORD": ("password", str),
        "HIK_CHANNEL": ("channel", int),
        "HIK_LISTEN_HOST": ("listen_host", str),
        "HIK_PORT": ("listen_port", int),
        "HIK_STREAM": ("default_stream", str),
        "HIK_MJPEG_QUALITY": ("mjpeg_quality", int),
        "HIK_MAC": ("mac", str),
    }
    for env_key, (cfg_key, caster) in env_map.items():
        val = os.environ.get(env_key)
        if val is not None and val != "":
            raw[cfg_key] = caster(val)

    channel = max(1, min(64, int(raw["channel"])))  # type: ignore[arg-type]
    valid_streams = allowed_streams_for_channel(channel)
    default_stream = str(raw["default_stream"])
    if default_stream not in valid_streams:
        default_stream = valid_streams[0]
    mjpeg_quality = max(1, min(15, int(raw["mjpeg_quality"])))  # type: ignore[arg-type]
    password = str(raw["password"])
    if not password and not allow_incomplete:
        raise RuntimeError(
            "Missing camera password. Configure config.local.json or HIK_PASSWORD."
        )

    return AppConfig(
        host=str(raw["host"]).strip(),
        http_port=max(1, min(65535, int(raw["http_port"]))),  # type: ignore[arg-type]
        rtsp_port=max(1, min(65535, int(raw["rtsp_port"]))),  # type: ignore[arg-type]
        username=str(raw["username"]).strip() or "admin",
        password=password,
        channel=channel,
        listen_host=str(raw["listen_host"]).strip() or "127.0.0.1",
        listen_port=max(1, min(65535, int(raw["listen_port"]))),  # type: ignore[arg-type]
        default_stream=default_stream,
        mjpeg_quality=mjpeg_quality,
        mac=str(raw.get("mac") or "").strip().lower(),
    )


def save_config(cfg: AppConfig, config_path: Path = CONFIG_PATH) -> None:
    """Persist configuration atomically with strict 0600 permissions."""
    payload = {
        "host": cfg.host,
        "http_port": cfg.http_port,
        "rtsp_port": cfg.rtsp_port,
        "username": cfg.username,
        "password": cfg.password,
        "channel": cfg.channel,
        "listen_host": cfg.listen_host,
        "listen_port": cfg.listen_port,
        "default_stream": cfg.default_stream,
        "mjpeg_quality": cfg.mjpeg_quality,
    }
    if cfg.mac:
        payload["mac"] = cfg.mac
    content = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path = config_path.with_suffix(".tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(str(tmp_path), 0o600)
    os.replace(str(tmp_path), str(config_path))
    os.chmod(str(config_path), 0o600)


def find_ffmpeg() -> str:
    env_bin = os.environ.get("HIK_FFMPEG")
    if env_bin and os.path.isfile(env_bin) and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("ffmpeg")
    if found:
        return found
    home = Path.home()
    candidates = (
        str(home / ".local" / "bin" / "ffmpeg"),
        str(home / "bin" / "ffmpeg"),
        "/opt/homebrew/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
        "/usr/bin/ffmpeg",
    )
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError(
        "ffmpeg not found. Please install ffmpeg first (brew install ffmpeg) or set HIK_FFMPEG."
    )


_RTSP_TIMEOUT_CACHE: Dict[Tuple[str, int], Tuple[str, ...]] = {}
_RTSP_TIMEOUT_CACHE_LOCK = threading.Lock()


def detect_ffmpeg_rtsp_timeout_args(
    ffmpeg_bin: str, timeout_us: int = RTSP_IO_TIMEOUT_US
) -> Tuple[str, ...]:
    """Detect the RTSP socket I/O timeout flag supported by this ffmpeg binary."""
    cache_key = (ffmpeg_bin, timeout_us)
    with _RTSP_TIMEOUT_CACHE_LOCK:
        cached = _RTSP_TIMEOUT_CACHE.get(cache_key)
        if cached is not None:
            return cached
    result: Tuple[str, ...] = ()
    try:
        out = subprocess.check_output(
            [ffmpeg_bin, "-hide_banner", "-h", "demuxer=rtsp"],
            text=True,
            stderr=subprocess.STDOUT,
            timeout=3.0,
        )
        for line in out.splitlines():
            stripped = line.strip()
            if stripped.startswith("-timeout") and "socket" in stripped.lower():
                result = ("-timeout", str(timeout_us))
                break
            if stripped.startswith("-stimeout"):
                result = ("-stimeout", str(timeout_us))
                break
    except Exception:
        result = ()
    with _RTSP_TIMEOUT_CACHE_LOCK:
        _RTSP_TIMEOUT_CACHE[cache_key] = result
    return result
