from __future__ import annotations
import ctypes
from ctypes import wintypes as wt
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict, model_validator

from core.runtime_paths import ROOT
from core.interfaces import HintLevel


REPO_ROOT = ROOT
DEFAULT_HOTKEYS_PATH = REPO_ROOT / "data" / "runtime" / "hotkeys.json"

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_INPUT = 0x00FF
VK_NUMPAD0 = 0x60
_KEYPAD_SCAN_CODES = (0x52, 0x4F, 0x50, 0x51, 0x4B, 0x4C, 0x4D, 0x47, 0x48, 0x49)

_KEYPAD_NAV_KEYS = {0x2D, 0x23, 0x28, 0x22, 0x25, 0x0C, 0x27, 0x24, 0x26, 0x21}


class _RawInputDevice(ctypes.Structure):
    _fields_ = [("page", wt.USHORT), ("usage", wt.USHORT), ("flags", wt.DWORD), ("window", wt.HWND)]


class _RawInputHeader(ctypes.Structure):
    _fields_ = [("kind", wt.DWORD), ("size", wt.DWORD), ("device", wt.HANDLE), ("param", wt.WPARAM)]


class _RawKeyboardInput(ctypes.Structure):
    _fields_ = [
        ("header", _RawInputHeader), ("scan_code", wt.USHORT), ("flags", wt.USHORT),
        ("reserved", wt.USHORT), ("vk", wt.USHORT), ("message", wt.UINT), ("extra", wt.ULONG),
    ]


def _physical_key(scan_code: int, flags: int, virtual_key: int) -> int:
    if not (flags & 0x06) and scan_code in _KEYPAD_SCAN_CODES:
        return VK_NUMPAD0 + _KEYPAD_SCAN_CODES.index(scan_code)
    return virtual_key


def _read_raw_keyboard(handle: int) -> _RawKeyboardInput | None:
    get_data = ctypes.windll.user32.GetRawInputData
    get_data.argtypes = (wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT)
    get_data.restype = wt.UINT
    size = wt.UINT()
    header_size = ctypes.sizeof(_RawInputHeader)
    if get_data(handle, 0x10000003, None, ctypes.byref(size), header_size) != 0:
        return None
    if size.value < ctypes.sizeof(_RawKeyboardInput):
        return None
    buffer = ctypes.create_string_buffer(size.value)
    copied = get_data(handle, 0x10000003, buffer, ctypes.byref(size), header_size)
    if copied == 0xFFFFFFFF or copied < ctypes.sizeof(_RawKeyboardInput):
        return None
    keyboard = _RawKeyboardInput.from_buffer_copy(buffer)
    return keyboard if keyboard.header.kind == 1 else None


_MODIFIER_ALIASES: dict[str, int] = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "meta": MOD_WIN,
    "super": MOD_WIN,
}

