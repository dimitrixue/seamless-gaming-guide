"""Pure-Python HUD status chip normalization and safe CSS theme helpers.

Standard library only. Zero PyQt, desktop, or game-specific dependencies.
"""

from __future__ import annotations

import math
import re
from typing import Any, Iterable

STATIC_TONES: frozenset[str] = frozenset(
    {"normal", "muted", "accent", "warning", "danger", "safe"}
)
ALLOWED_CSS_THEME_KEYS: tuple[str, ...] = (
    "background",
    "surface",
    "border",
    "text_primary",
    "text_muted",
    "on_accent",
    "warning",
    "danger",
    "safe",
)
MAX_CHIPS = 5
MAX_CHIP_TEXT_LEN = 64
MAX_METER_SLOTS = 10
MAX_CSS_COLOR_LEN = 64
DEFAULT_FALLBACK_ACCENT = "#FA7924"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_WS_RE = re.compile(r"\s+")
_HEX3_RE = re.compile(r"^#([0-9a-fA-F]{3})$")
_HEX6_RE = re.compile(r"^#([0-9a-fA-F]{6})$")
_RGB_RE = re.compile(r"^rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)$")
_RGBA_STRICT_RE = re.compile(
    r"^rgba\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*((?:\d+(?:\.\d+)?|\.\d+))\s*\)$"
)


def _clean_dynamic_keys(dynamic_keys: Iterable[Any] | None) -> set[str]:
    if not dynamic_keys:
        return set()
    out: set[str] = set()
    for item in dynamic_keys:
        if isinstance(item, str):
            k = item.strip()
            if k:
                out.add(k)
    return out


def _clean_chip_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = _CTRL_RE.sub(" ", value)
    text = _WS_RE.sub(" ", text).strip()
    if not text:
        return None
    if len(text) > MAX_CHIP_TEXT_LEN:
        text = text[:MAX_CHIP_TEXT_LEN].strip()
    return text or None


def _is_valid_meter_glyph(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 1
        and value.isprintable()
        and not value.isspace()
    )


def _normalize_meter(raw_meter: Any) -> dict[str, Any] | None:
    if not isinstance(raw_meter, dict):
        return None
    value = raw_meter.get("value")
    max_val = raw_meter.get("max")
    filled = raw_meter.get("filled")
    empty = raw_meter.get("empty")
    if type(value) is not int or type(max_val) is not int:
        return None
    if not (1 <= max_val <= MAX_METER_SLOTS and 0 <= value <= max_val):
        return None
    if not _is_valid_meter_glyph(filled) or not _is_valid_meter_glyph(empty):
        return None
    return {
        "value": value,
        "max": max_val,
        "filled": filled,
        "empty": empty,
    }


def normalize_chips(
    raw: Any,
    dynamic_keys: Iterable[Any] | None = None,
) -> list[dict[str, Any]]:
    """Normalize up to 5 HUD status chips without mutating input."""
    if not isinstance(raw, list):
        return []
    dyn_set = _clean_dynamic_keys(dynamic_keys)
    result: list[dict[str, Any]] = []
    for entry in raw[:MAX_CHIPS]:
        if not isinstance(entry, dict):
            continue
        text = _clean_chip_text(entry.get("text"))
        if text is None:
            continue
        raw_tone = entry.get("tone")
        tone = "normal"
        if isinstance(raw_tone, str):
            cand = raw_tone.strip()
            if cand in STATIC_TONES or cand in dyn_set:
                tone = cand
        emphasis = entry.get("emphasis") is True
        pulse = entry.get("pulse") is True
        chip: dict[str, Any] = {
            "text": text,
            "tone": tone,
            "emphasis": emphasis,
            "pulse": pulse,
        }
        if "meter" in entry and entry["meter"] is not None:
            meter = _normalize_meter(entry["meter"])
            if meter is not None:
                chip["meter"] = meter
            else:
                # Invalid meter is dropped and cannot keep pulsing.
                chip["pulse"] = False
        result.append(chip)
    return result


