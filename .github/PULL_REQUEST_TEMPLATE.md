## Summary

Briefly describe what this PR changes and why.

## Verification

- [ ] `python3 -m py_compile server.py hikctl.py camera_console/*.py tests/test_console.py`
- [ ] `python3 -m unittest discover -s tests -v`
- [ ] `bash -n start.sh`
- [ ] `node --check static/app.js`

## Checklist

- [ ] Zero third-party Python dependencies added and Python 3.9+ compatible (`from __future__ import annotations`).
- [ ] No external frontend CDNs introduced.
- [ ] No credentials, real camera IPs/MACs, or local artifacts (`config.local.json`, `captures/`, `recordings/`, `server.log`) committed.
- [ ] Safety guards preserved (CSRF/Host check, `redact()`, special preset `94` protection, PTZ auto-stop timer).
