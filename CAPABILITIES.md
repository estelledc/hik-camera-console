# 官方能力清单与实测报告 (`DS-2DC2204IW-DE3/W`)

基于固件 `V5.4.22 build 170303` 对 53 个官方 ISAPI 接口及本地控制台的全量实测结果（所有可写测试项均已恢复至测试前基线，6 份核心配置 XML 逐行完全一致）。

## 1. 云台与预置位（`PTZCtrl`）

| 功能 | 接口 / 方式 | 实测结果 | 备注 |
| --- | --- | --- | --- |
| 连续转动（水平/俯仰） | `POST /api/ptz/continuous` | 通过 | `450ms` 点动与手动 `/api/ptz/stop` 均响应正常 |
| 连续光学变焦 | `POST /api/ptz/continuous` (`zoom`) | 通过 | `500ms` 变焦 `1.0× → 1.4×` |
| 绝对定位 | `POST /api/ptz/absolute` | 通过 | 目标 `(45.0°, 15.0°, 2.0×)` 实测精确命中 |
| 预置位创建/调用/删除 | `/api/ptz/preset/{set,goto,id}` | 通过 | 使用临时位 `299` 完整闭环测试并已删除 |
| 内置预置位保护 | `94` 写入/删除 | 通过 | 均返回 `400` 拦截，保护生效 |
| 巡航路径（Patrols） | `GET /ISAPI/PTZCtrl/channels/1/patrols` | 可读（已接入 UI） | 最多 `8` 条；控制台支持创建、编辑回填、单点速度/停留配置、启停与删除 |
| 守望动作（ParkAction） | `GET /ISAPI/PTZCtrl/channels/1/parkaction` | 可读 | 默认**已开启**：空闲 `5` 后回到预置位 `32` |
| 花样扫描（Patterns） | `GET /ISAPI/PTZCtrl/channels/1/patterns` | 不支持 | `maxPatternNum = 0` |
| 3D 定位 / 限位 | `capabilities` 声明支持 | 已接入 UI | 3D 框选支持非 16:9 黑边修正；`/limit` 直接 GET 返回 `403` |

### 内置 16 个特殊指令预置位（禁止覆盖/删除）
`34` 回到零点、`35–38` / `102–105` 巡航扫描 1–8、`39` 白天模式、`40` 黑夜模式、`45` 一键巡航、`92` 设置手动限位、`93` 确认手动限位、`94` 远程重启（高危）、`95` 主菜单。

## 2. 码流、实时预览与抓拍

| 功能 | 码流 / 接口 | 实测结果 | 备注 |
| --- | --- | --- | --- |
| 高清抓拍 | `GET /api/snapshot` | 通过 | `image/jpeg`，`65,891 B` |
| 抓拍保存到本地 | `POST /api/snapshot/save` | 通过 | `source=isapi_101`，`66,041 B`（测试文件已清理） |
| 主码流 `101` | `1280×720` ~ `1920×1080` (`H.264` / `H.265`) | 通过 | 首帧 `62ms`，约 `25.8 fps`；已支持 `/api/stream/video` 动态读取硬件上限与一键画质档位切换 |
| 均衡码流 `103` | `704×576 H.264` | 通过 | 切换首帧约 `6.2s`，约 `19.1 fps`（配置 `6144 kbps`） |
| 流畅码流 `102` | `352×288 H.264` | 通过（切换慢） | 从 `103` 切换冷启动 > 8s，稳定后 `26.6 fps`（配置 `6144 kbps`） |
| 码流重启 | `POST /api/stream/restart` | 通过 | `101` 重启恢复约 `5.6s` |

> **发现**：`102` 和 `103` 的码率配置偏高（`6144 kbps`，甚至高于 `101` 主码流的 `2048 kbps`），加上相机网口此前上报 `10Mbps / half duplex`，会导致切换 `102/103` 时冷启动偏慢。

## 3. 图像与光学（`Image/channels/1/*`）

以下接口均已完成 **读取 → 微调写入 → 回读校验 → 恢复基线** 闭环测试：

| 参数 | 接口 | 实测结果 | 基线值 |
| --- | --- | --- | --- |
| 亮度 `brightnessLevel` | `/ISAPI/Image/channels/1/color` | 通过 | `50` |
| 锐度 `SharpnessLevel` | `/ISAPI/Image/channels/1/sharpness` | 通过 | `50` |
| 宽动态 `WDR.mode` | `/ISAPI/Image/channels/1/WDR` | 通过 | `close` |
| 背光补偿 `BLC.enabled` | `/ISAPI/Image/channels/1/BLC` | **部分（未生效）** | `false`（`PUT` 返回 200 但回读仍为 `false`） |
| 强光抑制 `HLC.enabled` | `/ISAPI/Image/channels/1/HLC` | 通过 | `false` |
| 降噪 `generalLevel` | `/ISAPI/Image/channels/1/noiseReduce` | 通过 | `50` |
| 白平衡 `WhiteBalanceStyle` | `/ISAPI/Image/channels/1/whiteBalance` | 通过 | `auto` |
| 日夜切换 `IrcutFilterType` | `/ISAPI/Image/channels/1/ircutFilter` | 通过 | `day` |
| 镜像翻转 `ImageFlip.enabled` | `/ISAPI/Image/channels/1/imageFlip` | 通过 | `true`（`CENTER`） |
| 聚焦模式 `focusStyle` | `/ISAPI/Image/channels/1/focusConfiguration` | 通过 | `SEMIAUTOMATIC` |
| 曝光等级 `exposureLevel` | `/ISAPI/Image/channels/1/exposure` | 通过 | `4` |

