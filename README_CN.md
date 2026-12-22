# 海康球机本地控制台 (`hik-camera-console`)

[![CI](https://github.com/estelledc/hik-camera-console/actions/workflows/ci.yml/badge.svg)](https://github.com/estelledc/hik-camera-console/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)](pyproject.toml)
[![Zero Python Deps](https://img.shields.io/badge/Python%20Deps-Zero%20(stdlib%20only)-10b981.svg)](pyproject.toml)

[English](README.md) | **简体中文**

面向 **macOS** 与 **Linux** 的零第三方 Python 依赖海康威视球机/网络摄像头本地 Web 控制台与 **Agent 友好 JSON CLI**。

无需 Windows「海康交付助手」或老旧浏览器插件，直接通过 **RTSP → `ffmpeg` MJPEG** 在现代浏览器中低延迟预览画面，通过 **ISAPI（HTTP Digest）** 完整掌控云台、预置位、巡航、画质编码、实时监听、双向语音对讲、智能侦测区域绘制、实时告警联动抓拍与本地无损录像——全程纯局域网本地运行。

---

## 核心特性

- **零第三方 Python 依赖、零外部 CDN**：后端仅使用 `Python 3.9+` 标准库，前端暗色控制台完全本地自托管；唯一外部依赖仅为 `ffmpeg`。
- **低延迟共享拉流广播**：`RTSPMjpegWorker` 维护**唯一** `ffmpeg` 拉流进程，启用低延迟参数、TCP `NODELAY` 与最新帧合并，避免老旧球机多路并发过载；内置 12 秒断流看门狗自动重连、无观看端 15 秒自动停流。
- **一键画质档位与编码控制**：自动读取摄像头硬件码流能力（`/ISAPI/Streaming/channels/{id}/capabilities`），支持一键切换 `ultra1080` / `fine1080_265` / `hd1080_264` / `hd960` / `std720` / `eco720` 档位，或自定义分辨率、`H.264`/`H.265`、帧率、CBR/VBR 码率及 MJPEG 预览质量 `Q`。
- **完整云台与预置位/巡航/3D 框选**：长按与点动双模式、键盘快捷键、精准绝对定位、画面 3D 框选定位放大（自动修正非 16:9 黑边）、8 条巡航路径、空闲守望动作与 16 个内置指令预置位写删保护。
- **实时声音监听与双向语音对讲**：共享 `/stream.audio` 浏览器监听（自动选择 MP3/WAV 编码）；内置纯 Python **ITU-T G.711 A-law** 编码器，支持浏览器麦克风实时对讲与 CLI 音频文件播报（`hikctl talk play`）。
- **画面交互式智能区域绘制与告警联动**：在实时视频上通过 SVG 直接绘制越界线、4 顶点入侵框与 18×22 移动侦测网格；支持按需开启 ISAPI 实时告警事件流并配置冷却时间自动抓拍。
- **无损分片录像与定时抓拍**：`ffmpeg -c:v copy` 分片 MP4 写入 `recordings/`（断电不损坏文件），支持自动分段、500 MB 磁盘余量保护、浏览器内 HTTP `Range` 拖动播放与定时抓拍。
- **代理/TUN 环境友好的局域网发现**：SADP 组播（`239.255.255.250:37020`）在 macOS 上通过 `IP_BOUND_IF` 自动绑定物理网卡并跳过 `utun*`，配合 ARP 回退与 ISAPI 代理绕过。
- **Agent 友好 JSON CLI（`hikctl`）**：50+ 结构化 JSON 命令与自发现清单（`hikctl commands`），方便自动化脚本与 AI Agent 调用。

---

## 快速启动

### 环境依赖

- **Python 3.9+**（macOS 与主流 Linux 发行版自带）
- **`ffmpeg`**（macOS 可执行 `brew install ffmpeg`，Linux 可执行 `sudo apt install ffmpeg`，或通过 `HIK_FFMPEG` 指定路径）

### 启动控制台

```bash
git clone https://github.com/estelledc/hik-camera-console.git
cd hik-camera-console

# 启动服务并自动打开浏览器访问 http://127.0.0.1:8765
./start.sh
```

即使未预先创建 `config.local.json`，直接运行 `./start.sh` 也能正常启动并自动切换至浏览器「**设备**」面板；点击「**扫描局域网**」填入设备 IP，输入密码保存即可（自动以 `0600` 权限原子写入 `config.local.json`）。

### 常用管理命令

```bash
./start.sh --no-open                  # 前台启动，不自动打开浏览器
./start.sh --daemon --no-open         # 后台常驻运行（日志写入 server.log）
./start.sh status                     # 查看运行状态与 PID
./start.sh stop                       # 停止服务
./start.sh restart --daemon --no-open # 重启后台服务
./start.sh doctor                     # 一键自检 Python、ffmpeg、配置权限与运行状态
./start.sh discover                   # 终端扫描局域网海康设备（SADP + ARP）
./start.sh ctl <args...>              # 调用 hikctl 全功能 JSON CLI
./start.sh install-autostart          # （macOS）安装 LaunchAgent 开机自启
./start.sh uninstall-autostart        # （macOS）卸载 LaunchAgent 开机自启
```

默认访问地址：<http://127.0.0.1:8765>

### 环境变量覆盖

除 `config.local.json`（模板见 `config.example.json`）外，也可通过以下环境变量覆盖：

`HIK_HOST`、`HIK_HTTP_PORT`、`HIK_RTSP_PORT`、`HIK_USER`、`HIK_PASSWORD`、`HIK_CHANNEL`、`HIK_LISTEN_HOST`、`HIK_PORT`、`HIK_STREAM`、`HIK_MJPEG_QUALITY`、`HIK_MAC`、`HIK_FFMPEG`。

---

## Agent 友好 JSON CLI (`hikctl`)

所有控制台能力均可通过 `hikctl.py` 或 `./start.sh ctl` 以结构化 JSON 驱动：

```bash
# 查看所有命令与安全级别（read / write / destructive）
./hikctl.py commands --pretty

# 只读查询：状态、设备信息、局域网扫描
./hikctl.py status --pretty
./hikctl.py info --pretty
./hikctl.py discover --pretty

# 安全更新密码（通过 stdin 传入，避免进入命令历史或 ps 列表）
printf '%s\n' "$CAMERA_PASS" | ./hikctl.py config set --host 192.168.1.64 --password-stdin

# 云台控制（默认安全点动 400ms；--direct 模式退出前强制发送急停）
./hikctl.py ptz move --pan 30 --duration-ms 400
./hikctl.py ptz goto --az 90 --el 15 --zoom 2.0
./hikctl.py ptz stop

# 预置位与巡航（94 远程重启必须显式传入 --confirm-reboot）
./hikctl.py preset list --pretty
./hikctl.py preset goto 1
./hikctl.py patrol save 1 --name "门口巡检" --presets 1,2@20/15

# 画质档位与编码查询/切换（hd1080_264 为默认推荐的 1080P @ 1024 kbps 带宽甜点）
./hikctl.py stream quality get --pretty
./hikctl.py stream quality preset hd1080_264

# 高清抓拍、无损录像与语音文件播报
./hikctl.py snapshot save --out ./latest.jpg
./hikctl.py record start --segment-sec 900
./hikctl.py record stop
./hikctl.py talk play ./notice.wav
```

当未运行后台 Web 服务时，可加 `--direct` 直接执行无状态 ISAPI/SADP 命令。

---

## 键盘快捷键（Web 端）

| 快捷键 | 功能 |
| --- | --- |
| `↑` `↓` `←` `→` 或 `W` `A` `S` `D` | 云台方向控制（长按 / 点动模式） |
| `+` / `-` 或 `E` / `Q` | 光学变焦拉近 / 拉远 |
| `Space` | 云台紧急停止 |
| `P` | 抓拍高清图片保存到 `captures/` |
| `B` | 折叠 / 展开右侧控制面板 |
| 双击画面 | 切换全屏预览 |
| `Esc` | 关闭预览弹窗 / 取消 3D 框选或区域绘制 |

---

## 迁移到新设备 & 断网/断电恢复指南

1. **换到新电脑 / 新环境**：
   - 安装 `Python 3.9+` 与 `ffmpeg`，直接执行 `./start.sh` 即可在浏览器「**设备**」面板扫描局域网并保存配置。
   - 执行 `./start.sh doctor` 可一键诊断依赖、超时参数与配置权限。
2. **断电 / 断网 / 路由器重启后恢复**：
   - **IP 未变**：后端 `ffmpeg` RTSP 超时 + 12 秒无帧看门狗自动重连，前端恢复后自动重新加载设备状态与实时画面，无需手动刷新。
   - **DHCP 导致 IP 变化**：点击「**扫描局域网**」（或运行 `./start.sh discover`），已保存 MAC 时自动高亮原设备，一键填入保存即可无缝重连。
   - **开启了代理 / TUN 网卡**：ISAPI 已强制绕过代理，SADP 自动跳过 `utun*` 并绑定物理网卡。

---

## 目录结构

| 文件 | 说明 |
| --- | --- |
| `server.py` | 零第三方依赖的 Web 控制台启动入口 |
| `hikctl.py` | 零第三方依赖的全功能 JSON CLI 入口 |
| `camera_console/config.py` | `AppConfig`、画质档位 `QUALITY_PRESETS`、`0600` 原子持久化与 `ffmpeg` 探测 |
| `camera_console/discovery.py` | 局域网设备发现（SADP 组播 + macOS `IP_BOUND_IF` 物理网卡绑定 + ARP 回退） |
| `camera_console/xml_utils.py` | XML 解析/打补丁、18×22 移动网格编解码、参数校验与凭证脱敏 `redact()` |
| `camera_console/isapi.py` | 线程安全 ISAPI 客户端（每线程独立 Digest 认证、代理绕过、PTZ 急停、图像/叠加/事件/守望） |
| `camera_console/worker.py` | `RTSPMjpegWorker` 单例 `ffmpeg` 低延迟拉流、断流看门狗与 MJPEG 广播 |
| `camera_console/audio.py` | `RTSPAudioWorker` 实时声音监听、纯 Python G.711 A-law 编码与 `TwoWayAudioSession` |
| `camera_console/media.py` | 无损分片 MP4 录像、定时抓拍、告警流监听联动抓拍与安全媒体管理 |
| `camera_console/http_api.py` | 本地 HTTP 服务、路由分发、CSRF/防 DNS 重绑定校验、Range 播放与静态资源托管 |
| `camera_console/cli.py` | `hikctl` 命令解析、安全守卫与 HTTP / `--direct` 分发器 |
| `index.html`, `static/` | 暗色广电风格控制台前端（无外部 CDN） |
| `tests/test_console.py` | 纯标准库离线单元测试 |
| `start.sh` | 一键启动/停止/重启/状态/诊断/扫描脚本 |

---

## 本地 HTTP API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/`, `/static/*` | 控制台页面与静态资源（每次请求直接读取磁盘，无缓存） |
| `GET` | `/stream.mjpg`, `/stream.audio` | 共享 `ffmpeg` 实时 MJPEG 视频流与低延迟音频监听流（MP3/WAV） |
| `GET` | `/api/health`, `/api/status`, `/api/info` | 本地健康检查、实时姿态/流状态轮询与设备元数据 |
| `GET` / `POST` | `/api/config` | 读取非敏感连接配置（永不返回密码）/ 保存 `0600` 配置并立即重连 |
| `GET` | `/api/discover` | SADP 组播 + ARP 扫描局域网海康设备 |
| `GET` | `/api/capabilities/overview` | 官方能力总览（系统、时间、网络、图像、叠加、守望、巡航、智能事件、音频、存储） |
| `GET` / `POST` | `/api/stream/video`, `/api/stream`, `/api/stream/restart` | 查询/修改码流编码与画质档位、切换预览码流、重启拉流进程 |
| `POST` | `/api/ptz/{continuous,stop,absolute,3d}` | 连续/点动控制、云台急停、绝对定位、画面 3D 框选定位放大 |
| `GET` / `POST` / `DELETE` | `/api/presets`, `/api/ptz/preset/{goto,set,id}` | 预置位查询、调用、保存与删除（禁止覆盖/删除内置指令位） |
| `GET` / `POST` / `DELETE` | `/api/patrols`, `/api/ptz/patrol/{save,start,stop,id}` | 巡航路径（`1–8`）管理与启停 |
| `POST` | `/api/ptz/parkaction` | 配置空闲守望动作 |
| `POST` | `/api/image`, `/api/overlays`, `/api/system/time/sync` | 图像与光学参数、OSD/隐私遮蔽与本机时间同步 |
| `GET` / `POST` | `/api/smart/zones`, `/api/smart/{line,field}`, `/api/events/{motion,smart}` | 越界线、4 顶点入侵框、18×22 移动侦测网格与智能开关 |
| `GET` / `POST` | `/api/alerts`, `/api/alerts/{start,stop,clear,config}` | 按需开启/停止实时告警监听、清空事件与配置自动抓拍冷却 |
| `GET` / `POST` | `/api/audio/status`, `/api/audio`, `/api/talk/{start,stop,chunk}` | 音频参数配置、监听/对讲状态与 G.711 A-law / PCM16LE 语音推流 |
| `GET` / `POST` / `DELETE` | `/api/snapshot`, `/api/snapshot/save`, `/api/record/*`, `/api/timelapse/*`, `/api/media*`, `/media/*` | 高清抓拍、无损分段 MP4 录像、定时抓拍、Range 播放与媒体清理 |

---

## 安全与硬件保护机制

- **仅限本地监听**：默认绑定 `127.0.0.1:8765`，启用跨源 `Origin` 校验、防 DNS 重绑定 `Host` 校验以及标准安全响应头（`X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy`）。
- **凭证严格保护**：`config.local.json` 以 `0600` 权限原子保存并被 `.gitignore` 忽略；所有错误文本与 `ffmpeg` 日志均经 `redact()` 脱敏。
- **硬件与云台防失控**：8 秒服务端连续运动急停看门狗、页面失焦/切后台自动急停、`hikctl --direct` 点动退出前强制急停，以及内置 16 个特殊指令预置位保护（含 `94` 远程重启二次确认）。

详情见 [SECURITY.md](SECURITY.md)。

---

## 兼容性与实测报告

已在海康威视 **`DS-2DC2204IW-DE3/W`**（固件 `V5.4.22`）上完成 53 个官方 ISAPI 接口与本地控制台全量实测，同时兼容遵循标准 **ISAPI v2.0 + RTSP** 协议的各类海康球机与枪机/半球设备。

完整实测数据、码流参数与环境排查说明请参阅 [CAPABILITIES.md](CAPABILITIES.md)。

### 硬件实测定量基准指标（`DS-2DC2204IW-DE3/W`）

完整测试数据表与 5 张定量分析图表见 [BENCHMARKS.md](BENCHMARKS.md)：

| 测试维度 | 实测指标 | 工程建议 |
| --- | --- | --- |
| **接口响应时延** | `/api/status` p50 **`0.41 ms`**；`/api/snapshot` p50 **`720.63 ms`** | 高频遥测走 `/api/status`，高频取帧走共享 `/stream.mjpg` |
| **PTZ 阶跃耗时** | 水平 `10°/30°/60°` **`0.94s / 1.27s / 2.01s`**；变焦 `1×→4×` **`3.45s`** | 光学变焦是切换主要瓶颈，多工位轮巡应按相近倍率聚类排序 |
| **运动模糊 vs 驻留** | 连续转动中清晰度 **`84.0`** vs 停止驻留 **`497.3`（5.92×）** | 精细识别与抓拍优先采用“阶跃驻留”而非连续转动跟拍 |
| **几何非线性与回程间隙** | 标称 `4.0×` 实测几何缩放仅 **`2.53×`**；编码器 `0.0°` 误差下存在 **`~58 px` 水平 / `~46 px` 垂直**回程间隙 | 几何投影需实测倍率标定曲线；高精度归位采用固定单向逼近消间隙 |
| **光学变焦与对焦窗口** | `4×` 光学相对 `1×` 数码裁剪清晰度 **`19.1×`**；对焦在 `+0.87s` 跌入谷底，**`+2.4s`** 后收敛 | 大倍率变焦后建议等待 **`≥ 2.4s`** 再抓拍高清效果帧 |
| **逆光 ISP 与码流甜点** | `WDR=90` 暗部亮度 **`+41.5%`**、ORB **`+29.5%`**；`1080p@1024kbps` 省 **75%** 带宽且 **SSIM `0.9766`** | 10Mbps 半双工网口推荐 `hd1080_264`（已设为默认推荐档 `1080p@1024kbps`，比 `720p@1024kbps` 多保留 15.1% 特征） |

### 已知局限性与硬件边界

以下均为实机测试中真实暴露的物理、网络与固件局限，供开发者在搭建主动视觉、标定或 Agent 闭环前提前避坑（详述见 [BENCHMARKS.md](BENCHMARKS.md) 与 [CAPABILITIES.md](CAPABILITIES.md)）：

- **光学变焦机械耗时大**：`1×→4×` 光学变焦需 **`3.45 s`**（慢于水平转 `60°` 的 `2.01 s`），大倍率切换无法满足亚秒级连续跟踪。
- **标称倍率严重非线性**：ISAPI `zoom_x=4.0` 实测 SIFT 几何放大倍数仅 **`2.53×`**（偏差 `-36.8%`），不可直接代入线性针孔相机焦距模型，必须查实测标定曲线。
- **编码器不可见的机械回程间隙（Backlash）**：左右/俯仰往返归位时编码器回读误差为 `0.0°`，但图像实测存在 **`~58 px` 水平**与 **`~46 px` 垂直**偏移；纯开环 `ptz goto` 无法保证像素级重复定位，需采用固定单向逼近或单帧视觉闭环微调。
- **大倍率变焦后存在对焦拉风箱低谷**：`SEMIAUTOMATIC` 对焦在 `4×` 到位后 **`+0.87 s`** 会先跌入最模糊谷底，需等待 **`≥ 2.4 s`** 才收敛至清晰峰值，到位立刻抓拍会拍糊。
- **倒装（`flip_style=CENTER`）下的 3D 框选垂直偏置**：原生 `/api/ptz/3d` 水平居中准确，但倒装时存在系统性垂直偏置。
- **低速网口（`10Mbps / half duplex`）抓拍与切流延迟**：`/api/snapshot` p50 高达 **`720.6 ms`**，高频取帧必须走共享 `/stream.mjpg`；切换至子码流 `102`/`103` 冷启动需 `6–8 s`。
- **固件 ISAPI 互斥与单机边界**：`V5.4.22` 下 `hlc_enabled=true` 与 `hlc_level` 同时下发会返回 `502`（需单独下发 `hlc_enabled`）；`BLC` / `tamperDetection` 写入未持久化生效；11 个 ISAPI 路径返回 `403`；设备未开启 ONVIF；不支持硬件触发线多机同步（多机位需外接 RTCP SR 跨流同步）。

---

## 开发与测试

```bash
# 语法检查
python3 -m py_compile server.py hikctl.py camera_console/*.py tests/test_console.py
bash -n start.sh
node --check static/app.js

# 离线单元测试（无需连接真实摄像头）
python3 -m unittest discover -s tests -v
```

欢迎提交 Issue 与 Pull Request，参与前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 开源协议

[MIT License](LICENSE) © 2026 Jason Xun
