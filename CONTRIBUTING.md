# Contributing to `hik-camera-console`

Thank you for your interest in contributing! This project aims to stay ultra-lightweight, self-contained, and reliable for Hikvision ISAPI/RTSP camera owners on macOS and Linux.

## Core Design Principles

- **Zero third-party Python dependencies**: `server.py`, `hikctl.py`, and `camera_console/` must only use the Python standard library and stay compatible with **Python 3.9+** (keep `from __future__ import annotations`).
- **Zero external frontend CDNs**: `index.html`, `static/style.css`, and `static/app.js` must work completely offline on a LAN without external scripts, fonts, or icon CDNs.
- **Only external binary dependency**: `ffmpeg`.
- **Security & hardware safety first**:
  - Never hardcode, log, or return camera passwords; always scrub error strings via `redact()`.
  - Keep `listen_host` defaulting to `127.0.0.1` and preserve `_check_origin()` (CSRF + DNS rebinding protection).
  - Preserve built-in special preset protections (`DEFAULT_SPECIAL_PRESETS` and `94` reboot confirmation).
  - Preserve PTZ continuous-movement auto-stop timers (`CONTINUOUS_SAFETY_TIMEOUT_SEC`) and UI blur/visibility stop handlers.

## Development Workflow

1. Fork the repository and create a topic branch:
   ```bash
   git checkout -b feat/your-feature
   ```
2. Make your changes:
   - Frontend edits (`index.html`, `static/*`) take effect immediately on browser refresh.
   - Python edits require restarting the local service (`./start.sh restart --daemon --no-open`).
3. Run all offline checks before submitting a PR:
   ```bash
   python3 -m py_compile server.py hikctl.py camera_console/*.py tests/test_console.py
   python3 -m unittest discover -s tests -v
   bash -n start.sh
   node --check static/app.js  # if Node.js is installed
   ```
4. Add offline unit tests in `tests/test_console.py` (tests must not require physical camera hardware).
5. Ensure no local artifacts (`config.local.json`, `captures/`, `recordings/`, `server.log`) or real device IPs/MACs/serial numbers are included in your diff.

## Camera Compatibility Reports

Tested primarily on `DS-2DC2204IW-DE3/W`, `hik-camera-console` targets standard Hikvision ISAPI + RTSP cameras. If you test on another Hikvision model or firmware version, PRs adding notes to `CAPABILITIES.md` or gracefully handling model-specific ISAPI XML variations are very welcome!
