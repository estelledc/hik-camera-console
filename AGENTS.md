# AGENTS.md

本仓库是一个运行在 macOS / Linux 上的海康球机本地控制台与 Agent 友好 JSON CLI（零第三方 Python 依赖）。开始改动前先阅读 `README.md` / `README_CN.md`。

## 环境与约定

- **Python 版本**：兼容 macOS 系统自带的 `Python 3.9+`（保留 `from __future__ import annotations`，避免未导入兼容语法导致启动失败）。
- **依赖策略**：优先保持 `server.py`、`hikctl.py` 与 `camera_console/` 仅使用标准库、`index.html` 与 `static/` 无外部 CDN；依赖外部工具仅限 `ffmpeg`。
- **前后端热更新**：每次处理 `GET /` 与 `GET /static/*` 都会读取磁盘上的前端文件，仅改前端刷新页面即可生效；改 Python 代码需重启服务（`./start.sh restart --daemon --no-open`）。
- **启动与停止**：默认监听 `127.0.0.1:8765`，启动脚本为 `./start.sh`（支持 `start`/`stop`/`restart`/`status`/`doctor`/`discover`/`ctl`）。

## 安全红线

1. **禁止泄露凭证**：不要在代码、文档、测试输出、API 返回值或日志中硬编码或打印摄像头密码（`config.local.json` 中读取）；所有错误文本必须经过 `redact()` 脱敏。
2. **保护配置权限**：保持 `config.local.json` 为 `0600` 权限，不要移出 `.gitignore`。
3. **仅限本地监听**：默认保持 `listen_host` 为 `127.0.0.1`，保留 `_check_origin()` 跨源 CSRF 拦截。
4. **保护内置预置位**：`special_preset_ids`（`34, 35, 36, 37, 38, 39, 40, 45, 92, 93, 94, 95, 102, 103, 104, 105`）是海康特殊指令（含 `94 远程重启`），必须继续禁止覆盖/删除，并在前端对 `94` 保留二次确认。
5. **保留云台急停机制**：不要移除连续运动的服务端自动停止定时器（`CONTINUOUS_SAFETY_TIMEOUT_SEC`）以及前端失焦/切后台自动调用 `/api/ptz/stop` 的逻辑。

## 验证规范

- 自动化验证**默认只做只读或无害检查**：语法检查、`/api/info`、`/api/status`、`/api/presets`、`/api/snapshot`、`/stream.mjpg`、`/api/ptz/stop`、错误预置位拦截（`400`）和跨源拦截（`403`）。
- 未经用户明确要求，**不要主动触发**云台转动、变焦、绝对定位跳转、覆盖/删除预置位或 `94 远程重启` 等会影响现场画面或设备状态的操作。
- 语法与离线测试命令：
  - `python3 -m py_compile server.py hikctl.py camera_console/*.py tests/test_console.py`
  - `python3 -m unittest discover -s tests -v`
  - `bash -n start.sh`
