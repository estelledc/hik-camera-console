#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
CONFIG_FILE="$DIR/config.local.json"
PID_FILE="$DIR/.server.pid"
LOG_FILE="$DIR/server.log"

resolve_listen() {
  python3 - "$CONFIG_FILE" <<'PY'
import json
import os
import sys

host = "127.0.0.1"
port = 8765
cfg_path = sys.argv[1]
if os.path.isfile(cfg_path):
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            if data.get("listen_host"):
                host = str(data["listen_host"])
            if data.get("listen_port"):
                port = int(data["listen_port"])
    except Exception:
        pass

host = os.environ.get("HIK_LISTEN_HOST") or host
port = int(os.environ.get("HIK_PORT") or port)
print(f"{host}\t{port}")
PY
}

IFS=$'\t' read -r HOST PORT < <(resolve_listen)
CHECK_HOST="$HOST"
if [[ "$CHECK_HOST" == "0.0.0.0" || "$CHECK_HOST" == "::" ]]; then
  CHECK_HOST="127.0.0.1"
fi
URL="http://${CHECK_HOST}:${PORT}"

open_browser_url() {
  local target="$1"
  if command -v open >/dev/null 2>&1; then
    open "$target"
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$target" >/dev/null 2>&1 &
  else
    echo "请在浏览器打开: ${target}"
  fi
}

is_console_pid() {
  local pid="$1"
  local cmd
  cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
  [[ "$cmd" == *"server.py"* ]]
}

get_listen_pids() {
  local raw_pids=""
  if command -v lsof >/dev/null 2>&1; then
    raw_pids="$(lsof -t -iTCP:"$PORT" -sTCP:LISTEN -n -P 2>/dev/null || true)"
  elif command -v ss >/dev/null 2>&1; then
    raw_pids="$(ss -tlnp "sport = :${PORT}" 2>/dev/null | sed -n 's/.*pid=\([0-9]*\).*/\1/p' | sort -u || true)"
  elif command -v fuser >/dev/null 2>&1; then
    raw_pids="$(fuser "${PORT}/tcp" 2>/dev/null | tr ' ' '\n' | awk '/^[0-9]+$/' || true)"
  fi
  if [[ -z "$raw_pids" ]]; then
    return 0
  fi
  for pid in $raw_pids; do
    if is_console_pid "$pid"; then
      echo "$pid"
    fi
  done
}

health_check() {
  curl --noproxy '*' -fsS --max-time 1 "${URL}/api/health" >/dev/null 2>&1
}

cmd_status() {
  local pids
  pids="$(get_listen_pids)"
  if [[ -n "$pids" ]]; then
    echo "控制台运行中: ${URL} (PID: $(echo "$pids" | tr '\n' ' ' | sed 's/ $//'))"
    return 0
  fi
  echo "控制台未运行 (${URL})"
  return 1
}

cmd_stop() {
  local pids=""
  if [[ -f "$PID_FILE" ]]; then
    local saved_pid
    saved_pid="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$saved_pid" ]] && kill -0 "$saved_pid" 2>/dev/null && is_console_pid "$saved_pid"; then
      pids="$saved_pid"
    fi
    rm -f "$PID_FILE"
  fi
  local listen_pids
  listen_pids="$(get_listen_pids)"
  if [[ -n "$listen_pids" ]]; then
    pids="$(printf "%s\n%s\n" "$pids" "$listen_pids" | awk 'NF && !seen[$0]++')"
  fi

  if [[ -z "$pids" ]]; then
    echo "控制台未在运行 (${URL})"
    return 0
  fi

  echo "正在停止控制台 (PID: $(echo "$pids" | tr '\n' ' ' | sed 's/ $//'))..."
  for pid in $pids; do
    kill -TERM "$pid" 2>/dev/null || true
  done

  for _ in $(seq 1 40); do
    if [[ -z "$(get_listen_pids)" ]]; then
      rm -f "$PID_FILE"
      echo "控制台已停止"
      return 0
    fi
    sleep 0.15
  done

  pids="$(get_listen_pids)"
  if [[ -n "$pids" ]]; then
    echo "进程未在预期时间内退出，尝试强制终止 (PID: $(echo "$pids" | tr '\n' ' ' | sed 's/ $//'))..."
    for pid in $pids; do
      kill -KILL "$pid" 2>/dev/null || true
    done
    sleep 0.2
  fi

  rm -f "$PID_FILE"
  if [[ -z "$(get_listen_pids)" ]]; then
    echo "控制台已停止"
    return 0
  fi
  echo "停止失败，请手动检查端口 ${PORT}" >&2
  return 1
}