def read_hud_status(
    options: Any,
    extensions: Any,
    dynamic_keys: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """Extract normalized line, chips, accent_key, and signal_key from extensions."""
    opts = options if isinstance(options, dict) else {}
    exts = extensions if isinstance(extensions, dict) else {}
    dyn_set = _clean_dynamic_keys(dynamic_keys)

    def _opt_str(key: str) -> str | None:
        val = opts.get(key)
        if isinstance(val, str):
            s = val.strip()
            return s or None
        return None

    line: str | None = None
    line_field = _opt_str("status_line_extension")
    if line_field:
        raw_line = exts.get(line_field)
        if isinstance(raw_line, str):
            cleaned = _WS_RE.sub(" ", _CTRL_RE.sub(" ", raw_line)).strip()
            line = cleaned or None

    chips: list[dict[str, Any]] = []
    chips_field = _opt_str("status_chips_extension")
    if chips_field:
        chips = normalize_chips(exts.get(chips_field), dyn_set)

    accent_key: str | None = None
    accent_field = _opt_str("accent_extension")
    if accent_field:
        raw_accent = exts.get(accent_field)
        if isinstance(raw_accent, str):
            cand = raw_accent.strip()
            if cand in dyn_set:
                accent_key = cand

    signal_key: str | None = None
    for chip in chips:
        if chip["emphasis"] and chip["tone"] not in STATIC_TONES and chip["tone"] in dyn_set:
            signal_key = chip["tone"]
            break
    if signal_key is None:
        signal_key = accent_key

    return {
        "line": line,
        "chips": chips,
        "accent_key": accent_key,
        "signal_key": signal_key,
    }


def safe_css_color(value: Any) -> str | None:
    """Strictly validate and re-serialize a CSS color string."""
    if not isinstance(value, str):
        return None
    if len(value) > MAX_CSS_COLOR_LEN:
        return None
    text = value.strip()
    if not text or len(text) > MAX_CSS_COLOR_LEN:
        return None

    m3 = _HEX3_RE.fullmatch(text)
    if m3:
        return f"#{m3.group(1).upper()}"
    m6 = _HEX6_RE.fullmatch(text)
    if m6:
        return f"#{m6.group(1).upper()}"

    mrgb = _RGB_RE.fullmatch(text)
    if mrgb:
        r, g, b = (int(mrgb.group(i)) for i in (1, 2, 3))
        if 0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255:
            return f"rgb({r}, {g}, {b})"
        return None

    mrgba = _RGBA_STRICT_RE.fullmatch(text)
    if mrgba:
        r, g, b = (int(mrgba.group(i)) for i in (1, 2, 3))
        alpha_str = mrgba.group(4)
        try:
            alpha = float(alpha_str)
        except ValueError:
            return None
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
            return None
        if not (math.isfinite(alpha) and 0.0 <= alpha <= 1.0):
            return None
        if alpha == 0.0:
            fmt_a = "0"
        elif alpha == 1.0:
            fmt_a = "1"
        else:
            fmt_a = f"{alpha:.4f}".rstrip("0").rstrip(".")
        return f"rgba({r}, {g}, {b}, {fmt_a})"

    return None


def safe_dynamic_css_map(palette: Any) -> dict[str, str]:
    """Return validated dynamic_accents CSS color mapping."""
    if not isinstance(palette, dict):
        return {}
    raw_dyn = palette.get("dynamic_accents")
    if not isinstance(raw_dyn, dict):
        return {}
    out: dict[str, str] = {}
    for key, val in raw_dyn.items():
        if not isinstance(key, str):
            continue
        k = key.strip()
        if not k or k in STATIC_TONES:
            continue
        css = safe_css_color(val)
        if css is not None:
            out[k] = css
    return out


def build_css_theme(
    palette: Any,
    status: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build sanitized CSS theme tokens for the desktop companion."""
    pal = palette if isinstance(palette, dict) else {}
    dyn_map = safe_dynamic_css_map(pal)
    base_accent = safe_css_color(pal.get("accent")) or DEFAULT_FALLBACK_ACCENT

    st = status if isinstance(status, dict) else {}
    accent_key = st.get("accent_key")
    signal_key = st.get("signal_key")
    accent = (
        dyn_map[accent_key]
        if isinstance(accent_key, str) and accent_key in dyn_map
        else base_accent
    )
    signal = (
        dyn_map[signal_key]
        if isinstance(signal_key, str) and signal_key in dyn_map
        else accent
    )

    out: dict[str, str] = {
        "accent": accent,
        "signal": signal,
    }
    for key in ALLOWED_CSS_THEME_KEYS:
        css = safe_css_color(pal.get(key))
        if css is not None:
            out[key] = css
    return out


def serialize_chips_for_web(
    chips: list[dict[str, Any]],
    dyn_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Resolve dynamic tones to safe CSS colors without leaking dynamic key names."""
    out: list[dict[str, Any]] = []
    for chip in chips:
        tone = chip.get("tone", "normal")
        item: dict[str, Any] = {
            "text": chip["text"],
            "tone": tone if tone in STATIC_TONES else "accent",
            "emphasis": bool(chip.get("emphasis") is True),
            "pulse": bool(chip.get("pulse") is True),
        }
        if tone not in STATIC_TONES and tone in dyn_map:
            item["color"] = dyn_map[tone]
        if "meter" in chip:
            item["meter"] = dict(chip["meter"])
        out.append(item)
    return out
