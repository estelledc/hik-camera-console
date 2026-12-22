# Hikvision Camera Console (`hik-camera-console`)

[![CI](https://github.com/estelledc/hik-camera-console/actions/workflows/ci.yml/badge.svg)](https://github.com/estelledc/hik-camera-console/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776ab.svg)](pyproject.toml)
[![Dependencies: Zero](https://img.shields.io/badge/Python%20Deps-Zero%20(stdlib%20only)-10b981.svg)](pyproject.toml)

**English** | [简体中文](README_CN.md)

A lightweight, **zero-third-party-dependency** local Web Console and **agent-ready JSON CLI** for Hikvision PTZ / IP cameras on **macOS** and **Linux**.

Skip legacy Windows tools and broken browser plugins: preview live video directly in any modern browser via **RTSP → `ffmpeg` MJPEG**, and control PTZ, presets, patrols, video encoding, audio, smart detection zones, recording, and alerts via **Hikvision ISAPI (HTTP Digest)** — 100% locally on your LAN.

---

## Highlights

- **Zero Python Dependencies & Zero External CDNs**: Pure Python 3.9+ standard library backend + self-contained dark broadcast Web UI. The only external dependency is `ffmpeg`.
- **Low-Latency Shared Video Fan-Out**: A single `RTSPMjpegWorker` `ffmpeg` process broadcasts the freshest frame to all open tabs (avoiding overloading older cameras), with TCP `NODELAY`, a 12-second stall watchdog, and 15-second idle auto-stop.
- **One-Click Stream Quality & Hardware Encoding Control**: Query `/ISAPI/Streaming/channels/{id}/capabilities` and switch quality tiers (`ultra1080`, `fine1080_265`, `hd1080_264`, `hd960`, `std720`, `eco720`), custom resolution/codec (`H.264`/`H.265`)/FPS/CBR/VBR bitrate, and MJPEG preview quality `Q`.
- **Full PTZ, Presets, Patrols & 3D Box Zoom**: Hold/step directional pad, keyboard shortcuts, optical zoom, absolute `(azimuth, elevation, zoom)` positioning, drag-to-zoom 3D box (with letterbox correction), 8 patrol paths, park action, and protected built-in command presets.
- **Live Audio Monitoring & Two-Way Talk**: Shared `/stream.audio` browser listener (auto MP3/WAV) plus pure-Python **ITU-T G.711 A-law** encoder for browser microphone talkback and CLI audio file playback (`hikctl talk play`).
- **Interactive Smart Detection Zones & Real-Time Alerts**: Draw Line Crossing (2-point), Intrusion Field (4-vertex polygon), and 18×22 Motion Detection grids directly over the live video feed, plus opt-in ISAPI `alertStream` monitoring with auto-snapshot cooldown.
- **Lossless Local Recording & Timelapse**: `-c:v copy` fragmented MP4 recording (safe against sudden power loss) with optional segmentation, 500 MB free-disk guard, HTTP `Range` in-browser playback, and periodic timelapse capture.
- **VPN/TUN-Resilient LAN Discovery**: SADP multicast (`239.255.255.250:37020`) bound to physical interfaces via macOS `IP_BOUND_IF` (skipping `utun*`) + ARP fallback, and proxy-bypassed ISAPI requests.
- **Agent-Ready JSON CLI (`hikctl`)**: 50+ structured JSON subcommands with machine-readable self-discovery (`hikctl commands`) for scripts and AI agents.

---

## Quick Start

### Prerequisites

- **Python 3.9+** (pre-installed on macOS and most Linux distributions)
- **`ffmpeg`** (e.g. `brew install ffmpeg` on macOS, `sudo apt install ffmpeg` on Debian/Ubuntu, or point `HIK_FFMPEG` to a binary)

### Launch the Web Console

```bash
git clone https://github.com/estelledc/hik-camera-console.git
cd hik-camera-console

# Start the server and open http://127.0.0.1:8765 in your browser
./start.sh
```

No pre-configuration is required: if `config.local.json` does not exist yet, the console boots cleanly and switches to the **Device (设备)** tab so you can click **Scan LAN (扫描局域网)**, enter your camera password, and save (atomically persisted to `config.local.json` with `0600` permissions).

### Service Management Commands

```bash
./start.sh --no-open                  # Run in foreground without opening a browser
./start.sh --daemon --no-open         # Run in background (logs to server.log)
./start.sh status                     # Check running status & PID
./start.sh stop                       # Stop running server
./start.sh restart --daemon --no-open # Restart background service
./start.sh doctor                     # Inspect Python, ffmpeg, config perms & status
./start.sh discover                   # Scan LAN for Hikvision cameras (SADP + ARP)
./start.sh ctl <args...>              # Invoke the hikctl JSON CLI
./start.sh install-autostart          # (macOS) Install LaunchAgent auto-start
./start.sh uninstall-autostart        # (macOS) Remove LaunchAgent auto-start
```

Default URL: <http://127.0.0.1:8765>

### Configuration & Environment Variables

Copy `config.example.json` to `config.local.json` (optional; the UI creates it automatically with `0600` permissions), or override any setting via environment variables:

| Environment Variable | Config Field | Default | Description |
| --- | --- | --- | --- |
| `HIK_HOST` | `host` | `192.168.1.64` | Camera LAN IP or hostname |
| `HIK_HTTP_PORT` | `http_port` | `80` | Camera HTTP / ISAPI port |
| `HIK_RTSP_PORT` | `rtsp_port` | `554` | Camera RTSP port |
| `HIK_USER` | `username` | `admin` | Camera username |
| `HIK_PASSWORD` | `password` | *(empty)* | Camera password (URL-encoded automatically for RTSP) |
| `HIK_CHANNEL` | `channel` | `1` | Camera channel index (`1–64`) |
| `HIK_LISTEN_HOST` | `listen_host` | `127.0.0.1` | Local HTTP bind address (keep loopback for safety) |
| `HIK_PORT` | `listen_port` | `8765` | Local HTTP listen port |
| `HIK_STREAM` | `default_stream` | `101` | Default RTSP stream (`101`/`103`/`102`) |
| `HIK_MJPEG_QUALITY` | `mjpeg_quality` | `2` | `ffmpeg -q:v` MJPEG quality (`1` best – `15` smallest) |
| `HIK_MAC` | `mac` | *(empty)* | Saved camera MAC for highlighting during DHCP recovery |
| `HIK_FFMPEG` | — | auto-detect | Explicit path to `ffmpeg` executable |

---

## Agent-Ready JSON CLI (`hikctl`)

Every capability of the console is also exposed through `hikctl.py` (or `./start.sh ctl`), outputting structured JSON on stdout (and JSON errors on stderr with exit code `1` or `2`):

```bash
# Discover all commands & safety levels (read / write / destructive)
./hikctl.py commands --pretty

# Read-only status, device info, and LAN scan
./hikctl.py status --pretty
./hikctl.py info --pretty
./hikctl.py discover --pretty

# Update camera password safely without exposing it in shell history
printf '%s\n' "$CAMERA_PASS" | ./hikctl.py config set --host 192.168.1.64 --password-stdin

# PTZ control (defaults to safe 400ms jog; --direct mode also guarantees stop before exit)
./hikctl.py ptz move --pan 30 --duration-ms 400
./hikctl.py ptz goto --az 90 --el 15 --zoom 2.0
./hikctl.py ptz stop

# Presets & patrols (preset 94 reboot is blocked unless --confirm-reboot is passed)
./hikctl.py preset list --pretty
./hikctl.py preset goto 1
./hikctl.py patrol save 1 --name "Entry Patrol" --presets 1,2@20/15

# Stream quality presets & encoding control (hd1080_264 = recommended 1080p @ 1024 kbps sweet spot)
./hikctl.py stream quality get --pretty
./hikctl.py stream quality preset hd1080_264

# High-res snapshot, lossless MP4 recording, timelapse & two-way audio playback
./hikctl.py snapshot save --out ./latest.jpg
./hikctl.py record start --segment-sec 900
./hikctl.py record stop
./hikctl.py talk play ./announcement.wav
```

Pass `--direct` for stateless ISAPI/SADP commands when the background web server is not running.

---

## Keyboard Shortcuts (Web UI)

| Shortcut | Action |
| --- | --- |
| `↑` `↓` `←` `→` or `W` `A` `S` `D` | Pan / Tilt (Hold or Step mode) |
| `+` / `-` or `E` / `Q` | Optical Zoom In / Out |
| `Space` | Emergency PTZ Stop |
| `P` | Save HD Snapshot to `captures/` |
| `B` | Collapse / Expand Inspector Sidebar |
| Double-click video | Toggle Fullscreen |
| `Esc` | Close Modal / Cancel 3D Box or Zone Drawing |

---

## Architecture & Project Structure

```mermaid
flowchart LR
  Browser["Browser Web UI\n(index.html + static/*)"] <-->|"HTTP JSON / MJPEG / Audio"| Server["camera_console.http_api\n(127.0.0.1:8765)"]
  CLI["hikctl.py\n(Agent JSON CLI)"] <-->|"HTTP JSON or --direct"| Server
  Server --> ISAPI["HikISAPI\n(Thread-local Digest + Auto-Stop)"]
  Server --> Video["RTSPMjpegWorker\n(Single ffmpeg fan-out)"]
  Server --> Audio["RTSPAudioWorker &\nTwoWayAudioSession"]
  Server --> Media["RTSPRecorder / Timelapse /\nAlertStreamWorker"]
  Server --> Disc["Discovery\n(SADP IP_BOUND_IF + ARP)"]
  ISAPI <-->|"HTTP Digest (Port 80)"| Cam["Hikvision Camera\n(ISAPI + RTSP)"]
  Video <-->|"RTSP TCP (Port 554)"| Cam
  Audio <-->|"RTSP / ISAPI G.711 A-law"| Cam
  Media <-->|"RTSP copy / ISAPI alertStream"| Cam
  Disc -.->|"UDP 239.255.255.250:37020"| Cam
```

| Path | Purpose |
| --- | --- |
| `server.py` | Zero-dependency HTTP console entrypoint |
| `hikctl.py` | Zero-dependency agent-ready JSON CLI entrypoint |
| `camera_console/config.py` | `AppConfig`, `QUALITY_PRESETS`, `0600` atomic save, env overrides, `ffmpeg` probing |
| `camera_console/discovery.py` | SADP multicast discovery (macOS `IP_BOUND_IF` physical NIC binding) + ARP fallback |
| `camera_console/xml_utils.py` | ISAPI XML parsing/patching, motion grid hex codec, validation, and `redact()` |
| `camera_console/isapi.py` | Thread-safe ISAPI client (per-thread Digest openers, proxy bypass, PTZ safety stop) |
| `camera_console/worker.py` | Shared `RTSPMjpegWorker` with low-delay `ffmpeg` flags and stall watchdog |
| `camera_console/audio.py` | `RTSPAudioWorker`, pure-Python G.711 A-law encoder, and `TwoWayAudioSession` |
| `camera_console/media.py` | Lossless fragmented MP4 recorder, timelapse scheduler, and `AlertStreamWorker` |
| `camera_console/http_api.py` | Local HTTP router, CSRF/Host guard, Range media server, and static file handler |
| `camera_console/cli.py` | Full `hikctl` CLI parser and HTTP/`--direct` dispatcher |
| `index.html`, `static/` | Offline dark-themed broadcast console UI (zero external CDNs) |
| `tests/test_console.py` | Stdlib-only offline unit test suite |
| `start.sh` | Lifecycle management script (`start`/`stop`/`restart`/`status`/`doctor`/`discover`/`ctl`) |

---

## Local HTTP API Summary

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/`, `/static/*` | Web console HTML/CSS/JS (read live from disk) |
| `GET` | `/stream.mjpg`, `/stream.audio` | Shared low-latency MJPEG video and MP3/WAV audio streams |
| `GET` | `/api/health`, `/api/status`, `/api/info` | Local health, live telemetry/PTZ polling, and device metadata |
| `GET` / `POST` | `/api/config` | Read non-sensitive config (no password) / persist `0600` config & reconnect |
| `GET` | `/api/discover` | Scan LAN for Hikvision cameras (SADP + ARP) |
| `GET` | `/api/capabilities/overview` | Full overview (system, time, network, image, overlays, patrols, smart, audio, storage) |
| `POST` | `/api/ptz/{continuous,stop,absolute,3d}` | PTZ movement, emergency stop, absolute positioning, and 3D box zoom |
| `GET` / `POST` / `DELETE` | `/api/presets`, `/api/ptz/preset/{goto,set,id}` | Preset listing, recall, save, and delete (protects built-in special presets) |
| `GET` / `POST` / `DELETE` | `/api/patrols`, `/api/ptz/patrol/{save,start,stop,id}` | Manage and run patrol paths (`1–8`) |
| `POST` | `/api/ptz/parkaction` | Configure idle park action |
| `GET` / `POST` | `/api/stream/video`, `/api/stream`, `/api/stream/restart` | Query/update stream encoding & quality presets, switch stream, or restart `ffmpeg` |
| `POST` | `/api/image`, `/api/overlays`, `/api/system/time/sync` | Adjust image/optical settings, OSD/privacy masks, and sync host clock |
| `GET` / `POST` | `/api/smart/zones`, `/api/smart/{line,field}`, `/api/events/{motion,smart}` | Read and edit Line, Field, and 18×22 Motion zones & toggles |
| `GET` / `POST` | `/api/alerts`, `/api/alerts/{start,stop,clear,config}` | Opt-in real-time ISAPI alert stream listener & auto-snapshot cooldown |
| `GET` / `POST` | `/api/audio/status`, `/api/audio`, `/api/talk/{start,stop,chunk}` | Audio settings, live listener status, and two-way G.711 A-law / PCM16LE talkback |
| `GET` / `POST` / `DELETE` | `/api/snapshot`, `/api/snapshot/save`, `/api/record/*`, `/api/timelapse/*`, `/api/media*`, `/media/*` | HD snapshots, lossless MP4 recording, timelapse, Range playback & safe cleanup |

---

## Security & Hardware Safety

- **Loopback-only by default** (`127.0.0.1:8765`), with `Origin` CSRF validation, `Host` DNS-rebinding rejection, and standard security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`).
- **Strict credential redaction**: `config.local.json` is written atomically with `0600` permissions, ignored by git, never returned by `/api/config`, and redacted from all error strings and `ffmpeg` stderr logs.
- **PTZ & built-in preset guards**: 8-second continuous-motion auto-stop watchdog, blur/tab-hide auto-stop, and write/delete protection on Hikvision's 16 built-in command presets (plus explicit confirmation for preset `94` remote reboot).

See [SECURITY.md](SECURITY.md) for full details.

---

## Hardware Compatibility

Primarily tested on **Hikvision `DS-2DC2204IW-DE3/W`** (firmware `V5.4.22`), and designed around standard **Hikvision ISAPI v2.0 + RTSP** endpoints so it works broadly across Hikvision PTZ domes and IP cameras (non-PTZ models simply ignore PTZ controls while retaining preview, stream quality, image, OSD, smart zones, alerts, audio, and recording).

See [CAPABILITIES.md](CAPABILITIES.md) for the full 53-endpoint hardware test report and troubleshooting notes (DHCP recovery, TUN/proxy coexistence, 10 Mbps half-duplex links, special characters in passwords).

### Real-World Hardware Benchmarks (`DS-2DC2204IW-DE3/W`)

Full quantitative tables and charts are documented in [BENCHMARKS.md](BENCHMARKS.md):

| Benchmark | Measured Result | Practical Takeaway |
| --- | --- | --- |
| **API Latency** | `/api/status` p50 **`0.41 ms`**; `/api/snapshot` p50 **`720.63 ms`** | Use `/stream.mjpg` for continuous frames and `/api/status` for high-rate telemetry |
| **PTZ Step Settling** | Pan `10°/30°/60°`: **`0.94s / 1.27s / 2.01s`**; Zoom `1×→4×`: **`3.45s`** | Optical zoom dominates transition latency; cluster patrols by similar zoom levels |
| **Motion Blur vs Hold** | Continuous pan Laplacian **`84.0`** vs settled **`497.3` (5.92×)** | Use step-and-hold rather than continuous tracking for crisp inspection/OCR |
| **Zoom Geometry & Backlash** | Nominal `4.0×` → **`2.53×`** actual SIFT scale; **`~58 px` H / `~46 px` V** backlash at `0.0°` encoder error | Calibrate zoom non-linearity empirically; approach presets from one direction to cancel gear backlash |
| **Optical Zoom & AF Window** | `4×` optical gives **`19.1×`** sharpness over `1×` digital crop; AF dips at `+0.87s` and settles at **`+2.4s`** | Wait `≥ 2.4s` after large zoom jumps before capturing crisp inspection frames |
| **Backlit ISP & Bitrate** | `WDR=90`: dark luma **`+41.5%`**, ORB **`+29.5%`**; `1080p@1024kbps` saves **75%** bandwidth at **SSIM `0.9766`** | Prefer `1080p@1024kbps` (`hd1080_264`, now the default recommended preset) over `720p@1024kbps` (`-15.1%` features) on 10 Mbps half-duplex links |

### Known Limitations & Hardware Caveats

Real-world hardware testing uncovered the following physical, network, and firmware boundaries that users and downstream vision/agent pipelines should design around (full details in [BENCHMARKS.md](BENCHMARKS.md) and [CAPABILITIES.md](CAPABILITIES.md)):

- **Slow optical zoom actuator**: `1×→4×` optical zoom takes **`3.45 s`** (slower than a `60°` pan at `2.01 s`), making large zoom jumps unsuitable for sub-second continuous tracking.
- **Non-linear nominal zoom**: ISAPI `zoom_x=4.0` corresponds to only **`2.53×`** actual geometric scale (`-36.8%`); do not plug nominal `zoom_x` directly into linear pinhole projection models without empirical calibration.
- **Unreported gear backlash**: Encoder readback reports `0.0°` error on repeated returns, yet image registration reveals **`~58 px` horizontal** and **`~46 px` vertical** mechanical backlash; open-loop `ptz goto` cannot guarantee pixel-level repeatability without single-direction approach or visual closed-loop correction.
- **Post-zoom autofocus hunting trough**: Under `SEMIAUTOMATIC` focus, `4×` zoom drops into a blur dip at **`+0.87 s`** before converging at **`≥ 2.4 s`**—capturing immediately after arrival yields blurry frames.
- **Inverted-mount 3D box vertical offset**: When mounted inverted (`flip_style=CENTER`), native `/api/ptz/3d` centers accurately horizontally but exhibits a systematic vertical offset.
- **Slow snapshot & substream switching on 10 Mbps half-duplex links**: `/api/snapshot` has `p50 = 720.6 ms` (never poll it at high FPS—consume `/stream.mjpg` instead); switching to substreams `102`/`103` cold-starts in `6–8 s`.
- **Firmware ISAPI quirks & single-camera scope**: On `V5.4.22`, sending `hlc_enabled=true` together with `hlc_level` returns `502` (send `hlc_enabled` alone); `BLC` and `tamperDetection` writes do not persist; 11 ISAPI paths return `403 Forbidden`; ONVIF is disabled on this firmware; hardware genlock/multi-camera frame sync is not built in (use external RTCP SR synchronization for multi-camera rigs).

---

## Development & Testing

```bash
# Syntax checks
python3 -m py_compile server.py hikctl.py camera_console/*.py tests/test_console.py
bash -n start.sh
node --check static/app.js

# Offline stdlib unit tests (no camera hardware required)
python3 -m unittest discover -s tests -v
```

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

## License

[MIT License](LICENSE) © 2026 Jason Xun
