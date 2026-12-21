#!/usr/bin/env python3
"""Local web console entrypoint for Hikvision PTZ camera (RTSP -> MJPEG + ISAPI PTZ)."""

from __future__ import annotations

from camera_console.http_api import main

if __name__ == "__main__":
    main()
