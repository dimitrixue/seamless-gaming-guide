"""Entrypoint for frozen Windows desktop bundle (WebView2 window + PyQt6 HUD worker)."""

import sys
from pathlib import Path
import logging

if getattr(sys, "frozen", False):
    logging.getLogger(__name__).info("GTA plugin kit: %s", Path(sys.executable).resolve().parent / "plugins/gta5")

from core.desktop_app import main

if __name__ == "__main__":
    raise SystemExit(main())