## 4. 画面叠加、隐私遮蔽与事件/智能检测

| 功能 | 接口 | 实测结果 | 说明 |
| --- | --- | --- | --- |
| OSD 叠加 | `/ISAPI/System/Video/inputs/channels/1/overlays` | 通过 | 通道名叠加开关可写并已恢复（时间叠加默认开启） |
| 隐私遮蔽 | `/ISAPI/System/Video/inputs/channels/1/privacyMask` | 通过 | 总开关可写并已恢复 |
| 移动侦测 | `/ISAPI/System/Video/inputs/channels/1/motionDetection` | 通过（已接入网格编辑） | 开关与 18×22 网格区域可配置（实时告警监听可手动开启并联动抓拍） |
| 遮挡报警 | `/ISAPI/System/Video/inputs/channels/1/tamperDetection` | **部分（未生效）** | `PUT` 返回 200 但回读仍为 `false`（可能需要先配置检测区域） |
| 越界/区域入侵/音频异常/ROI | `/ISAPI/Smart/capabilities` + `LineDetection` / `FieldDetection` | 已接入区域绘制与开关 | 支持在实时画面绘制越界线与 4 顶点入侵框；不支持人脸/人员/徘徊/停车/遗留物等 |

## 5. 音频、系统状态与存储（已接入监听/对讲与本地录像）

- **音频采集**：`/ISAPI/System/Audio/channels`（`id=1`，`enabled=true`）；主码流 `/ISAPI/Streaming/channels/101` 默认 `<Audio><enabled>false</enabled>`，控制台已提供「主码流封装音频 (101)」开关及 `/stream.audio` 浏览器实时监听。
- **双向对讲**：`/ISAPI/System/TwoWayAudio/channels`（`G.711alaw`，`MicIn`，音量 `32`，`enabled=false`）；控制台已对接 `/open`、chunked `/audioData`、`/close` 与浏览器麦克风采集。
- **系统状态**：`/ISAPI/System/status` 可读实时 CPU、内存与运行时长
- **存储与录像**：`/ISAPI/ContentMgmt/Storage`、`record/tracks` 可读（当前无 HDD/SD 卡）；控制台支持本地 `ffmpeg -c:v copy` 分片 MP4 无损录像、定时抓拍、日期筛选与磁盘保护。

## 6. 明确返回 `403 Forbidden` 的路径（后续跳过）

`/ISAPI/System/Network/ports`、`/ISAPI/System/Network/wireless`、`/ISAPI/Streaming/capabilities`、`/ISAPI/Image/channels/1/supplementLight`、`/ISAPI/PTZCtrl/channels/1/homeposition`、`/ISAPI/PTZCtrl/channels/1/PTZOSDCfg`、`/ISAPI/PTZCtrl/channels/1/onepushfoucs/status`、`/ISAPI/PTZCtrl/channels/1/limit`、`/ISAPI/PTZCtrl/channels/1/prioritize`、`/ISAPI/PTZCtrl/channels/1/focus`、`/ISAPI/PTZCtrl/channels/1/iris`。

## 7. 环境注意事项与兼容说明

- **ONVIF 未开启**：实测设备 `/onvif/device_service` 无响应，本控制台基于标准 **ISAPI + RTSP** 工作，无需开启 ONVIF。
- **代理 / TUN 网卡共存**：本机开启 TUN/代理网卡时，ISAPI 请求强制绕过 HTTP 代理，SADP 组播自动通过 `IP_BOUND_IF` 绑定物理网卡。
- **特殊字符密码**：密码包含 `@`、`:` 等字符时，RTSP URL 已自动进行 URL 编码，错误日志通过 `redact()` 同时脱敏明文与 URL 编码形式。
- **命令行全能力驱动**：上述所有已接入接口均可通过 `hikctl.py` / `./start.sh ctl` 以结构化 JSON 调用（运行 `./hikctl.py commands --pretty` 查看完整命令与安全级别清单）。

## 8. 量化性能与光学实测指标摘要

完整的 PTZ 运动时延、变焦几何非线性标定、机械回程间隙（Backlash）、物理光学变焦 vs 数码裁剪信息增益、变焦后半自动对焦收敛曲线、边缘告警/音频采集及强逆光 ISP / 码率压缩敏感度实测数据与图表见 [BENCHMARKS.md](BENCHMARKS.md)：

- **响应与运动耗时**：`/api/status` p50 **`0.41 ms`**，`/api/snapshot` p50 **`720.63 ms`**；`pan 10°/30°/60°` 到位耗时 **`0.94s / 1.27s / 2.01s`**，`zoom 1×→4×` 耗时 **`3.45s`**。
- **运动模糊与对焦收敛**：连续转动中帧清晰度（Laplacian `84.0`）仅为停止驻留后（`497.3`）的 **1/6**；`4×` 变焦到位后半自动对焦在 `+0.87s` 存在拉风箱低谷（`51.1`），约 **`+2.4s`** 后收敛至峰值（`97.0–97.7`）。
- **几何标定与回程间隙**：标称 `4.0×` 的 SIFT 实测像素缩放比仅 **`2.53×`**；左右往返归位时编码器误差 `0.0°`，但图像存在 **`~58 px` 水平回程间隙**与 **`~46 px` 垂直回程间隙**。
- **ISP 与码流甜点**：强逆光下开启 `WDR=90` 使暗部亮度 `+41.5%`、ORB 特征点 `+29.5%`（`hlc_enabled=true` 需避免与 `hlc_level` 同传）；`1080p @ 1024 kbps` 相对 `4096 kbps` 省 75% 带宽且 **SSIM = `0.9766` / ORB 零损失**。
