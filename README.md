# 海康球机本地控制台 (`hik-camera-console`)

面向 macOS（Apple Silicon）的海康威视 `DS-2DC2204IW-DE3/W` 局域网轻量控制台。无需 Windows「海康交付助手」或老旧浏览器插件，直接通过 **RTSP → `ffmpeg` MJPEG** 低延迟预览画面，通过 **ISAPI（HTTP Digest）** 控制云台、变焦与预置位。

## 目录结构

| 文件 | 说明 |
| --- | --- |
| `server.py` | 零第三方依赖的启动入口（仅调用 `camera_console.http_api.main`） |
| `camera_console/config.py` | 配置数据结构 `AppConfig`、原子持久化（`0600`）、环境变量覆盖与 `ffmpeg` 探测 |
| `camera_console/discovery.py` | 局域网设备发现（SADP 组播 + macOS `IP_BOUND_IF` 物理网卡绑定 + ARP 回退） |
| `camera_console/xml_utils.py` | XML 解析/打补丁、参数校验与凭证脱敏 `redact()` |
| `camera_console/isapi.py` | 线程安全 ISAPI 客户端（直连绕过代理、Digest 认证、PTZ 急停、图像/叠加/事件/守望接口） |
| `camera_console/worker.py` | `RTSPMjpegWorker` 单例 `ffmpeg` 拉流、断流超时看门狗与 MJPEG 广播 |
| `camera_console/audio.py` | `RTSPAudioWorker` 实时声音监听广播、纯 Python G.711 A-law 编码与 `TwoWayAudioSession` 双向对讲 |
| `camera_console/media.py` | 无损 MP4 录像（`-c:v copy` 分片防断电损坏）、定时抓拍、告警监听联动抓拍与安全媒体管理 |
| `camera_console/http_api.py` | 本地 HTTP 服务、路由分发、运行期重配置、Range 媒体播放、CSRF 校验与静态资源托管 |
| `index.html` | 控制台页面骨架（无外部 CDN） |
| `static/style.css` | 暗色主题样式 |
| `static/app.js` | 前端交互、快捷键与官方能力面板逻辑 |
| `tests/test_console.py` | 纯标准库离线单元测试 |
| `start.sh` | 一键启动/停止/重启/状态脚本 |
| `config.local.json` | 本地设备连接配置（含密码，权限 `0600`，已在 `.gitignore` 中忽略） |
| `config.example.json` | 脱敏配置模板 |
| `captures/` | 点击「抓拍保存」或「定时抓拍」后写入的 JPEG 目录（自动创建，已忽略） |
| `recordings/` | 点击「录像」后无损录制的分片 MP4 目录（自动创建，已忽略） |
| `AGENTS.md` | 供后续 AI Agent 开发时遵守的约束与验证规范 |

## 快速启动

```bash
./start.sh
# 仅启动服务、不自动打开浏览器：
./start.sh --no-open
# 后台常驻运行（日志写入 server.log）：
./start.sh --daemon --no-open
# 环境自检 / 扫描局域网摄像头：
./start.sh doctor
./start.sh discover
# 可选：安装/卸载 macOS 开机自启（LaunchAgent，需手动执行）：
./start.sh install-autostart
./start.sh uninstall-autostart
# 查看状态 / 停止 / 重启：
./start.sh status
./start.sh stop
./start.sh restart --no-open
# 或直接运行：
python3 server.py
```

默认访问地址：<http://127.0.0.1:8765>

也可通过环境变量覆盖 `config.local.json`：

`HIK_HOST`、`HIK_HTTP_PORT`、`HIK_RTSP_PORT`、`HIK_USER`、`HIK_PASSWORD`、`HIK_CHANNEL`、`HIK_LISTEN_HOST`、`HIK_PORT`、`HIK_STREAM`、`HIK_MJPEG_QUALITY`、`HIK_MAC`、`HIK_FFMPEG`。

## 迁移到新设备 & 断网/断电恢复指南

1. **换到新电脑 / 新环境**：
   - 只需安装 `Python 3.9+`（macOS 自带）与 `ffmpeg`（如 `brew install ffmpeg` 或放在 `~/.local/bin/ffmpeg`，也可用 `HIK_FFMPEG` 指定路径）。
   - 即使没有提前创建 `config.local.json`，直接运行 `./start.sh` 也能正常启动并自动切到浏览器「**设备**」面板；点击「**扫描局域网**」填入设备 IP，输入密码并保存即可（自动以 `0600` 权限写入 `config.local.json`）。
   - 运行 `./start.sh doctor` 可一键检查 Python、`ffmpeg`、RTSP 超时参数、配置权限与运行状态。