cmd_doctor() {
  python3 - "$DIR" "$CONFIG_FILE" <<'PY'
import os
import stat
import sys

base_dir, cfg_path = sys.argv[1], sys.argv[2]
sys.path.insert(0, base_dir)

from camera_console.config import (
    detect_ffmpeg_rtsp_timeout_args,
    find_ffmpeg,
    load_config,
)

print(f"Python:  {sys.version.split()[0]} ({sys.executable})")
try:
    ffmpeg_bin = find_ffmpeg()
    rtsp_args = detect_ffmpeg_rtsp_timeout_args(ffmpeg_bin)
    print(f"ffmpeg:  OK ({ffmpeg_bin}) | RTSP timeout: {' '.join(rtsp_args) or 'watchdog-only'}")
except Exception as exc:
    print(f"ffmpeg:  FAIL ({exc})")

if os.path.isfile(cfg_path):
    mode = stat.S_IMODE(os.stat(cfg_path).st_mode)
    perm_note = "OK (0600)" if mode == 0o600 else f"WARN (0{mode:o}, 建议 chmod 600)"
    print(f"Config:  {cfg_path} | 权限 {perm_note}")
else:
    print("Config:  未创建 config.local.json（启动后可在浏览器「设备」面板配置）")

cfg = load_config(allow_incomplete=True)
print(
    f"Target:  {cfg.host}:{cfg.http_port} (RTSP:{cfg.rtsp_port}, ch:{cfg.channel}, "
    f"configured={'yes' if cfg.is_configured else 'no'})"
)
print(f"Listen:  http://{cfg.listen_host}:{cfg.listen_port}")
PY
  cmd_status || true
}

cmd_discover() {
  python3 - "$DIR" <<'PY'
import sys

sys.path.insert(0, sys.argv[1])
from camera_console.config import load_config
from camera_console.discovery import discover_cameras

cfg = load_config(allow_incomplete=True)
print("正在扫描局域网海康设备 (SADP 组播 + ARP)...")
devices = discover_cameras(timeout=2.2, target_mac=cfg.mac)
if not devices:
    print("未发现海康设备，请确认摄像头已通电且与本机在同一局域网。")
    sys.exit(1)
for d in devices:
    mark = " [匹配已保存 MAC]" if cfg.mac and d.get("mac") == cfg.mac else ""
    print(
        f"- {d['host']}:{d.get('http_port', 80)}  "
        f"MAC={d.get('mac') or '--'}  "
        f"Model={d.get('model') or '--'}  "
        f"({d.get('source', '')}){mark}"
    )
PY
}

PLIST_LABEL="com.local.hik-camera-console"
PLIST_PATH="${HOME}/Library/LaunchAgents/${PLIST_LABEL}.plist"

cmd_install_autostart() {
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "install-autostart 仅支持 macOS LaunchAgent" >&2
    exit 1
  fi
  mkdir -p "${HOME}/Library/LaunchAgents"
  local py_bin
  py_bin="$(command -v python3)"
  cat > "$PLIST_PATH" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${py_bin}</string>
    <string>${DIR}/server.py</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${DIR}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_FILE}</string>
  <key>StandardErrorPath</key>
  <string>${LOG_FILE}</string>
</dict>
</plist>
EOF
  launchctl unload "$PLIST_PATH" 2>/dev/null || true
  launchctl load "$PLIST_PATH"
  echo "已安装开机自启 LaunchAgent: ${PLIST_PATH}"
}

cmd_uninstall_autostart() {
  if [[ -f "$PLIST_PATH" ]]; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "已卸载开机自启 LaunchAgent: ${PLIST_PATH}"
  else
    echo "未检测到已安装的 LaunchAgent (${PLIST_PATH})"
  fi
}

