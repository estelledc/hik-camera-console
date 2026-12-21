"""Agent-friendly CLI for controlling every feature of the Hikvision Camera Console.

Zero third-party dependencies (Python 3.9+ stdlib only). Outputs structured JSON
by default so AI agents and scripts can reliably inspect and drive every camera
and console capability.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .config import (
    CAPTURES_DIR,
    CONFIG_PATH,
    CONTINUOUS_SAFETY_TIMEOUT_SEC,
    DANGEROUS_PRESET_ID,
    QUALITY_PRESETS,
    find_ffmpeg,
    load_config,
)
from .discovery import discover_cameras
from .isapi import HikISAPI
from .xml_utils import redact

COMMAND_SCHEMA: List[Dict[str, Any]] = [
    {"command": "commands", "safety": "read", "summary": "输出所有 Agent 可用 CLI 命令与安全级别目录"},
    {"command": "health", "safety": "read", "summary": "获取本地控制台服务健康状态与工作线程状态"},
    {"command": "status", "safety": "read", "summary": "获取实时云台姿态、视频流、音频、录像与定时抓拍状态"},
    {"command": "info", "safety": "read", "summary": "获取摄像头型号、固件、能力范围、姿态与码流清单"},
    {"command": "overview", "safety": "read", "summary": "获取系统、时间、网络、图像、叠加、巡航、智能事件与音频总览"},
    {"command": "discover", "safety": "read", "summary": "通过 SADP 组播与 ARP 扫描局域网海康设备"},
    {"command": "config get", "safety": "read", "summary": "读取当前非敏感连接配置（不含密码）"},
    {"command": "config set", "safety": "write", "summary": "更新连接配置并重连摄像头"},
    {"command": "time sync", "safety": "write", "summary": "将本机当前时间同步到摄像头"},
    {"command": "ptz status", "safety": "read", "summary": "获取当前云台水平/俯仰/变焦位置"},
    {"command": "ptz move", "safety": "write", "summary": "控制云台方向与变焦（默认安全点动 400ms）"},
    {"command": "ptz stop", "safety": "write", "summary": "立即停止云台运动"},
    {"command": "ptz goto", "safety": "write", "summary": "云台绝对定位跳转（水平/俯仰/变焦）"},
    {"command": "ptz box3d", "safety": "write", "summary": "执行 3D 框选定位放大 (0-255 坐标)"},
    {"command": "preset list", "safety": "read", "summary": "列出所有自定义预置位与内置特殊指令预置位"},
    {"command": "preset goto <id>", "safety": "write", "summary": "调用预置位（94 远程重启需 --confirm-reboot）"},
    {"command": "preset set <id>", "safety": "write", "summary": "保存当前视角为自定义预置位（保护内置指令位）"},
    {"command": "preset delete <id>", "safety": "destructive", "summary": "删除自定义预置位"},
    {"command": "patrol list", "safety": "read", "summary": "列出所有巡航路径"},
    {"command": "patrol save <id>", "safety": "write", "summary": "创建或更新巡航路径"},
    {"command": "patrol start <id>", "safety": "write", "summary": "启动指定巡航路径"},
    {"command": "patrol stop <id>", "safety": "write", "summary": "停止指定巡航路径"},
    {"command": "patrol delete <id>", "safety": "destructive", "summary": "删除指定巡航路径"},
    {"command": "park get", "safety": "read", "summary": "获取空闲守望配置"},
    {"command": "park set", "safety": "write", "summary": "配置空闲守望开关、空闲时间与回位预置位"},
    {"command": "stream list", "safety": "read", "summary": "列出各码流分辨率、编码、帧率与码率"},
    {"command": "stream switch <id>", "safety": "write", "summary": "切换预览码流 (101/103/102)"},
    {"command": "stream restart", "safety": "write", "summary": "重启实时视频流拉流进程"},
    {"command": "stream quality get", "safety": "read", "summary": "获取码流当前视频编码参数、硬件上限与 MJPEG 质量"},
    {"command": "stream quality preset <name>", "safety": "write", "summary": "一键切换主码流画质档位 (ultra1080/fine1080_265/hd1080_264/hd960/std720/eco720)"},
    {"command": "stream quality set", "safety": "write", "summary": "自定义设置分辨率、编码、帧率、码率、CBR/VBR 与 MJPEG 质量"},
    {"command": "image get", "safety": "read", "summary": "获取图像与光学参数"},
    {"command": "image set", "safety": "write", "summary": "调整亮度、对比度、饱和度、锐度、降噪、曝光、IR-Cut、白平衡、聚焦、WDR、翻转、HLC"},
    {"command": "overlay get", "safety": "read", "summary": "获取时间/星期/通道名 OSD 与隐私遮蔽状态"},
    {"command": "overlay set", "safety": "write", "summary": "配置 OSD 叠加与隐私遮蔽开关"},
    {"command": "smart get", "safety": "read", "summary": "获取越界/区域入侵智能侦测开关状态"},
    {"command": "smart set", "safety": "write", "summary": "开关越界侦测与区域入侵"},
    {"command": "zones get", "safety": "read", "summary": "获取越界线、入侵框与移动侦测网格配置"},
    {"command": "zones motion set", "safety": "write", "summary": "配置移动侦测开关、灵敏度与 18x22 网格"},
    {"command": "zones line set", "safety": "write", "summary": "配置越界线规则（端点坐标 0-1000、方向、灵敏度）"},
    {"command": "zones field set", "safety": "write", "summary": "配置区域入侵规则（4 顶点坐标 0-1000、滞留阈值、灵敏度）"},
    {"command": "alerts status", "safety": "read", "summary": "查看实时告警监听状态与最近告警事件"},
    {"command": "alerts start", "safety": "write", "summary": "开启实时告警监听（支持自动抓拍与冷却时间）"},
    {"command": "alerts stop", "safety": "write", "summary": "停止实时告警监听"},
    {"command": "alerts config", "safety": "write", "summary": "更新告警自动抓拍与冷却时间配置"},
    {"command": "alerts clear", "safety": "write", "summary": "清空内存中的告警事件列表"},
    {"command": "audio get", "safety": "read", "summary": "获取音频采集、双向对讲与主码流音频封装配置"},
    {"command": "audio set", "safety": "write", "summary": "配置音频采集、双向对讲、主码流封装音频与扬声器音量"},
    {"command": "audio status", "safety": "read", "summary": "查看实时监听与双向对讲通道运行状态"},
    {"command": "talk start", "safety": "write", "summary": "打开双向语音对讲通道"},
    {"command": "talk stop", "safety": "write", "summary": "关闭双向语音对讲通道"},
    {"command": "talk play <file>", "safety": "write", "summary": "通过 ffmpeg 将本地音频文件转码为 G.711 A-law 并向摄像头扬声器播放"},
    {"command": "snapshot save", "safety": "write", "summary": "高清抓拍并保存到 captures/ 或指定 --out 路径"},
    {"command": "record status", "safety": "read", "summary": "查看本地无损 MP4 录像状态"},
    {"command": "record start", "safety": "write", "summary": "启动本地无损 MP4 录像（支持按秒分段）"},
    {"command": "record stop", "safety": "write", "summary": "停止本地录像"},
    {"command": "timelapse status", "safety": "read", "summary": "查看定时抓拍运行状态"},
    {"command": "timelapse start", "safety": "write", "summary": "启动定时抓拍"},
    {"command": "timelapse stop", "safety": "write", "summary": "停止定时抓拍"},
    {"command": "media list", "safety": "read", "summary": "列出本地抓拍与录像文件及磁盘剩余空间"},
    {"command": "media delete <kind> <name>", "safety": "destructive", "summary": "删除指定抓拍图片或录像文件"},
    {"command": "media clear <kind> --yes", "safety": "destructive", "summary": "清空全部抓拍图片或已停止的录像文件"},
]


def parse_bool(raw: str) -> bool:
    val = str(raw).strip().lower()
    if val in ("1", "true", "yes", "on", "y"):
        return True
    if val in ("0", "false", "no", "off", "n"):
        return False
    raise argparse.ArgumentTypeError(f"无效布尔值: {raw}（请使用 true/false）")


def parse_points(raw: str) -> List[Dict[str, int]]:
    pts: List[Dict[str, int]] = []
    for token in raw.replace(" ", "").split(";"):
        if not token:
            continue
        parts = token.split(",")
        if len(parts) != 2:
            raise ValueError(f"无效坐标点: {token}，格式应为 x,y")
        pts.append({"x": int(parts[0]), "y": int(parts[1])})
    if not pts:
        raise ValueError("坐标点不能为空")
    return pts


def parse_patrol_sequences(
    raw: str, default_speed: int, default_delay: int
) -> List[Dict[str, int]]:
    import re

    seqs: List[Dict[str, int]] = []
    for token in re.split(r"[,，\s]+", raw.strip()):
        if not token:
            continue
        m = re.match(r"^(\d+)(?:@(\d+)/(\d+))?$", token)
        if not m:
            raise ValueError(f"无效巡航节点: {token}，格式应为 1,2,3 或 1@15/20")
        seqs.append(
            {
                "preset_id": int(m.group(1)),
                "speed": int(m.group(2)) if m.group(2) else default_speed,
                "delay": int(m.group(3)) if m.group(3) else default_delay,
            }
        )
    if not seqs:
        raise ValueError("至少需要 1 个预置位节点")
    return seqs


class ConsoleClient:
    """Thin zero-dependency HTTP client for the local console API."""

    def __init__(self, base_url: str, timeout: float = 12.0, secret: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.secret = secret
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request_json(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        body = None
        headers: Dict[str, str] = {}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        elif method == "POST":
            body = b"{}"
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw else {"ok": True}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err_obj = json.loads(raw)
                msg = err_obj.get("error") or raw
            except Exception:
                msg = raw or str(exc.reason)
            raise RuntimeError(redact(f"HTTP {exc.code}: {msg}", self.secret)) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"无法连接本地控制台 {self.base_url}（请先运行 ./start.sh start --daemon --no-open 或使用 --direct 模式）: {exc.reason}"
            ) from exc

    def request_bytes(
        self,
        method: str,
        path: str,
        body: Optional[bytes] = None,
        content_type: str = "application/octet-stream",
        timeout: Optional[float] = None,
    ) -> bytes:
        url = f"{self.base_url}{path}"
        headers: Dict[str, str] = {}
        if body is not None:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(redact(f"HTTP {exc.code}: {raw}", self.secret)) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"无法连接本地控制台 {self.base_url}: {exc.reason}"
            ) from exc


def resolve_default_base_url(cfg_path: Path = CONFIG_PATH) -> Tuple[str, str]:
    cfg = load_config(cfg_path, allow_incomplete=True)
    host = cfg.listen_host
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{cfg.listen_port}", cfg.password


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hikctl",
        description="海康球机控制台全功能 Agent CLI（默认输出结构化 JSON）",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--base-url",
        default="",
        help="本地控制台 HTTP 地址（默认从 config.local.json 读取，如 http://127.0.0.1:8765）",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="直接通过 ISAPI/SADP 访问摄像头（不依赖本地 Web 进程，仅支持无状态命令）",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="美化缩进输出 JSON",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=12.0,
        help="HTTP 请求超时秒数（默认 12）",
    )

    sub = parser.add_subparsers(dest="group", required=True)

    # commands / schema
    sub.add_parser("commands", help="输出所有可用 CLI 命令清单与安全级别（供 Agent 自发现）")

    # System / Status
    sub.add_parser("health", help="本地控制台健康检查")
    sub.add_parser("status", help="获取实时姿态、视频流、音频、录像与定时抓拍状态")
    sub.add_parser("info", help="获取设备型号、固件、能力、姿态与码流")
    sub.add_parser("overview", help="获取完整设备与能力总览")

    p_disc = sub.add_parser("discover", help="扫描局域网海康设备 (SADP + ARP)")
    p_disc.add_argument("--scan-timeout", type=float, default=2.2, help="扫描超时秒数 (0.5-5.0)")

    # Config
    p_cfg = sub.add_parser("config", help="连接配置管理")
    cfg_sub = p_cfg.add_subparsers(dest="action", required=True)
    cfg_sub.add_parser("get", help="查看非敏感连接配置")
    p_cfg_set = cfg_sub.add_parser("set", help="更新连接配置并重连")
    p_cfg_set.add_argument("--host")
    p_cfg_set.add_argument("--http-port", type=int)
    p_cfg_set.add_argument("--rtsp-port", type=int)
    p_cfg_set.add_argument("--username")
    p_cfg_set.add_argument("--password", help="摄像头密码（建议优先使用 --password-stdin 避免进入命令历史）")
    p_cfg_set.add_argument(
        "--password-stdin",
        action="store_true",
        help="从标准输入读取摄像头密码（推荐，避免密码留在 shell 历史或进程列表中）",
    )
    p_cfg_set.add_argument("--channel", type=int)
    p_cfg_set.add_argument("--default-stream")
    p_cfg_set.add_argument("--mjpeg-quality", type=int)
    p_cfg_set.add_argument("--mac")

    # Time
    p_time = sub.add_parser("time", help="设备时间管理")
    time_sub = p_time.add_subparsers(dest="action", required=True)
    time_sub.add_parser("sync", help="将本机时间同步到摄像头")

    # PTZ
    p_ptz = sub.add_parser("ptz", help="云台控制")
    ptz_sub = p_ptz.add_subparsers(dest="action", required=True)
    ptz_sub.add_parser("status", help="获取当前云台姿态")
    p_move = ptz_sub.add_parser("move", help="方向转动或变焦（默认安全点动 400ms）")
    p_move.add_argument("--pan", type=int, default=0, help="水平速度 (-100..100)")
    p_move.add_argument("--tilt", type=int, default=0, help="俯仰速度 (-100..100)")
    p_move.add_argument("--zoom", type=int, default=0, help="变焦速度 (-100..100)")
    p_move.add_argument("--duration-ms", type=int, default=400, help="点动时长毫秒（默认 400）")
    p_move.add_argument("--continuous", action="store_true", help="持续转动（受服务端安全急停超时保护）")
    ptz_sub.add_parser("stop", help="立即停止云台运动")
    p_goto = ptz_sub.add_parser("goto", help="绝对定位跳转")
    p_goto.add_argument("--az", "--azimuth", dest="azimuth_deg", type=float, required=True, help="水平角度 0-360")
    p_goto.add_argument("--el", "--elevation", dest="elevation_deg", type=float, required=True, help="俯仰角度 0-90")
    p_goto.add_argument("--zoom", dest="zoom_x", type=float, required=True, help="变焦倍数 1-4")
    p_3d = ptz_sub.add_parser("box3d", help="3D 框选定位放大 (0-255)")
    p_3d.add_argument("--start-x", type=int, required=True)
    p_3d.add_argument("--start-y", type=int, required=True)
    p_3d.add_argument("--end-x", type=int, required=True)
    p_3d.add_argument("--end-y", type=int, required=True)

    # Presets
    p_pre = sub.add_parser("preset", help="预置位管理")
    pre_sub = p_pre.add_subparsers(dest="action", required=True)
    pre_sub.add_parser("list", help="列出预置位")
    p_pre_go = pre_sub.add_parser("goto", help="调用预置位")
    p_pre_go.add_argument("id", type=int)
    p_pre_go.add_argument("--confirm-reboot", action="store_true", help="调用 94 远程重启时必须显式确认")
    p_pre_set = pre_sub.add_parser("set", help="保存自定义预置位")
    p_pre_set.add_argument("id", type=int)
    p_pre_set.add_argument("--name", default="")
    p_pre_del = pre_sub.add_parser("delete", help="删除自定义预置位")
    p_pre_del.add_argument("id", type=int)

    # Patrols
    p_pat = sub.add_parser("patrol", help="巡航路径管理")
    pat_sub = p_pat.add_subparsers(dest="action", required=True)
    pat_sub.add_parser("list", help="列出巡航路径")
    p_pat_save = pat_sub.add_parser("save", help="保存巡航路径")
    p_pat_save.add_argument("id", type=int)
    p_pat_save.add_argument("--presets", required=True, help="预置位序列，如 1,2,3 或 1@15/20,2@30/15")
    p_pat_save.add_argument("--name", default="")
    p_pat_save.add_argument("--speed", type=int, default=15)
    p_pat_save.add_argument("--delay", type=int, default=15)
    p_pat_save.add_argument("--disabled", action="store_true")
    p_pat_start = pat_sub.add_parser("start", help="启动巡航")
    p_pat_start.add_argument("id", type=int)
    p_pat_stop = pat_sub.add_parser("stop", help="停止巡航")
    p_pat_stop.add_argument("id", type=int)
    p_pat_del = pat_sub.add_parser("delete", help="删除巡航")
    p_pat_del.add_argument("id", type=int)

    # ParkAction
    p_park = sub.add_parser("park", help="空闲守望动作")
    park_sub = p_park.add_subparsers(dest="action", required=True)
    park_sub.add_parser("get", help="获取守望配置")
    p_park_set = park_sub.add_parser("set", help="更新守望配置")
    p_park_set.add_argument("--enabled", type=parse_bool)
    p_park_set.add_argument("--parktime", type=int)
    p_park_set.add_argument("--preset", dest="action_num", type=int)

    # Stream & Quality
    p_st = sub.add_parser("stream", help="码流与画质档位控制")
    st_sub = p_st.add_subparsers(dest="action", required=True)
    st_sub.add_parser("list", help="列出各码流配置")
    p_st_sw = st_sub.add_parser("switch", help="切换预览码流")
    p_st_sw.add_argument("stream_id", help="码流 ID，如 101/103/102")
    st_sub.add_parser("restart", help="重启视频流拉流进程")
    p_st_q = st_sub.add_parser("quality", help="视频编码与画质档位")
    q_sub = p_st_q.add_subparsers(dest="q_action", required=True)
    p_q_get = q_sub.add_parser("get", help="获取码流编码参数与硬件上限")
    p_q_get.add_argument("--stream", default="101")
    p_q_pre = q_sub.add_parser("preset", help="一键应用画质档位")
    p_q_pre.add_argument("preset", choices=sorted(QUALITY_PRESETS.keys()))
    p_q_pre.add_argument("--stream", default="101")
    p_q_set = q_sub.add_parser("set", help="自定义设置码流编码参数")
    p_q_set.add_argument("--stream", default="101")
    p_q_set.add_argument("--width", type=int)
    p_q_set.add_argument("--height", type=int)
    p_q_set.add_argument("--codec", choices=["H.264", "H.265", "MJPEG"])
    p_q_set.add_argument("--fps", dest="max_fps", type=float)
    p_q_set.add_argument("--bitrate", dest="bitrate_kbps", type=int)
    p_q_set.add_argument("--qct", dest="quality_control", choices=["CBR", "VBR"])
    p_q_set.add_argument("--profile", dest="h264_profile", choices=["Baseline", "Main", "High"])
    p_q_set.add_argument("--mjpeg-quality", type=int)

    # Image
    p_img = sub.add_parser("image", help="图像与光学参数")
    img_sub = p_img.add_subparsers(dest="action", required=True)
    img_sub.add_parser("get", help="获取图像参数")
    p_img_set = img_sub.add_parser("set", help="设置图像与光学参数")
    p_img_set.add_argument("--brightness", type=int)
    p_img_set.add_argument("--contrast", type=int)
    p_img_set.add_argument("--saturation", type=int)
    p_img_set.add_argument("--sharpness", type=int)
    p_img_set.add_argument("--noise", dest="noise_level", type=int)
    p_img_set.add_argument("--exposure", dest="exposure_level", type=int)
    p_img_set.add_argument("--ircut", dest="ircut_type", choices=["day", "night", "auto"])
    p_img_set.add_argument("--wb", dest="white_balance", choices=["auto", "manual"])
    p_img_set.add_argument("--focus", dest="focus_style", choices=["AUTO", "SEMIAUTOMATIC", "MANUAL"])
    p_img_set.add_argument("--wdr", dest="wdr_mode", choices=["open", "close"])
    p_img_set.add_argument("--wdr-level", type=int)
    p_img_set.add_argument("--flip", dest="flip_enabled", type=parse_bool)
    p_img_set.add_argument("--hlc", dest="hlc_enabled", type=parse_bool)
    p_img_set.add_argument("--hlc-level", type=int)

    # Overlays
    p_ov = sub.add_parser("overlay", help="画面 OSD 叠加与隐私遮蔽")
    ov_sub = p_ov.add_subparsers(dest="action", required=True)
    ov_sub.add_parser("get", help="获取叠加状态")
    p_ov_set = ov_sub.add_parser("set", help="更新叠加状态")
    p_ov_set.add_argument("--datetime", dest="date_time_enabled", type=parse_bool)
    p_ov_set.add_argument("--week", dest="display_week", type=parse_bool)
    p_ov_set.add_argument("--channel-name", dest="channel_name_enabled", type=parse_bool)
    p_ov_set.add_argument("--privacy", dest="privacy_mask_enabled", type=parse_bool)

    # Smart Detection
    p_sm = sub.add_parser("smart", help="智能分析总开关")
    sm_sub = p_sm.add_subparsers(dest="action", required=True)
    sm_sub.add_parser("get", help="获取智能侦测开关")
    p_sm_set = sm_sub.add_parser("set", help="更新智能侦测开关")
    p_sm_set.add_argument("--line", dest="line_enabled", type=parse_bool)
    p_sm_set.add_argument("--field", dest="field_enabled", type=parse_bool)

    # Zones
    p_zn = sub.add_parser("zones", help="侦测区域（越界线/入侵框/移动网格）")
    zn_sub = p_zn.add_subparsers(dest="action", required=True)
    zn_sub.add_parser("get", help="获取全部侦测区域配置")

    p_zn_m = zn_sub.add_parser("motion", help="配置移动侦测")
    zm_sub = p_zn_m.add_subparsers(dest="sub_action", required=True)
    p_zm_set = zm_sub.add_parser("set", help="更新移动侦测开关/灵敏度/网格")
    p_zm_set.add_argument("--enabled", type=parse_bool)
    p_zm_set.add_argument("--sensitivity", type=int)
    p_zm_set.add_argument("--grid-all", action="store_true", help="全选 18x22 网格")
    p_zm_set.add_argument("--grid-clear", action="store_true", help="清空 18x22 网格")
    p_zm_set.add_argument("--grid-map", help="自定义十六进制 gridMap")

    p_zn_l = zn_sub.add_parser("line", help="配置越界线")
    zl_sub = p_zn_l.add_subparsers(dest="sub_action", required=True)
    p_zl_set = zl_sub.add_parser("set", help="更新越界线规则")
    p_zl_set.add_argument("--id", dest="item_id", type=int, default=1)
    p_zl_set.add_argument("--enabled", type=parse_bool)
    p_zl_set.add_argument("--item-enabled", type=parse_bool)
    p_zl_set.add_argument("--sensitivity", type=int)
    p_zl_set.add_argument("--direction", choices=["any", "left-right", "right-left"])
    p_zl_set.add_argument("--points", help="2 个归一化端点 (0-1000)，格式: x1,y1;x2,y2")

    p_zn_f = zn_sub.add_parser("field", help="配置区域入侵")
    zf_sub = p_zn_f.add_subparsers(dest="sub_action", required=True)
    p_zf_set = zf_sub.add_parser("set", help="更新入侵框规则")
    p_zf_set.add_argument("--id", dest="region_id", type=int, default=1)
    p_zf_set.add_argument("--enabled", type=parse_bool)
    p_zf_set.add_argument("--region-enabled", type=parse_bool)
    p_zf_set.add_argument("--sensitivity", type=int)
    p_zf_set.add_argument("--time-threshold", type=int)
    p_zf_set.add_argument("--points", help="4 个归一化顶点 (0-1000)，格式: x1,y1;x2,y2;x3,y3;x4,y4")

    # Alerts
    p_al = sub.add_parser("alerts", help="实时告警监听")
    al_sub = p_al.add_subparsers(dest="action", required=True)
    al_sub.add_parser("status", help="查看告警监听状态与事件")
    p_al_start = al_sub.add_parser("start", help="开启告警监听")
    p_al_start.add_argument("--auto-snapshot", type=parse_bool)
    p_al_start.add_argument("--cooldown", dest="cooldown_sec", type=int)
    al_sub.add_parser("stop", help="停止告警监听")
    al_sub.add_parser("clear", help="清空告警事件")
    p_al_cfg = al_sub.add_parser("config", help="更新告警配置")
    p_al_cfg.add_argument("--auto-snapshot", type=parse_bool)
    p_al_cfg.add_argument("--cooldown", dest="cooldown_sec", type=int)

    # Audio & Talk
    p_aud = sub.add_parser("audio", help="音频参数与实时状态")
    aud_sub = p_aud.add_subparsers(dest="action", required=True)
    aud_sub.add_parser("get", help="获取音频采集/对讲/封装配置")
    aud_sub.add_parser("status", help="获取实时监听与对讲运行状态")
    p_aud_set = aud_sub.add_parser("set", help="更新音频设置")
    p_aud_set.add_argument("--enabled", dest="audio_enabled", type=parse_bool)
    p_aud_set.add_argument("--two-way", dest="two_way_enabled", type=parse_bool)
    p_aud_set.add_argument("--stream-audio", dest="stream_audio_enabled", type=parse_bool)
    p_aud_set.add_argument("--volume", dest="speaker_volume", type=int)

    p_talk = sub.add_parser("talk", help="双向语音对讲与音频播报")
    talk_sub = p_talk.add_subparsers(dest="action", required=True)
    talk_sub.add_parser("start", help="开启对讲通道")
    talk_sub.add_parser("stop", help="关闭对讲通道")
    p_talk_play = talk_sub.add_parser("play", help="将本地音频文件转码并发送到摄像头扬声器播报")
    p_talk_play.add_argument("file", help="本地音频文件路径（WAV/MP3/M4A/AIFF 等 ffmpeg 支持的格式）")

    # Snapshot
    p_snap = sub.add_parser("snapshot", help="高清抓拍")
    snap_sub = p_snap.add_subparsers(dest="action", required=True)
    p_snap_save = snap_sub.add_parser("save", help="保存高清抓拍到 captures/ 或指定路径")
    p_snap_save.add_argument("--out", default="", help="可选：另存到指定本地文件路径")

    # Recorder
    p_rec = sub.add_parser("record", help="本地无损 MP4 录像")
    rec_sub = p_rec.add_subparsers(dest="action", required=True)
    rec_sub.add_parser("status", help="查看录像状态")
    p_rec_start = rec_sub.add_parser("start", help="开始录像")
    p_rec_start.add_argument("--stream", dest="stream_id", default="")
    p_rec_start.add_argument("--segment-sec", type=int, default=0)
    rec_sub.add_parser("stop", help="停止录像")

    # Timelapse
    p_tl = sub.add_parser("timelapse", help="定时抓拍")
    tl_sub = p_tl.add_subparsers(dest="action", required=True)
    tl_sub.add_parser("status", help="查看定时抓拍状态")
    p_tl_start = tl_sub.add_parser("start", help="启动定时抓拍")
    p_tl_start.add_argument("--interval", dest="interval_sec", type=int, default=30)
    tl_sub.add_parser("stop", help="停止定时抓拍")

    # Media
    p_med = sub.add_parser("media", help="本地抓拍与录像文件管理")
    med_sub = p_med.add_subparsers(dest="action", required=True)
    med_sub.add_parser("list", help="列出本地抓拍与录像文件")
    p_med_del = med_sub.add_parser("delete", help="删除单个媒体文件")
    p_med_del.add_argument("kind", choices=["captures", "recordings"])
    p_med_del.add_argument("filename")
    p_med_clr = med_sub.add_parser("clear", help="清空媒体目录")
    p_med_clr.add_argument("kind", choices=["captures", "recordings"])
    p_med_clr.add_argument("--yes", action="store_true", help="确认不可撤销的清空操作")

    return parser


def _drop_none(d: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in d.items() if v is not None}


def _talk_play_file(client: ConsoleClient, audio_path: str) -> Dict[str, Any]:
    target = Path(audio_path).expanduser()
    if not target.is_file():
        raise ValueError(f"音频文件不存在: {target}")
    ffmpeg_bin = find_ffmpeg()
    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(target),
        "-ar",
        "8000",
        "-ac",
        "1",
        "-f",
        "alaw",
        "-",
    ]
    alaw_bytes = subprocess.check_output(cmd, timeout=60.0)
    if not alaw_bytes:
        raise RuntimeError("音频转码结果为空")

    client.request_json("POST", "/api/talk/start")
    sent = 0
    chunks = 0
    chunk_size = 1600  # 200ms @ 8kHz G.711 A-law
    try:
        for offset in range(0, len(alaw_bytes), chunk_size):
            chunk = alaw_bytes[offset : offset + chunk_size]
            client.request_bytes(
                "POST",
                "/api/talk/chunk?format=alaw",
                body=chunk,
                content_type="application/octet-stream",
            )
            sent += len(chunk)
            chunks += 1
            time.sleep(0.18)
    finally:
        try:
            client.request_json("POST", "/api/talk/stop")
        except Exception:
            pass

    return {
        "ok": True,
        "file": str(target),
        "bytes_sent": sent,
        "chunks_sent": chunks,
        "duration_sec": round(sent / 8000.0, 2),
    }


def dispatch_direct(args: argparse.Namespace) -> Dict[str, Any]:
    """Direct ISAPI/SADP execution without requiring the web daemon."""
    cfg = load_config(allow_incomplete=True)
    if args.group == "discover":
        timeout = max(0.5, min(5.0, float(args.scan_timeout)))
        return {"ok": True, "devices": discover_cameras(timeout=timeout, target_mac=cfg.mac)}
    if args.group == "config" and args.action == "get":
        return {"ok": True, "config": cfg.public_dict()}

    api = HikISAPI(cfg)
    g = args.group
    a = getattr(args, "action", "")

    if g == "info":
        return {
            "ok": True,
            "host": cfg.host,
            "http_port": cfg.http_port,
            "rtsp_port": cfg.rtsp_port,
            "device": api.get_device_info(),
            "capabilities": api.get_capabilities(),
            "ptz": api.get_ptz_status(),
            "streams": api.get_streams(),
        }
    if g == "overview":
        return {"ok": True, **api.get_capabilities_overview()}
    if g == "time" and a == "sync":
        return {"ok": True, "time": api.sync_system_time()}
    if g == "ptz":
        if a == "status":
            return {"ok": True, "ptz": api.get_ptz_status()}
        if a == "stop":
            api.stop_move()
            return {"ok": True}
        if a == "move":
            if args.continuous:
                raise ValueError(
                    "--direct 模式不支持持续转动（进程退出后无法触发服务端急停保护），"
                    "请移除 --continuous 使用点动，或先启动本地控制台服务"
                )
            max_ms = int(CONTINUOUS_SAFETY_TIMEOUT_SEC * 1000)
            dur = max(50, min(max_ms, int(args.duration_ms)))
            try:
                api.continuous_move(args.pan, args.tilt, args.zoom, duration_ms=dur)
                if args.pan != 0 or args.tilt != 0 or args.zoom != 0:
                    time.sleep(dur / 1000.0)
            finally:
                if args.pan != 0 or args.tilt != 0 or args.zoom != 0:
                    api.stop_move()
            return {"ok": True, "pan": args.pan, "tilt": args.tilt, "zoom": args.zoom, "duration_ms": dur}
        if a == "goto":
            return {"ok": True, "target": api.absolute_move(args.azimuth_deg, args.elevation_deg, args.zoom_x)}
        if a == "box3d":
            return {"ok": True, "box": api.position_3d(args.start_x, args.start_y, args.end_x, args.end_y)}
    if g == "preset":
        if a == "list":
            return {"ok": True, **api.get_presets()}
        if a == "goto":
            if args.id == DANGEROUS_PRESET_ID and not args.confirm_reboot:
                raise ValueError("预置位 94 会导致摄像头远程重启，请显式传入 --confirm-reboot 确认")
            api.goto_preset(args.id)
            return {"ok": True, "id": args.id}
        if a == "set":
            return {"ok": True, "preset": api.set_preset(args.id, args.name)}
        if a == "delete":
            api.delete_preset(args.id)
            return {"ok": True, "id": args.id}
    if g == "patrol":
        if a == "list":
            return {"ok": True, "patrols": api.get_patrols()}
        if a == "save":
            seqs = parse_patrol_sequences(args.presets, args.speed, args.delay)
            return {"ok": True, "patrol": api.save_patrol(args.id, args.name, seqs, enabled=not args.disabled)}
        if a == "start":
            api.start_patrol(args.id)
            return {"ok": True, "id": args.id}
        if a == "stop":
            api.stop_patrol(args.id)
            return {"ok": True, "id": args.id}
        if a == "delete":
            api.delete_patrol(args.id)
            return {"ok": True, "id": args.id}
    if g == "park":
        if a == "get":
            return {"ok": True, "parkaction": api.get_parkaction()}
        if a == "set":
            payload = _drop_none({"enabled": args.enabled, "parktime": args.parktime, "action_num": args.action_num})
            return {"ok": True, "parkaction": api.update_parkaction(payload)}
    if g == "stream":
        if a == "list":
            return {"ok": True, "streams": api.get_streams()}
        if a == "quality":
            qa = args.q_action
            if qa == "get":
                streams = api.get_streams()
                return {
                    "ok": True,
                    "stream_id": args.stream,
                    "stream": next((s for s in streams if s["id"] == args.stream), None),
                    "capabilities": api.get_stream_capabilities(args.stream),
                }
            if qa == "preset":
                return {"ok": True, **api.update_stream_video(args.stream, QUALITY_PRESETS[args.preset])}
            if qa == "set":
                payload = _drop_none(
                    {
                        "width": args.width,
                        "height": args.height,
                        "codec": args.codec,
                        "max_fps": args.max_fps,
                        "bitrate_kbps": args.bitrate_kbps,
                        "quality_control": args.quality_control,
                        "h264_profile": args.h264_profile,
                    }
                )
                return {"ok": True, **api.update_stream_video(args.stream, payload)}
    if g == "image":
        if a == "get":
            return {"ok": True, "image": api.get_image_settings()}
        if a == "set":
            payload = _drop_none(
                {
                    "brightness": args.brightness,
                    "contrast": args.contrast,
                    "saturation": args.saturation,
                    "sharpness": args.sharpness,
                    "noise_level": args.noise_level,
                    "exposure_level": args.exposure_level,
                    "ircut_type": args.ircut_type,
                    "white_balance": args.white_balance,
                    "focus_style": args.focus_style,
                    "wdr_mode": args.wdr_mode,
                    "wdr_level": args.wdr_level,
                    "flip_enabled": args.flip_enabled,
                    "hlc_enabled": args.hlc_enabled,
                    "hlc_level": args.hlc_level,
                }
            )
            return {"ok": True, "image": api.update_image_settings(payload)}
    if g == "overlay":
        if a == "get":
            return {"ok": True, "overlays": api.get_overlays()}
        if a == "set":
            payload = _drop_none(
                {
                    "date_time_enabled": args.date_time_enabled,
                    "display_week": args.display_week,
                    "channel_name_enabled": args.channel_name_enabled,
                    "privacy_mask_enabled": args.privacy_mask_enabled,
                }
            )
            return {"ok": True, "overlays": api.update_overlays(payload)}
    if g == "smart":
        if a == "get":
            return {"ok": True, "smart": api.get_smart_detection()}
        if a == "set":
            payload = _drop_none({"line_enabled": args.line_enabled, "field_enabled": args.field_enabled})
            return {"ok": True, "smart": api.update_smart_detection(payload)}
    if g == "zones":
        if a == "get":
            return {"ok": True, **api.get_smart_zones()}
        if a == "motion":
            payload = _drop_none({"enabled": args.enabled, "sensitivity": args.sensitivity, "grid_map": args.grid_map})
            if args.grid_all:
                payload["cells"] = [[1] * 22 for _ in range(18)]
            elif args.grid_clear:
                payload["cells"] = [[0] * 22 for _ in range(18)]
            return {"ok": True, **api.update_motion_detection(payload=payload)}
        if a == "line":
            payload = _drop_none(
                {
                    "item_id": args.item_id,
                    "enabled": args.enabled,
                    "item_enabled": args.item_enabled,
                    "sensitivity": args.sensitivity,
                    "direction": args.direction,
                }
            )
            if args.points:
                payload["points"] = parse_points(args.points)
            return {"ok": True, "line": api.update_line_detection(payload)}
        if a == "field":
            payload = _drop_none(
                {
                    "region_id": args.region_id,
                    "enabled": args.enabled,
                    "region_enabled": args.region_enabled,
                    "sensitivity": args.sensitivity,
                    "time_threshold": args.time_threshold,
                }
            )
            if args.points:
                payload["points"] = parse_points(args.points)
            return {"ok": True, "field": api.update_field_detection(payload)}
    if g == "audio":
        if a == "get":
            return {"ok": True, "audio": api.get_audio_info()}
        if a == "set":
            payload = _drop_none(
                {
                    "audio_enabled": args.audio_enabled,
                    "two_way_enabled": args.two_way_enabled,
                    "stream_audio_enabled": args.stream_audio_enabled,
                    "speaker_volume": args.speaker_volume,
                }
            )
            return {"ok": True, "audio": api.update_audio_settings(payload)}
    if g == "snapshot" and a == "save":
        jpg = api.get_snapshot()
        out = (
            Path(args.out).expanduser()
            if args.out
            else CAPTURES_DIR / f"hik_{time.strftime('%Y%m%d_%H%M%S')}.jpg"
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(jpg)
        return {"ok": True, "path": str(out), "bytes": len(jpg), "source": "direct_isapi"}

    raise ValueError(f"命令 `{g} {a}` 需要运行本地控制台服务，请移除 --direct 参数后执行")


def dispatch_http(args: argparse.Namespace, client: ConsoleClient) -> Dict[str, Any]:
    g = args.group
    a = getattr(args, "action", "")

    if g == "health":
        return client.request_json("GET", "/api/health")
    if g == "status":
        return client.request_json("GET", "/api/status")
    if g == "info":
        return client.request_json("GET", "/api/info")
    if g == "overview":
        return client.request_json("GET", "/api/capabilities/overview")
    if g == "discover":
        return client.request_json("GET", f"/api/discover?timeout={args.scan_timeout}")
    if g == "config":
        if a == "get":
            return client.request_json("GET", "/api/config")
        password_val = args.password
        if args.password_stdin:
            password_val = sys.stdin.readline().rstrip("\r\n")
        payload = _drop_none(
            {
                "host": args.host,
                "http_port": args.http_port,
                "rtsp_port": args.rtsp_port,
                "username": args.username,
                "password": password_val,
                "channel": args.channel,
                "default_stream": args.default_stream,
                "mjpeg_quality": args.mjpeg_quality,
                "mac": args.mac,
            }
        )
        return client.request_json("POST", "/api/config", payload)
    if g == "time" and a == "sync":
        return client.request_json("POST", "/api/system/time/sync")
    if g == "ptz":
        if a == "status":
            st = client.request_json("GET", "/api/status")
            return {"ok": True, "ptz": st.get("ptz"), "ptz_error": st.get("ptz_error", "")}
        if a == "stop":
            return client.request_json("POST", "/api/ptz/stop")
        if a == "move":
            payload: Dict[str, Any] = {"pan": args.pan, "tilt": args.tilt, "zoom": args.zoom}
            if not args.continuous:
                payload["duration_ms"] = args.duration_ms
            return client.request_json("POST", "/api/ptz/continuous", payload)
        if a == "goto":
            return client.request_json(
                "POST",
                "/api/ptz/absolute",
                {
                    "azimuth_deg": args.azimuth_deg,
                    "elevation_deg": args.elevation_deg,
                    "zoom_x": args.zoom_x,
                },
            )
        if a == "box3d":
            return client.request_json(
                "POST",
                "/api/ptz/3d",
                {
                    "start_x": args.start_x,
                    "start_y": args.start_y,
                    "end_x": args.end_x,
                    "end_y": args.end_y,
                },
            )
    if g == "preset":
        if a == "list":
            return client.request_json("GET", "/api/presets")
        if a == "goto":
            if args.id == DANGEROUS_PRESET_ID and not args.confirm_reboot:
                raise ValueError("预置位 94 会导致摄像头远程重启，请显式传入 --confirm-reboot 确认")
            return client.request_json("POST", "/api/ptz/preset/goto", {"id": args.id})
        if a == "set":
            return client.request_json("POST", "/api/ptz/preset/set", {"id": args.id, "name": args.name})
        if a == "delete":
            return client.request_json("DELETE", f"/api/ptz/preset/{args.id}")
    if g == "patrol":
        if a == "list":
            return client.request_json("GET", "/api/patrols")
        if a == "save":
            seqs = parse_patrol_sequences(args.presets, args.speed, args.delay)
            return client.request_json(
                "POST",
                "/api/ptz/patrol/save",
                {"id": args.id, "name": args.name, "enabled": not args.disabled, "sequences": seqs},
            )
        if a == "start":
            return client.request_json("POST", "/api/ptz/patrol/start", {"id": args.id})
        if a == "stop":
            return client.request_json("POST", "/api/ptz/patrol/stop", {"id": args.id})
        if a == "delete":
            return client.request_json("DELETE", f"/api/ptz/patrol/{args.id}")
    if g == "park":
        if a == "get":
            ov = client.request_json("GET", "/api/capabilities/overview")
            return {"ok": True, "parkaction": (ov.get("ptz_advanced") or {}).get("parkaction", {})}
        payload = _drop_none({"enabled": args.enabled, "parktime": args.parktime, "action_num": args.action_num})
        return client.request_json("POST", "/api/ptz/parkaction", payload)
    if g == "stream":
        if a == "list":
            info = client.request_json("GET", "/api/info")
            return {"ok": True, "streams": info.get("streams", []), "stream_worker": info.get("stream_worker")}
        if a == "switch":
            return client.request_json("POST", "/api/stream", {"stream_id": args.stream_id})
        if a == "restart":
            return client.request_json("POST", "/api/stream/restart")
        if a == "quality":
            qa = args.q_action
            if qa == "get":
                return client.request_json(
                    "GET", f"/api/stream/video?stream_id={urllib.parse.quote(args.stream)}"
                )
            if qa == "preset":
                payload = {"stream_id": args.stream, **QUALITY_PRESETS[args.preset]}
                return client.request_json("POST", "/api/stream/video", payload)
            payload = _drop_none(
                {
                    "stream_id": args.stream,
                    "width": args.width,
                    "height": args.height,
                    "codec": args.codec,
                    "max_fps": args.max_fps,
                    "bitrate_kbps": args.bitrate_kbps,
                    "quality_control": args.quality_control,
                    "h264_profile": args.h264_profile,
                    "mjpeg_quality": args.mjpeg_quality,
                }
            )
            return client.request_json("POST", "/api/stream/video", payload)
    if g == "image":
        if a == "get":
            ov = client.request_json("GET", "/api/capabilities/overview")
            return {"ok": True, "image": ov.get("image", {})}
        payload = _drop_none(
            {
                "brightness": args.brightness,
                "contrast": args.contrast,
                "saturation": args.saturation,
                "sharpness": args.sharpness,
                "noise_level": args.noise_level,
                "exposure_level": args.exposure_level,
                "ircut_type": args.ircut_type,
                "white_balance": args.white_balance,
                "focus_style": args.focus_style,
                "wdr_mode": args.wdr_mode,
                "wdr_level": args.wdr_level,
                "flip_enabled": args.flip_enabled,
                "hlc_enabled": args.hlc_enabled,
                "hlc_level": args.hlc_level,
            }
        )
        return client.request_json("POST", "/api/image", payload)
    if g == "overlay":
        if a == "get":
            ov = client.request_json("GET", "/api/capabilities/overview")
            return {"ok": True, "overlays": ov.get("overlays", {})}
        payload = _drop_none(
            {
                "date_time_enabled": args.date_time_enabled,
                "display_week": args.display_week,
                "channel_name_enabled": args.channel_name_enabled,
                "privacy_mask_enabled": args.privacy_mask_enabled,
            }
        )
        return client.request_json("POST", "/api/overlays", payload)
    if g == "smart":
        if a == "get":
            ov = client.request_json("GET", "/api/capabilities/overview")
            ev = ov.get("events") or {}
            return {
                "ok": True,
                "line_enabled": ev.get("line_enabled", False),
                "field_enabled": ev.get("field_enabled", False),
            }
        payload = _drop_none({"line_enabled": args.line_enabled, "field_enabled": args.field_enabled})
        return client.request_json("POST", "/api/events/smart", payload)
    if g == "zones":
        if a == "get":
            return client.request_json("GET", "/api/smart/zones")
        if a == "motion":
            payload = _drop_none({"enabled": args.enabled, "sensitivity": args.sensitivity, "grid_map": args.grid_map})
            if args.grid_all:
                payload["cells"] = [[1] * 22 for _ in range(18)]
            elif args.grid_clear:
                payload["cells"] = [[0] * 22 for _ in range(18)]
            return client.request_json("POST", "/api/events/motion", payload)
        if a == "line":
            payload = _drop_none(
                {
                    "item_id": args.item_id,
                    "enabled": args.enabled,
                    "item_enabled": args.item_enabled,
                    "sensitivity": args.sensitivity,
                    "direction": args.direction,
                }
            )
            if args.points:
                payload["points"] = parse_points(args.points)
            return client.request_json("POST", "/api/smart/line", payload)
        if a == "field":
            payload = _drop_none(
                {
                    "region_id": args.region_id,
                    "enabled": args.enabled,
                    "region_enabled": args.region_enabled,
                    "sensitivity": args.sensitivity,
                    "time_threshold": args.time_threshold,
                }
            )
            if args.points:
                payload["points"] = parse_points(args.points)
            return client.request_json("POST", "/api/smart/field", payload)
    if g == "alerts":
        if a == "status":
            return client.request_json("GET", "/api/alerts")
        if a == "start":
            payload = _drop_none({"auto_snapshot": args.auto_snapshot, "cooldown_sec": args.cooldown_sec})
            return client.request_json("POST", "/api/alerts/start", payload)
        if a == "stop":
            return client.request_json("POST", "/api/alerts/stop")
        if a == "clear":
            return client.request_json("POST", "/api/alerts/clear")
        if a == "config":
            payload = _drop_none({"auto_snapshot": args.auto_snapshot, "cooldown_sec": args.cooldown_sec})
            return client.request_json("POST", "/api/alerts/config", payload)
    if g == "audio":
        if a == "status":
            return client.request_json("GET", "/api/audio/status")
        if a == "get":
            ov = client.request_json("GET", "/api/capabilities/overview")
            return {"ok": True, "audio": ov.get("audio", {})}
        payload = _drop_none(
            {
                "audio_enabled": args.audio_enabled,
                "two_way_enabled": args.two_way_enabled,
                "stream_audio_enabled": args.stream_audio_enabled,
                "speaker_volume": args.speaker_volume,
            }
        )
        return client.request_json("POST", "/api/audio", payload)
    if g == "talk":
        if a == "start":
            return client.request_json("POST", "/api/talk/start")
        if a == "stop":
            return client.request_json("POST", "/api/talk/stop")
        if a == "play":
            return _talk_play_file(client, args.file)
    if g == "snapshot" and a == "save":
        if args.out:
            jpg = client.request_bytes("GET", "/api/snapshot")
            out = Path(args.out).expanduser()
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(jpg)
            return {"ok": True, "path": str(out), "bytes": len(jpg)}
        return client.request_json("POST", "/api/snapshot/save")
    if g == "record":
        if a == "status":
            st = client.request_json("GET", "/api/health")
            return {"ok": True, "recorder": st.get("recorder", {})}
        if a == "start":
            payload = _drop_none({"stream_id": args.stream_id or None, "segment_sec": args.segment_sec})
            return client.request_json("POST", "/api/record/start", payload)
        if a == "stop":
            return client.request_json("POST", "/api/record/stop")
    if g == "timelapse":
        if a == "status":
            st = client.request_json("GET", "/api/health")
            return {"ok": True, "timelapse": st.get("timelapse", {})}
        if a == "start":
            return client.request_json("POST", "/api/timelapse/start", {"interval_sec": args.interval_sec})
        if a == "stop":
            return client.request_json("POST", "/api/timelapse/stop")
    if g == "media":
        if a == "list":
            return client.request_json("GET", "/api/media")
        if a == "delete":
            return client.request_json(
                "DELETE", f"/api/media/{args.kind}/{urllib.parse.quote(args.filename)}"
            )
        if a == "clear":
            if not args.yes:
                raise ValueError("清空媒体目录不可撤销，请显式传入 --yes 确认")
            return client.request_json("POST", "/api/media/clear", {"kind": args.kind})

    raise ValueError(f"未支持的命令: {g} {a}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    indent = 2 if args.pretty else None

    if args.group == "commands":
        print(
            json.dumps(
                {
                    "ok": True,
                    "quality_presets": list(QUALITY_PRESETS.keys()),
                    "commands": COMMAND_SCHEMA,
                },
                ensure_ascii=False,
                indent=indent,
            )
        )
        return 0

    default_url, secret = resolve_default_base_url()
    base_url = args.base_url or default_url
    cli_secret = getattr(args, "password", None) or ""

    def scrub(text: str) -> str:
        out = redact(text, secret)
        if cli_secret:
            out = redact(out, cli_secret)
        return out

    try:
        if args.direct:
            result = dispatch_direct(args)
        else:
            client = ConsoleClient(base_url, timeout=args.timeout, secret=secret)
            result = dispatch_http(args, client)
        print(json.dumps(result, ensure_ascii=False, indent=indent))
        return 0
    except ValueError as exc:
        msg = scrub(str(exc))
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=indent), file=sys.stderr)
        return 2
    except Exception as exc:
        msg = scrub(str(exc))
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False, indent=indent), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
