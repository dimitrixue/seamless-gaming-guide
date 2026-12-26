"""Bounded Windows focus transfer for a separately interactive assistant window."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys


def _user32():
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetForegroundWindow.restype = wt.HWND
    api.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    api.GetWindowThreadProcessId.restype = wt.DWORD
    api.IsWindow.argtypes = [wt.HWND]
    api.IsWindow.restype = wt.BOOL
    api.IsIconic.argtypes = [wt.HWND]
    api.IsIconic.restype = wt.BOOL
    api.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    api.SetForegroundWindow.argtypes = [wt.HWND]
    api.SetForegroundWindow.restype = wt.BOOL
    api.BringWindowToTop.argtypes = [wt.HWND]
    api.BringWindowToTop.restype = wt.BOOL
    api.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    api.AttachThreadInput.restype = wt.BOOL
    api.ClipCursor.argtypes = [ctypes.c_void_p]
    return api


def foreground_window() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        return _user32().GetForegroundWindow() or None
    except OSError:
        return None


def activate_window(hwnd: int, allowed_foreground: set[int | None] | None = None,
                    *, release_cursor: bool = False) -> bool:
    """Transfer focus only while the user remains in the original context.

    Retry callers must provide their captured foreground set. A deliberate Alt+Tab
    to another application cancels retries. No synthetic keystrokes or input hooks.
    """
    if sys.platform != "win32":
        return False
    try:
        api = _user32()
    except OSError:
        return False
    if not api.IsWindow(hwnd):
        return False
    foreground = api.GetForegroundWindow()
    if allowed_foreground is not None and foreground not in allowed_foreground | {hwnd}:
        return False
    attached = False
    get_current_thread_id = ctypes.windll.kernel32.GetCurrentThreadId
    get_current_thread_id.argtypes = []
    get_current_thread_id.restype = wt.DWORD
    current_thread = get_current_thread_id()
    foreground_thread = api.GetWindowThreadProcessId(foreground, None) if foreground else 0
    try:
        if api.IsIconic(hwnd):
            api.ShowWindow(hwnd, 9)  # SW_RESTORE
        api.SetForegroundWindow(hwnd)
        if api.GetForegroundWindow() != hwnd and foreground_thread and foreground_thread != current_thread:
            attached = bool(api.AttachThreadInput(current_thread, foreground_thread, True))
            if attached:
                api.BringWindowToTop(hwnd)
                api.SetForegroundWindow(hwnd)
        focused = api.GetForegroundWindow() == hwnd
        if focused and release_cursor:
            api.ClipCursor(None)
        return focused
    except OSError:
        return False
    finally:
        if attached:
            api.AttachThreadInput(current_thread, foreground_thread, False)