_SPECIAL_VK_MAP: dict[str, int] = {
    "space": 0x20,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "pgdown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "`": 0xC0,
    "~": 0xC0,
    "grave": 0xC0,
    "-": 0xBD,
    "=": 0xBB,
    "[": 0xDB,
    "]": 0xDD,
    "\\": 0xDC,
    ";": 0xBA,
    "'": 0xDE,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    "pause": 0x13,
    "capslock": 0x14,
}


class HotkeyBindings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    progressive_guide: str = "Alt+G"
    toggle_collectibles: str = "Alt+H"
    voice_assistant: str = "F1"
    fade_hint: str = "F2"
    toggle_always_on: str = "F3"

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_bindings(cls, raw):
        # Older configs used capture/correction keys as voice/fade aliases and stored retired F8/F9/F10 bindings.
        if not isinstance(raw, dict):
            return raw
        values = raw.copy()
        for old, new, default in (("screen_analyze", "voice_assistant", "F8"),
                                  ("quick_ask", "fade_hint", "F9")):
            if new not in values and old in values and values[old] != default:
                values[new] = values.pop(old)
        for retired in ("screen_analyze", "quick_ask", "toggle_hud"):
            values.pop(retired, None)
        if "toggle_always_on" not in values:
            used = {parse_hotkey(values.get(name, field.default))
                    for name, field in cls.model_fields.items() if name != "toggle_always_on"
                    and isinstance(values.get(name, field.default), str)}
            values["toggle_always_on"] = next(
                key for key in ("F3", "Ctrl+F3", "Shift+F3", "Alt+F3", "Ctrl+Shift+F3")
                if parse_hotkey(key) not in used
            )
        return values


def load_hotkey_bindings(path: Path | None = None) -> HotkeyBindings:
    target = path or DEFAULT_HOTKEYS_PATH
    if not target.is_file():
        return HotkeyBindings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return HotkeyBindings.model_validate(raw)
    except Exception:
        return HotkeyBindings()


def save_hotkey_bindings(bindings: HotkeyBindings, path: Path | None = None) -> Path:
    target = path or DEFAULT_HOTKEYS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(bindings.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse hotkey spec like 'Alt+G' or 'Ctrl+Shift+F8' into (win32_mods, vk)."""
    cleaned = spec.strip()
    if not cleaned:
        raise ValueError("Hotkey specification cannot be empty")

    tokens = [tok.strip() for tok in cleaned.split("+") if tok.strip()]
    if not tokens:
        raise ValueError(f"Invalid hotkey specification: {spec!r}")

    mods = 0
    key_token: str | None = None
    for tok in tokens:
        low = tok.lower()
        if low in _MODIFIER_ALIASES:
            mods |= _MODIFIER_ALIASES[low]
        else:
            if key_token is not None:
                raise ValueError(f"Multiple primary keys in hotkey specification: {spec!r}")
            key_token = tok

    if key_token is None:
        raise ValueError(f"Missing primary key in hotkey specification: {spec!r}")

    low_key = key_token.lower()
    vk: int | None = None
    if len(key_token) == 1 and ("a" <= low_key <= "z" or "0" <= low_key <= "9"):
        vk = ord(low_key.upper())
    elif match := re.fullmatch(r"num(?:pad)?\s*([0-9])", low_key):
        vk = VK_NUMPAD0 + int(match[1])
    elif low_key.startswith("f") and low_key[1:].isdigit():
        f_num = int(low_key[1:])
        if 1 <= f_num <= 24:
            vk = 0x70 + (f_num - 1)
    elif low_key in _SPECIAL_VK_MAP:
        vk = _SPECIAL_VK_MAP[low_key]

    if vk is None:
        raise ValueError(f"Unsupported key token {key_token!r} in {spec!r}")
    return mods, vk


class ProgressiveTriggerState:
    """Cycles L1 -> L2 -> L3 -> L1 within same context & timeout window."""

    LEVELS: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")

    def __init__(self, reset_timeout_sec: float = 45.0) -> None:
        self.reset_timeout_sec = reset_timeout_sec
        self._last_level: HintLevel | None = None
        self._last_context_key: tuple[Any, ...] | None = None
        self._last_trigger_mono: float = 0.0

    def reset(self) -> None:
        self._last_level = None
        self._last_context_key = None
        self._last_trigger_mono = 0.0

    def next_level(
        self,
        context_key: tuple[Any, ...],
        now_mono: float | None = None,
    ) -> HintLevel:
        now = time.monotonic() if now_mono is None else now_mono
        timed_out = self._last_level is not None and (now - self._last_trigger_mono) > self.reset_timeout_sec
        context_changed = self._last_context_key is not None and context_key != self._last_context_key

        if self._last_level is None or timed_out or context_changed or self._last_level == "walkthrough":
            chosen: HintLevel = "direction"
        elif self._last_level == "direction":
            chosen = "approach"
        else:
            chosen = "walkthrough"

        self._last_level = chosen
        self._last_context_key = context_key
        self._last_trigger_mono = now
        return chosen


VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_LWIN = 0x5B
VK_RWIN = 0x5C


def hotkey_held(spec: str) -> bool:
    return _is_combo_down_win32(*parse_hotkey(spec))


def _is_combo_down_win32(mods: int, vk: int) -> bool:
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    if (user32.GetAsyncKeyState(vk) & 0x8000) == 0:
        return False
    return _modifiers_match(mods, user32)


def _modifiers_match(mods: int, user32: Any) -> bool:
    alt_down = (user32.GetAsyncKeyState(VK_MENU) & 0x8000) != 0
    ctrl_down = (user32.GetAsyncKeyState(VK_CONTROL) & 0x8000) != 0
    shift_down = (user32.GetAsyncKeyState(VK_SHIFT) & 0x8000) != 0
    win_down = ((user32.GetAsyncKeyState(VK_LWIN) & 0x8000) != 0) or (
        (user32.GetAsyncKeyState(VK_RWIN) & 0x8000) != 0
    )
    return (
        alt_down == bool(mods & MOD_ALT)
        and ctrl_down == bool(mods & MOD_CONTROL)
        and shift_down == bool(mods & MOD_SHIFT)
        and win_down == bool(mods & MOD_WIN)
    )


try:
    from PyQt6.QtCore import QAbstractNativeEventFilter as _QtNativeFilterBase
except ImportError:  # pragma: no cover - fallback when PyQt6 is absent
    class _QtNativeFilterBase:  # type: ignore[no-redef]
        pass


class Win32HotkeyManager(_QtNativeFilterBase):
    """Registers global Win32 hotkeys with GetAsyncKeyState fallback on conflict."""

    ACTION_IDS: dict[str, int] = {
        "progressive_guide": 0x4101,
        "voice_assistant": 0x4102,
        "fade_hint": 0x4103,
        "toggle_always_on": 0x4104,
        "toggle_collectibles": 0x4105,
    }

    def __init__(self, on_action: Callable[[str], None], hwnd: int | None = None, *, native_enabled: bool = True) -> None:
        super().__init__()
        self._on_action = on_action
        self.disabled_actions: set[str] = set()
        self._registered_ids: dict[int, str] = {}
        self._fallback_bindings: dict[str, tuple[int, int]] = {}
        self._fallback_pressed: dict[str, bool] = {}
        self._raw_window = hwnd
        self._native_enabled = native_enabled
        self._raw_registered = False
        self._raw_bindings: dict[tuple[int, int], str] = {}
        self._raw_pressed: dict[int, int] = {}
        self.bindings = HotkeyBindings()

    @property
    def has_fallback_bindings(self) -> bool:
        return bool(self._fallback_bindings or self._raw_bindings)

    def reload(self, bindings: HotkeyBindings, aliases: dict[str, str] | None = None) -> dict[str, str | None]:
        self.unregister_all()
        self.bindings = bindings
        results: dict[str, str | None] = {}
        if sys.platform != "win32" or not self._native_enabled:
            for action in self.ACTION_IDS:
                results[action] = "non_windows_platform" if sys.platform != "win32" else "native_hotkeys_disabled"
            return results

        user32 = ctypes.windll.user32
        entries = [(action, str(getattr(bindings, action)), hk_id) for action, hk_id in self.ACTION_IDS.items()]
        entries.extend((action, spec, None) for action, spec in (aliases or {}).items() if action in self.ACTION_IDS)
        parsed = []
        for action, spec, hk_id in entries:
            if action in self.disabled_actions:
                if hk_id is not None:
                    results[action] = "disabled"
                continue
            try:
                mods, vk = parse_hotkey(spec)
            except ValueError as exc:
                if hk_id is not None:
                    results[action] = str(exc)
                continue
            parsed.append((action, mods, vk, hk_id))
        if self._raw_window and any(VK_NUMPAD0 <= vk < VK_NUMPAD0 + 10 for _, _, vk, _ in parsed):
            device = _RawInputDevice(1, 6, 0x100, self._raw_window)
            self._raw_registered = bool(user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device)))
        alias_hk_id = 0x4201
        for action, mods, vk, hk_id in parsed:
            is_keypad = VK_NUMPAD0 <= vk < VK_NUMPAD0 + 10
            if self._raw_registered and (is_keypad or vk in _KEYPAD_NAV_KEYS):
                self._raw_bindings.setdefault((mods, vk), action)
                if hk_id is not None:
                    results[action] = "raw_input"
                continue
            if hk_id is None:
                if is_keypad:
                    if action not in self._fallback_bindings:
                        self._fallback_bindings[action] = (mods, vk)
                        self._fallback_pressed[action] = False
                else:
                    aid = alias_hk_id
                    alias_hk_id += 1
                    if bool(user32.RegisterHotKey(None, aid, mods | MOD_NOREPEAT, vk)):
                        self._registered_ids[aid] = action
                    else:
                        alias_key = f"{action}__alias_{aid}"
                        self._fallback_bindings[alias_key] = (mods, vk)
                        self._fallback_pressed[alias_key] = False
                continue
            ok = bool(user32.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk))
            if ok:
                self._registered_ids[hk_id] = action
                results[action] = None
            else:
                err = ctypes.GetLastError()
                self._fallback_bindings[action] = (mods, vk)
                self._fallback_pressed[action] = False
                results[action] = f"fallback_polling (RegisterHotKey winerr={err})"
        return results

    def unregister_all(self) -> None:
        if self._raw_registered:
            device = _RawInputDevice(1, 6, 0x01, None)
            ctypes.windll.user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device))
        self._raw_registered = False
        self._raw_bindings.clear()
        self._raw_pressed.clear()
        if sys.platform == "win32" and self._registered_ids:
            user32 = ctypes.windll.user32
            for hk_id in list(self._registered_ids):
                try:
                    user32.UnregisterHotKey(None, hk_id)
                except Exception:
                    pass
        self._registered_ids.clear()
        self._fallback_bindings.clear()
        self._fallback_pressed.clear()

    def poll_fallback_hotkeys(
        self,
        state_probe: Callable[[int, int], bool] | None = None,
    ) -> list[str]:
        # Recover a missed key-up without confusing keypad navigation keys with arrows.
        for key, vk in list(self._raw_pressed.items()):
            if not ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000:
                self._raw_pressed.pop(key, None)
        probe = state_probe or _is_combo_down_win32
        triggered: list[str] = []
        for action, (mods, vk) in list(self._fallback_bindings.items()):
            is_down = bool(probe(mods, vk))
            was_down = self._fallback_pressed.get(action, False)
            self._fallback_pressed[action] = is_down
            if is_down and not was_down:
                base_action = action.split("__alias_", 1)[0]
                triggered.append(base_action)
                self._on_action(base_action)
        return triggered

    def _on_raw_keyboard(self, scan_code: int, flags: int, virtual_key: int) -> None:
        key = _physical_key(scan_code, flags, virtual_key)
        if flags & 0x01:
            self._raw_pressed.pop(key, None)
            return
        if key in self._raw_pressed:
            return
        self._raw_pressed[key] = virtual_key
        user32 = ctypes.windll.user32
        for (mods, vk), action in self._raw_bindings.items():
            if vk == key and _modifiers_match(mods, user32):
                self._on_action(action)
                break

    def nativeEventFilter(self, event_type: Any, message: Any) -> tuple[bool, int]:
        if sys.platform != "win32" or not self._native_enabled or message is None:
            return False, 0
        try:
            ev_name = bytes(event_type)
            if ev_name not in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                return False, 0
            msg = wt.MSG.from_address(int(message))
            if msg.message == WM_INPUT and self._raw_registered:
                keyboard = _read_raw_keyboard(int(msg.lParam))
                if keyboard is not None:
                    self._on_raw_keyboard(keyboard.scan_code, keyboard.flags, keyboard.vk)
            elif msg.message == WM_HOTKEY:
                action = self._registered_ids.get(int(msg.wParam))
                if action is not None:
                    self._on_action(action)
                    return True, 0
        except Exception:
            pass
        return False, 0
