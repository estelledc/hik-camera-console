#!/usr/bin/env python3
"""Agent-ready CLI entrypoint for Hikvision Camera Console."""

from __future__ import annotations

import sys

from camera_console.cli import main

if __name__ == "__main__":
    sys.exit(main())
