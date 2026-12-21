# Security Policy

## Security Design

`hik-camera-console` is designed exclusively as a **local LAN camera console**:

1. **Loopback-only by default**: The HTTP server binds to `127.0.0.1:8765` and is not meant to be exposed directly to the public internet.
2. **Cross-origin & DNS rebinding guards**: `_check_origin()` rejects cross-origin browser requests (`Origin` mismatch) and blocks unexpected `Host` headers when bound to loopback interfaces, returning `403 Forbidden`.
3. **Strict local credential handling**:
   - Camera credentials are stored locally in `config.local.json` with atomic writes and `0600` file permissions (ignored by `.gitignore`).
   - `/api/config` never returns the password (`has_password` boolean only).
   - All backend error messages, RTSP `ffmpeg` stderr logs, and CLI error outputs pass through `redact()` to scrub both raw and URL-encoded passwords.
   - `hikctl config set` supports `--password-stdin` so credentials do not appear in shell history or process lists.
4. **Hardware & PTZ safety guards**:
   - Continuous PTZ movement enforces a server-side 8-second automatic stop watchdog (`CONTINUOUS_SAFETY_TIMEOUT_SEC`), plus browser blur/visibility auto-stop.
   - `hikctl --direct ptz move` blocks `--continuous` and guarantees an explicit `stop_move()` before exit.
   - Built-in Hikvision special command presets (`34–40`, `45`, `92–95`, `102–105`, including `94` remote reboot) cannot be overwritten or deleted, and triggering `94` requires explicit confirmation in both the Web UI and CLI (`--confirm-reboot`).
5. **Safe media serving**: Static assets and local media (`captures/`, `recordings/`) are validated against path traversal and restricted to explicit allowlisted extensions.

## Supported Versions

| Version | Supported |
| --- | --- |
| `2.x` | Yes |
| `< 2.0` | No |

## Reporting a Vulnerability

If you discover a security issue (such as credential leakage, CSRF/DNS-rebinding bypass, path traversal, or unsafe command injection):

- Please **do not** open a public GitHub issue with exploit details or real camera credentials.
- Report it privately via GitHub Security Advisories: <https://github.com/estelledc/hik-camera-console/security/advisories/new>.
- Include steps to reproduce, affected files/versions, and any suggested mitigation. We will acknowledge reports promptly and coordinate a fix before public disclosure.
