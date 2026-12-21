# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0] - 2026-12-21

### Added
- **Agent-ready JSON CLI (`hikctl.py` / `./start.sh ctl`)**: Full command-line coverage for PTZ, presets, patrols, park action, stream quality presets, image/OSD settings, smart detection zones, live alerts, audio/two-way talk (including `talk play <audio-file>`), snapshots, recording, timelapse, and media management, with machine-readable JSON output and self-discovery (`hikctl commands`).
- **Video Stream Encoding & Quality Presets (`/api/stream/video`)**: Inspect hardware stream capabilities (`resolutions`, `H.264`/`H.265`, FPS, CBR/VBR bitrate limits) and switch one-click quality tiers (`ultra1080`, `fine1080_265`, `hd1080_264`, `hd960`, `std720`, `eco720`) or custom encoding parameters plus MJPEG preview quality `Q`.
- **Live Audio Monitoring & Two-Way Talk**: Shared `RTSPAudioWorker` (`/stream.audio`) with auto MP3/WAV encoder detection, pure-Python ITU-T G.711 A-law encoder, and `TwoWayAudioSession` browser microphone talkback with auto-enable retry.
- **Interactive Smart Detection Zones**: In-browser SVG drawing over live video for Line Crossing (2-point), Intrusion Field (4-vertex polygon), and 18×22 Motion Detection grid (`gridMap` hex codec), plus opt-in real-time ISAPI alert stream listening with auto-snapshot cooldown linkage.
- **Redesigned Dark Broadcast Web UI**: Compact top command bar, quick quality switcher, collapsible inspector sidebar (`B` shortcut), live HUD telemetry, and clean 5-tab layout.
- **Open-Source Infrastructure**: MIT `LICENSE`, `pyproject.toml`, bilingual `README.md` / `README_CN.md`, `SECURITY.md`, `CONTRIBUTING.md`, GitHub Actions CI matrix (Linux & macOS, Python 3.9–3.13), and Issue/PR templates.

### Changed
- **Lower-latency RTSP → MJPEG pipeline**: Tuned `ffmpeg` low-delay flags, TCP `NODELAY`, and chunk coalescing to always emit the freshest frame.
- **Concurrent ISAPI overview loading**: Parallelized `/api/capabilities/overview` with fail-fast reachability probing and thread-local `OpenerDirector` instances to eliminate Digest auth race conditions.
- **Cross-platform `start.sh`**: Added `ss`/`fuser` fallbacks alongside `lsof` for Linux compatibility, plus `./start.sh ctl` wrapper.

### Security
- Added DNS rebinding `Host` header validation when listening on loopback interfaces (`127.0.0.1` / `localhost` / `::1`).
- Added standard security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`).
- Added `--password-stdin` to `hikctl config set` and expanded credential redaction across CLI errors.
- Hardened `hikctl --direct ptz move` to refuse unbounded continuous movement and always send `stop_move()` before process exit.

## [1.0.0] - 2026-12-21

### Added
- Initial zero-dependency local web console for Hikvision PTZ cameras (`server.py`, `camera_console/`, `index.html`, `static/`).
- Shared `RTSPMjpegWorker` with stall watchdog and idle auto-stop, ISAPI PTZ/preset/patrol/parkaction/image/OSD control, SADP + ARP LAN camera discovery (with macOS `IP_BOUND_IF`), lossless fragmented MP4 recording, timelapse capture, and offline unit tests.