cmd_start() {
  local open_browser=1
  local daemon_mode=0
  for arg in "$@"; do
    case "$arg" in
      --no-open) open_browser=0 ;;
      --daemon|-d) daemon_mode=1 ;;
      *)
        echo "未知参数: $arg" >&2
        echo "用法: $0 [start|stop|restart|status|doctor|discover] [--no-open] [--daemon|-d]" >&2
        exit 2
        ;;
    esac
  done

  local pids
  pids="$(get_listen_pids)"
  if [[ -n "$pids" ]]; then
    echo "控制台已在运行: ${URL} (PID: $(echo "$pids" | tr '\n' ' ' | sed 's/ $//'))"
    if [[ "$open_browser" -eq 1 ]]; then
      open_browser_url "$URL"
    fi
    exit 0
  fi

  if [[ "$daemon_mode" -eq 1 ]]; then
    nohup python3 "$DIR/server.py" >>"$LOG_FILE" 2>&1 </dev/null &
    PID=$!
    echo "$PID" > "$PID_FILE"
  else
    python3 "$DIR/server.py" &
    PID=$!
    echo "$PID" > "$PID_FILE"
  fi

  cleanup_on_term() {
    rm -f "$PID_FILE"
    if kill -0 "$PID" 2>/dev/null; then
      kill -TERM "$PID" 2>/dev/null || true
      wait "$PID" 2>/dev/null || true
    fi
  }

  on_int() {
    wait "$PID" 2>/dev/null || true
    rm -f "$PID_FILE"
    exit 130
  }

  if [[ "$daemon_mode" -eq 0 ]]; then
    trap on_int INT
    trap cleanup_on_term TERM EXIT
  fi

  local ready=0
  for _ in $(seq 1 40); do
    if ! kill -0 "$PID" 2>/dev/null; then
      rm -f "$PID_FILE"
      if [[ "$daemon_mode" -eq 0 ]]; then
        trap - INT TERM EXIT
        wait "$PID" || exit $?
      else
        echo "启动失败，最近日志：" >&2
        tail -n 20 "$LOG_FILE" >&2 || true
      fi
      echo "启动失败: server.py 已提前退出" >&2
      exit 1
    fi
    if health_check; then
      ready=1
      break
    fi
    sleep 0.15
  done

  if [[ "$ready" -ne 1 ]]; then
    echo "启动超时: 6 秒内未能连接 ${URL}/api/health" >&2
    if [[ "$daemon_mode" -eq 1 ]]; then
      kill -TERM "$PID" 2>/dev/null || true
      rm -f "$PID_FILE"
    fi
    exit 1
  fi

  if [[ "$open_browser" -eq 1 ]]; then
    open_browser_url "$URL"
  fi

  if [[ "$daemon_mode" -eq 1 ]]; then
    echo "控制台已在后台启动: ${URL} (PID: ${PID}, 日志: ${LOG_FILE})"
    exit 0
  fi

  wait "$PID"
  local rc=$?
  rm -f "$PID_FILE"
  trap - INT TERM EXIT
  exit "$rc"
}

ACTION="${1:-start}"
case "$ACTION" in
  start)
    shift || true
    cmd_start "$@"
    ;;
  --no-open|--daemon|-d)
    cmd_start "$@"
    ;;
  stop)
    cmd_stop
    ;;
  restart)
    shift || true
    cmd_stop
    cmd_start "$@"
    ;;
  status)
    cmd_status
    ;;
  doctor)
    cmd_doctor
    ;;
  discover)
    cmd_discover
    ;;
  ctl)
    shift || true
    exec python3 "$DIR/hikctl.py" "$@"
    ;;
  install-autostart)
    cmd_install_autostart
    ;;
  uninstall-autostart)
    cmd_uninstall_autostart
    ;;
  -h|--help)
    echo "用法: $0 [start|stop|restart|status|doctor|discover|ctl|install-autostart|uninstall-autostart] [--no-open] [--daemon|-d]"
    ;;
  *)
    echo "未知子命令: $ACTION" >&2
    echo "用法: $0 [start|stop|restart|status|doctor|discover|ctl|install-autostart|uninstall-autostart] [--no-open] [--daemon|-d]" >&2
    exit 2
    ;;
esac