2. **断电 / 断网 / 路由器重启后恢复**：
   - **IP 未变**：后端 `ffmpeg` 已启用 RTSP I/O 超时 + 12 秒无帧看门狗自动重连，前端断线恢复后会自动重新加载设备信息、预置位和实时画面，无需刷新页面。
   - **DHCP 导致 IP 变化**：在浏览器「**设备**」面板点击「**扫描局域网**」（或在终端运行 `./start.sh discover`），系统会通过绑定物理网卡的 SADP 组播与 ARP 表自动定位设备（已记录 MAC 时会高亮标记原设备），点击「填入」→「保存配置并立即重连」即可无缝恢复，无需重启服务。
   - **本机开启了代理 / TUN 网卡**：ISAPI 请求已强制绕过系统/环境变量 HTTP 代理，SADP 扫描会自动跳过 `utun*` 并绑定物理网卡。

## 已实测设备信息

- **型号**：`DS-2DC2204IW-DE3/W`（200 万像素 4 倍光学变焦室内迷你球机）
- **固件**：`V5.4.22 build 170303`
- **网络**：支持 DHCP（建议在路由器按 MAC 做静态 IP 绑定；断电/换网后可用「扫描局域网」或 `./start.sh discover` 自动找回）
- **开放端口**：`80`（HTTP / ISAPI）、`554`（RTSP）、`8000`（SDK）；`443` / `8443` 关闭
- **码流**：
  - `101`：H.264 `1280×720`（主码流，高清）
  - `103`：H.264 `704×576`（均衡）
  - `102`：H.264 `352×288`（流畅）
- **PTZ 能力（ISAPI 原始单位为 1/10 度或 1/10 倍）**：
  - 水平 `azimuth`：`0–3600`（`0°–360°`）
  - 俯仰 `elevation`：`0–900`（`0°–90°`）
  - 光学变焦 `absoluteZoom`：`10–40`（`1.0×–4.0×`）
  - 连续速度 `pan / tilt / zoom`：`-100..100`
  - 最大预置位 `300`，巡航 `8` 条
- **已知环境特征**：
  - `/onvif/device_service` 无响应/超时（可能未开启 ONVIF），当前方案走 ISAPI + RTSP。
  - `V5.4.22` 旧版 Web 后台依赖传统插件，现代 Mac 浏览器无法免插件预览实时画面。
  - 若本机启用了 TUN/代理网卡（如 `utun4`），普通的 SADP 组播探测（`239.255.255.250:37020`）需通过 `IP_BOUND_IF` 绑定物理网卡（如 `en1`）才能发现设备。
  - 相机 `NetIF 1` 上报 `10Mbps / half duplex`，若画面卡顿可检查网线与交换机/路由器端口。
  - 密码包含 `@` 时，在 RTSP URL 中必须编码为 `%40`（`server.py` 已自动处理）。

