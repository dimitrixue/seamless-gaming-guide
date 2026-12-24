"""Entrypoint for frozen Windows desktop bundle (WebView2 window + PyQt6 HUD worker)."""

import sys

from core.desktop_app import main

if __name__ == "__main__":
    raise SystemExit(main())
