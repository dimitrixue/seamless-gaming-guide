"""Temporary paths shared with a separately launched desktop process."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import tempfile

if os.name == "nt":
    import winreg
else:
    winreg = None


def _windows_user_temp() -> Path | None:
    # GetTempPath prefers TMP over TEMP. An IDE may replace both variables
    # for its children while the desktop still uses the user's settings.
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            for name in ("TMP", "TEMP"):
                try:
                    value, kind = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                if kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                    path = Path(ntpath.expandvars(value))
                    if path.is_absolute() and path.is_dir():
                        return path
    except OSError:
        pass
    local = os.environ.get("LOCALAPPDATA")
    if local:
        path = Path(local) / "Temp"
        if path.is_absolute() and path.is_dir():
            return path
    return None


def bridge_temp_dir(process_temp: str) -> Path:
    """Resolve one write destination, respecting an explicitly redirected tempfile."""
    current = Path(process_temp)
    if winreg is None:
        return current
    # Correct only an inherited environment path. A caller can override
    # tempfile.tempdir or gettempdir independently for isolation.
    inherited = (os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP"))
    if not any(value and current == Path(value) for value in inherited):
        return current
    return _windows_user_temp() or current


def bridge_file_candidates(filename: str) -> tuple[Path, ...]:
    """Read desktop output first, retaining the process path for legacy producers."""
    current = tempfile.gettempdir()
    preferred = bridge_temp_dir(current) / filename
    fallback = Path(current) / filename
    return (preferred,) if preferred == fallback else (preferred, fallback)