## 本地 HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/` | 控制台前端页面（每次请求直接读取 `index.html`） |
| `GET` | `/static/*` | 控制台静态资源（`style.css` / `app.js`，实时从磁盘读取，无缓存） |
| `GET` | `/stream.mjpg` | 共享 `ffmpeg` 进程输出的 MJPEG 实时流 |
| `GET` | `/stream.audio` | 共享 `ffmpeg` 进程输出的低延迟音频监听流（MP3/WAV） |
| `GET` | `/api/audio/status` | 实时监听与双向对讲状态 |
| `GET` | `/api/smart/zones` | 读取越界线、入侵区域与移动侦测 18×22 网格坐标 |
| `GET` | `/api/health` | 轻量健康检查（不请求摄像头，仅返回本地服务与流状态） |
| `GET` | `/api/config` | 读取当前非敏感连接配置（永不返回密码） |
| `POST` | `/api/config` | 更新连接配置、以 `0600` 权限持久化到 `config.local.json` 并立即生效 |
| `GET` | `/api/discover` | 通过 SADP 组播与 ARP 回退扫描局域网海康设备 |
| `GET` | `/api/info` | 设备信息、PTZ 能力与当前状态、码流列表、流状态 |
| `GET` | `/api/status` | 轻量轮询（PTZ 坐标、FPS、帧龄、观看端数量） |
| `GET` | `/api/presets` | 预置位列表（区分 `user_presets` 与 `special_presets`） |
| `GET` | `/api/patrols` | 巡航路径列表（含预置位序列、速度与停留时间） |
| `GET` | `/api/media` | 抓拍图片与本地录像列表、录像与定时抓拍实时状态 |
| `GET` | `/media/{captures,recordings}/{file}` | 安全预览/播放（支持 HTTP Range）或下载媒体文件 |
| `DELETE` | `/api/media/{captures,recordings}/{file}` | 删除指定抓拍或已停止的录像文件 |
| `GET` | `/api/capabilities/overview` | 官方能力总览（系统、时间、网络、图像、叠加、守望、事件、音频、存储、403 清单） |
| `GET` | `/api/snapshot` | 抓拍高清 JPEG（加 `?download=1` 触发下载） |
| `POST` | `/api/snapshot/save` | 将当前高清抓拍写入 `captures/` |
| `POST` | `/api/record/{start,stop}` | 启动/停止本地无损 MP4 录像（支持分段与 500 MB 磁盘保护） |
| `POST` | `/api/timelapse/{start,stop}` | 启动/停止定时抓拍（`5–3600` 秒间隔） |
| `POST` | `/api/media/clear` | 按需清空 `captures` 或已停止的 `recordings` 文件 |
| `GET` | `/api/alerts` | 读取实时告警监听状态与最近告警事件 |
| `POST` | `/api/alerts/{start,stop,clear,config}` | 开启/停止实时告警事件流监听、清空记录或配置告警自动抓拍冷却 |
| `POST` | `/api/talk/{start,stop,chunk}` | 开启/停止双向对讲会话并推送 G.711 A-law / PCM16LE 音频块 |
| `POST` | `/api/smart/{line,field}` | 更新越界侦测线或区域入侵 4 顶点多边形与规则参数 |
| `POST` | `/api/ptz/continuous` | `{pan, tilt, zoom, duration_ms?}` 连续或点动控制 |
| `POST` | `/api/ptz/stop` | 立即停止云台运动并取消自动急停定时器 |
| `POST` | `/api/ptz/absolute` | `{azimuth_deg, elevation_deg, zoom_x}` 绝对定位 |
| `POST` | `/api/ptz/3d` | `{start_x, start_y, end_x, end_y}` 画面 3D 框选定位放大 |
| `POST` | `/api/ptz/preset/goto` | `{id}` 调用预置位（`1–300`） |
| `POST` | `/api/ptz/preset/set` | `{id, name}` 保存当前位置为自定义预置位（禁止覆盖内置指令） |
| `DELETE` | `/api/ptz/preset/{id}` | 删除自定义预置位（禁止删除内置指令） |
| `POST` | `/api/ptz/patrol/{save,start,stop}` | 保存/启动/停止巡航路径（`1–8`） |
| `DELETE` | `/api/ptz/patrol/{id}` | 删除巡航路径 |
| `POST` | `/api/ptz/parkaction` | 更新空闲守望动作配置 |
| `POST` | `/api/image` | 更新图像与光学参数（仅回读图像子配置） |
| `POST` | `/api/overlays` | 更新时间/星期/通道名 OSD 与隐私遮蔽开关 |
| `POST` | `/api/events/motion` | 更新移动侦测开关、灵敏度与 18×22 网格区域 |
| `POST` | `/api/events/smart` | 更新越界侦测与区域入侵开关 |
| `POST` | `/api/audio` | 更新音频采集、双向对讲开关、主码流音频封装与扬声器音量 |
| `POST` | `/api/system/time/sync` | 一键将本机当前时间同步到摄像头 |
| `POST` | `/api/stream` | `{stream_id}` 切换码流（`101`/`103`/`102`） |
| `POST` | `/api/stream/restart` | 重启 `ffmpeg` 拉流子进程 |

## 架构要点

- `RTSPMjpegWorker`：维护**唯一** `ffmpeg` 拉流子进程，通过 `Condition` 将最新 JPEG 帧广播给所有打开的浏览器标签页，避免老球机多路并发过载；最后一个观看端断开 15 秒后自动停流。
- `HikISAPI`：使用线程锁串行化 Digest 认证请求，并在 `401` 时自动重建 `OpenerDirector` 处理 nonce 过期；连续移动自带 **8 秒自动急停定时器**。
- 前端快捷键：`↑↓←→` / `WASD` 控制方向、`+ / -` 或 `E / Q` 变焦、`Space` 急停、`P` 抓拍保存、双击画面全屏。

## 后续可扩展方向

- fMP4 / WebRTC 进一步降低视频带宽与 CPU 占用
- 多设备管理（在同一控制台切换多台海康摄像头）
- 打包为 macOS 菜单栏应用或通过 `./start.sh install-autostart` 启用 LaunchAgent 常驻服务
