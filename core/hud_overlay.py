from __future__ import annotations
import argparse
import asyncio
import ctypes
import html
import math
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import aiohttp
from jsonschema import ValidationError as JsonSchemaValidationError
from PyQt6.QtCore import (
    QEasingCurve, QAbstractAnimation,
    QLockFile,
    QObject,
    QPoint,
    QRect, QRectF, QSize,
    Qt,
    QTimer,
    QPropertyAnimation,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QLinearGradient,
    QAction,
    QActionGroup,
    QColor,
    QFont, QFontMetrics,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QKeySequenceEdit,
    QInputDialog,
    QMessageBox,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QPushButton,
    QRadioButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from core.runtime_paths import ROOT
from core.adapter_base import discover_manifests
from core.hotkeys import (
    DEFAULT_HOTKEYS_PATH,
    HotkeyBindings,
    ProgressiveTriggerState,
    Win32HotkeyManager,
    load_hotkey_bindings,
    hotkey_held,
    parse_hotkey,
    save_hotkey_bindings,
)
from core.http_client import client_session
from core.hud_status import normalize_chips, read_hud_status
from core.advisory import build_local_advisory, load_hook
from core.voice import VoiceSettings
from core.voice_audio import VoiceAudio, recognizer
from core.interfaces import DEFAULT_PROGRESSIVE_QUESTION, HintLevel, LocalAdvisory as FrameLocalAdvisory, guide_scope, safe_print
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint, TelemetryFrame, validate_telemetry_dict
from core.waypoint_picker import WaypointPicker, request_waypoint, write_waypoint_coords
from core.poi_matcher import (
    CollectibleNavSnapshot,
    SpatialAnchor,
    bearing_to_arrow,
    bearing_to_direction_label,
    build_collectible_navigation,
    build_supply_navigation,
    format_compact_nav_tag,
    render_inline_spatial_text,
    resolve_anchor_state,
    resolve_zone_display_name,
    completed_item_ids,
    zones_match,
)
from core.screen_capture import find_game_window_rect

TIERS: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
_INCLUDE_HUD_IN_CAPTURE: bool = False
_HUD_UNSET = object()


DEFAULT_THEME_DICT: dict[str, Any] = {
    "theme_id": "default_tactical",
    "display_name": "默认战术 HUD",
    "palette": {
        "background": "rgba(16, 18, 24, 0.86)",
        "surface": "rgba(26, 30, 38, 0.94)",
        "border": "#4B5565",
        "text_primary": "#F1F3F6",
        "text_muted": "#9AA4B2",
        "accent": "#4FA8FF",
        "warning": "#F0AD4E",
        "danger": "#E05252",
        "safe": "#4FB382",
    },
    "typography": {
        "font_family": "\"Microsoft YaHei UI\", \"PingFang SC\", sans-serif",
        "mono_font": "\"Cascadia Mono\", Consolas, monospace",
        "title_letter_spacing": "0.04em",
    },
    "overlay": {
        "corner_radius_px": 4,
        "border_width_px": 1,
        "scanline_opacity": 0.0,
        "preferred_anchor": "top_right",
    },
}

_RGBA_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
    re.IGNORECASE,
)


def _try_parse_css_color(value: Any) -> QColor | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    match = _RGBA_RE.fullmatch(text)
    if match:
        r = max(0, min(255, int(match.group(1))))
        g = max(0, min(255, int(match.group(2))))
        b = max(0, min(255, int(match.group(3))))
        alpha_raw = match.group(4)
        if alpha_raw is None:
            a = 255
        else:
            af = float(alpha_raw)
            a = int(round(af * 255)) if af <= 1.0 else max(0, min(255, int(round(af))))
        return QColor(r, g, b, a)
    color = QColor(text)
    return color if color.isValid() else None


def parse_css_color(value: str | None, fallback: str = "#FFFFFF") -> QColor:
    parsed = _try_parse_css_color(value)
    return parsed if parsed is not None else QColor(fallback)


def _parse_int_range(value: Any, default: int, lo: int, hi: int) -> int:
    if type(value) is not int:
        return default
    if value < lo or value > hi:
        return default
    return value


def _lerp_color(c1: QColor, c2: QColor, t: float) -> QColor:
    u = max(0.0, min(1.0, float(t)))
    return QColor(
        int(round(c1.red() + (c2.red() - c1.red()) * u)),
        int(round(c1.green() + (c2.green() - c1.green()) * u)),
        int(round(c1.blue() + (c2.blue() - c1.blue()) * u)),
        int(round(c1.alpha() + (c2.alpha() - c1.alpha()) * u)),
    )


def _pick_primary_font(css_stack: str | None, default_name: str = "Microsoft YaHei UI") -> str:
    if not css_stack:
        return default_name
    for part in css_stack.split(","):
        cleaned = part.strip().strip('"').strip("'")
        if cleaned and cleaned.lower() not in ("sans-serif", "serif", "monospace"):
            return cleaned
    return default_name


class ThemeSpec:
    def __init__(self, raw: dict[str, Any] | None = None) -> None:
        merged = dict(DEFAULT_THEME_DICT)
        if raw:
            merged.update(raw)
        pal = dict(DEFAULT_THEME_DICT["palette"])
        pal.update((raw or {}).get("palette") or {})
        typo = dict(DEFAULT_THEME_DICT["typography"])
        typo.update((raw or {}).get("typography") or {})
        ov = dict(DEFAULT_THEME_DICT["overlay"])
        ov.update((raw or {}).get("overlay") or {})

        self.meta_pt = int(typo.get("meta_pt", 8))
        self.badge_radius = _parse_int_range(ov.get("badge_radius_px"), 3, 0, 24)
        self.title_pt = int(typo.get("title_pt", 13))
        self.body_pt = int(typo.get("body_pt", 11))
        self.enter_ms = max(0, int(ov.get("enter_ms", 160)))
        self.fade_ms = max(0, int(ov.get("fade_ms", 320)))
        self.highlight_stop = max(0.05, min(.95, float(ov.get("highlight_stop", .4))))
        self.theme_id = str(merged.get("theme_id") or "default_tactical")
        self.display_name = str(merged.get("display_name") or "默认战术 HUD")
        self.background = parse_css_color(pal.get("background"), "#101218")
        self.surface = parse_css_color(pal.get("surface"), "#1A1E26")
        self.border = parse_css_color(pal.get("border"), "#4B5565")
        self.text_primary = parse_css_color(pal.get("text_primary"), "#F1F3F6")
        self.text_muted = parse_css_color(pal.get("text_muted"), "#9AA4B2")
        self.accent = parse_css_color(pal.get("accent"), "#4FA8FF")
        self.warning = parse_css_color(pal.get("warning"), "#F0AD4E")
        self.danger = parse_css_color(pal.get("danger"), "#E05252")
        self.safe = parse_css_color(pal.get("safe"), "#4FB382")
        self._base_accent = QColor(self.accent)
        self.signal_color = QColor(self.accent)
        raw_dyn = pal.get("dynamic_accents")
        self.dynamic_accents: dict[str, QColor] = {}
        if isinstance(raw_dyn, dict):
            for k, v in raw_dyn.items():
                if isinstance(k, str) and isinstance(v, str) and k.strip():
                    self.dynamic_accents[k.strip()] = parse_css_color(v, self.accent.name())
        self.style_preset = str(ov.get("style_preset") or "default")
        self.flat_panel: bool = ov.get("flat_panel") is True
        self.left_rail_px: int = _parse_int_range(ov.get("left_rail_px"), 0, 0, 8)
        self.top_accent_bar_px: int = _parse_int_range(ov.get("top_accent_bar_px"), 2, 0, 8)
        self.nav_radius_px: int = _parse_int_range(ov.get("nav_radius_px"), 2, 0, 24)
        self.accent_transition_ms: int = _parse_int_range(ov.get("accent_transition_ms"), 0, 0, 600)

        sel_bg = _try_parse_css_color(pal.get("selection_bg"))
        sel_fg = _try_parse_css_color(pal.get("selection_fg"))
        self.has_selection_pair: bool = sel_bg is not None and sel_fg is not None
        self.selection_bg: QColor | None = sel_bg if self.has_selection_pair else None
        self.selection_fg: QColor | None = sel_fg if self.has_selection_pair else None

        nav_bg = _try_parse_css_color(pal.get("nav_background"))
        self.nav_background: QColor = nav_bg if nav_bg is not None else QColor(0, 0, 0, 72)
        nav_border = _try_parse_css_color(pal.get("nav_border"))
        self.nav_border: QColor = nav_border if nav_border is not None else QColor(255, 255, 255, 22)

        self.key_opacity: float = max(0., min(1., float(ov.get("key_opacity", .12))))
        self.key_fill = QColor(self.accent)
        self.key_fill.setAlphaF(self.key_opacity)
        self.on_accent = parse_css_color(pal.get("on_accent"), self.background.name())
        self.font_family = _pick_primary_font(typo.get("font_family"), "Microsoft YaHei UI")
        self.families = [name for part in (typo.get("font_family") or "").split(",")
                         if (name := _pick_primary_font(part, ""))] or [self.font_family]
        self.mono_font = _pick_primary_font(typo.get("mono_font"), "Cascadia Mono")
        raw_ls = str(typo.get("title_letter_spacing") or "").strip().lower()
        self.title_letter_spacing_em = 0.0
        if raw_ls.endswith("em"):
            try:
                self.title_letter_spacing_em = max(0.0, min(0.25, float(raw_ls[:-2])))
            except ValueError:
                pass
        self.corner_radius_px = max(0, int(ov.get("corner_radius_px") or 0))
        self.border_width_px = max(1, int(ov.get("border_width_px") or 1))
        self.margin_top_px = max(6, min(220, int(ov.get("margin_top_px") or 16)))
        self.collectibles_margin_top_px = _parse_int_range(ov.get("collectibles_margin_top_px"), 16, 6, 220)
        self.margin_side_px = max(6, min(64, int(ov.get("margin_side_px") or 16)))
        self.scanline_opacity = max(0.0, min(0.35, float(ov.get("scanline_opacity") or 0.0)))
        anchor = str(ov.get("preferred_anchor") or "top_right")
        self.preferred_anchor = anchor if anchor in ("top_left", "top_right", "bottom_left", "bottom_right") else "top_right"

    def font(self, size, weight=QFont.Weight.Normal):
        font = QFont(self.font_family, size, weight)
        font.setFamilies(self.families)
        return font

    def resolve_accent(self, key: str | None) -> QColor:
        if key and key in self.dynamic_accents:
            return QColor(self.dynamic_accents[key])
        return QColor(self._base_accent)

    def recompute_key_fill(self, accent: QColor | None = None) -> None:
        color = QColor(accent if accent is not None else self.accent)
        color.setAlphaF(self.key_opacity)
        self.key_fill = color

    def update_key_fill(self, accent: QColor | None = None) -> None:
        self.recompute_key_fill(accent)

    def badge_colors(self) -> tuple[QColor, QColor]:
        if self.has_selection_pair and self.selection_bg is not None and self.selection_fg is not None:
            return self.selection_bg, self.selection_fg
        return self.accent, self.on_accent

    def snapshot_for_picker(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "background": f"rgba({self.background.red()}, {self.background.green()}, {self.background.blue()}, {self.background.alpha() / 255:.3f})",
            "surface": f"rgba({self.surface.red()}, {self.surface.green()}, {self.surface.blue()}, {self.surface.alpha() / 255:.3f})",
            "border": f"rgba({self.border.red()}, {self.border.green()}, {self.border.blue()}, {self.border.alpha() / 255:.3f})",
            "text_primary": self.text_primary.name(),
            "text_muted": self.text_muted.name(),
            "accent": self.accent.name(),
            "warning": self.warning.name(),
            "flat_panel": self.flat_panel,
            "badge_radius_px": self.badge_radius,
            "corner_radius_px": self.corner_radius_px,
            "font_family": self.font_family,
            "mono_font": self.mono_font,
        }
        if self.has_selection_pair and self.selection_bg is not None and self.selection_fg is not None:
            out["selection_bg"] = self.selection_bg.name()
            out["selection_fg"] = self.selection_fg.name()
        return out


def _set_win32_clickthrough(hwnd: int, include_in_capture: bool = False) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        GWL_EXSTYLE = -20
        WS_EX_TOPMOST = 0x00000008
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        WS_EX_LAYERED = 0x00080000
        WS_EX_NOACTIVATE = 0x08000000
        is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
        get_fn = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
        set_fn = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
        ex_style = get_fn(hwnd, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        set_fn(hwnd, GWL_EXSTYLE, ex_style)
        try:
            WDA_EXCLUDEFROMCAPTURE = 0x00000011
            user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.c_uint(0 if include_in_capture else WDA_EXCLUDEFROMCAPTURE))
        except Exception:
            pass
    except Exception:
        pass


def _restore_game_focus(game_id: str | None) -> None:
    if sys.platform != "win32" or not game_id:
        return
    try:
        win = find_game_window_rect(game_id)
        if win is not None:
            ctypes.windll.user32.SetForegroundWindow(win.hwnd)
    except Exception:
        pass


def _build_tray_icon(accent: QColor | None = None) -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    ring_color = accent or QColor("#D49B38")
    painter.setBrush(QColor(18, 20, 26, 235))
    painter.setPen(QPen(ring_color, 4))
    painter.drawEllipse(6, 6, 52, 52)
    painter.setBrush(ring_color)
    painter.setPen(Qt.PenStyle.NoPen)
    # Compass arrow pointing NE
    from PyQt6.QtGui import QPolygon

    poly = QPolygon([QPoint(32, 13), QPoint(43, 45), QPoint(32, 37), QPoint(21, 45)])
    painter.drawPolygon(poly)
    painter.end()
    return QIcon(pm)


class _KeyBar(QWidget):
    """Wrap whole shortcut/action pairs when a narrow window or long binding needs it."""

    def set_keys(self, theme, pairs):
        self.theme = theme
        self.key_font = QFont(theme.mono_font, theme.meta_pt, QFont.Weight.DemiBold)
        self.setFont(theme.font(theme.meta_pt))
        fm = QFontMetrics(self.key_font)
        self.row_height = max(fm.height(), self.fontMetrics().height()) + 8
        self.keys = [(key, text, fm.horizontalAdvance(key) + 12, self.fontMetrics().horizontalAdvance(text))
                     for key, text in pairs]
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        policy.setVerticalPolicy(policy.Policy.Preferred)
        self.setSizePolicy(policy)
        self.setAccessibleName(" · ".join(f"{key} {text}" for key, text in pairs))
        self.updateGeometry()
        self.update()

    def hasHeightForWidth(self):
        return True

    def sizeHint(self):
        return QSize(200, self.row_height)

    def heightForWidth(self, width):
        return self._layout(width)

    def _layout(self, width, p=None):
        x = y = 0
        for key, text, kw, tw in self.keys:
            needed = kw + tw + 5
            if x and x + needed > width:
                x = 0
                y += self.row_height + 4
            if p:
                rect = QRectF(x + .5, y + .5, kw - 1, self.row_height - 1)
                p.setBrush(self.theme.key_fill)
                p.setPen(QPen(self.theme.border, 1))
                p.drawRoundedRect(rect, self.theme.badge_radius, self.theme.badge_radius)
                p.setFont(self.key_font)
                p.setPen(self.theme.text_primary)
                p.drawText(rect, Qt.AlignmentFlag.AlignCenter, key)
                p.setFont(self.font())
                p.setPen(self.theme.text_muted)
                p.drawText(QRectF(x + kw + 5, y, tw + 1, self.row_height), Qt.AlignmentFlag.AlignCenter, text)
            x += needed + 11
        return y + self.row_height

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._layout(self.width(), p)
        p.end()


class _StatusChips(QWidget):
    """Single-row painted status chips with soft localized meter pulsing."""

    _PULSE_PERIOD_SEC = 1.4
    _PULSE_MIN = 0.65
    _CHIP_GAP = 4
    _PAD_X = 5

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = ThemeSpec()
        self._chips: list[dict[str, Any]] = []
        self._pulse_phase_start: float = time.monotonic()
        self._pulse_factor: float = 1.0
        self._chip_font = self._theme.font(self._theme.meta_pt, QFont.Weight.DemiBold)
        self._meter_font = QFont(self._theme.mono_font, self._theme.meta_pt, QFont.Weight.Bold)
        self._row_height = self._calc_row_height()
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(self._row_height)
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(50)
        self._pulse_timer.timeout.connect(self._tick_pulse)
        self.setVisible(False)

    def _calc_row_height(self) -> int:
        fm_c = QFontMetrics(self._chip_font)
        fm_m = QFontMetrics(self._meter_font)
        return max(18, min(34, max(fm_c.height(), fm_m.height()) + 6))

    def set_theme(self, theme: ThemeSpec) -> None:
        self._theme = theme
        self._chip_font = theme.font(theme.meta_pt, QFont.Weight.DemiBold)
        self._meter_font = QFont(theme.mono_font, theme.meta_pt, QFont.Weight.Bold)
        new_h = self._calc_row_height()
        if new_h != self._row_height:
            self._row_height = new_h
            self.setFixedHeight(new_h)
            self.updateGeometry()
        self.update()

    def set_chips(self, chips: list[dict[str, Any]] | None) -> bool:
        new_chips = [dict(c) for c in (chips or []) if isinstance(c, dict) and c.get("text")]
        if new_chips == self._chips:
            self._sync_pulse_timer()
            return False
        had_pulse = self._has_pulsing_chip(self._chips)
        self._chips = new_chips
        self.setAccessibleName(" · ".join(str(c["text"]) for c in new_chips))
        now_has_pulse = self._has_pulsing_chip(new_chips)
        if now_has_pulse and not had_pulse:
            self._pulse_phase_start = time.monotonic()
            self._pulse_factor = 1.0
        elif not now_has_pulse:
            self._pulse_factor = 1.0
        self._sync_pulse_timer()
        self.updateGeometry()
        self.update()
        return True

    def clear(self) -> None:
        self._chips = []
        self._pulse_factor = 1.0
        self._pulse_timer.stop()
        self.setAccessibleName("")
        self.setVisible(False)
        self.update()

    def has_chips(self) -> bool:
        return bool(self._chips)

    def _has_pulsing_chip(self, chips: list[dict[str, Any]]) -> bool:
        return any(c.get("pulse") is True for c in chips)

    def _sync_pulse_timer(self) -> None:
        should_run = bool(self.isVisible() and self._has_pulsing_chip(self._chips))
        if should_run:
            if not self._pulse_timer.isActive():
                self._pulse_phase_start = time.monotonic()
                self._pulse_timer.start()
        else:
            if self._pulse_timer.isActive():
                self._pulse_timer.stop()
            self._pulse_factor = 1.0

    def _tick_pulse(self) -> None:
        if not self.isVisible() or not self._has_pulsing_chip(self._chips):
            self._pulse_timer.stop()
            self._pulse_factor = 1.0
            return
        elapsed = time.monotonic() - self._pulse_phase_start
        wave = 0.5 + 0.5 * math.cos(2.0 * math.pi * elapsed / self._PULSE_PERIOD_SEC)
        self._pulse_factor = self._PULSE_MIN + (1.0 - self._PULSE_MIN) * wave
        self.update()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._sync_pulse_timer()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        self._pulse_timer.stop()
        self._pulse_factor = 1.0

    def _chip_display_text(self, chip: dict[str, Any], fm_meter: QFontMetrics) -> tuple[str, bool]:
        meter = chip.get("meter")
        if isinstance(meter, dict):
            filled = str(meter.get("filled") or "")
            empty = str(meter.get("empty") or "")
            val = meter.get("value")
            mx = meter.get("max")
            if (
                type(val) is int
                and type(mx) is int
                and 1 <= mx <= 10
                and 0 <= val <= mx
                and len(filled) == 1
                and len(empty) == 1
            ):
                glyphs = filled * val + empty * (mx - val)
                if fm_meter.inFont(filled) and fm_meter.inFont(empty):
                    return glyphs, True
        return str(chip.get("text") or ""), False

    def _resolve_colors(self, chip: dict[str, Any]) -> tuple[QColor, QColor, QColor]:
        t = self._theme
        tone = str(chip.get("tone") or "normal")
        emphasis = chip.get("emphasis") is True
        if tone == "danger":
            base = QColor(t.danger)
        elif tone == "warning":
            base = QColor(t.warning)
        elif tone == "safe":
            base = QColor(t.safe)
        elif tone == "accent":
            base = QColor(t.accent)
        elif tone == "muted":
            base = QColor(t.text_muted)
        elif tone in t.dynamic_accents:
            base = QColor(t.dynamic_accents[tone])
        else:
            base = QColor(t.text_primary)

        if emphasis:
            bg = QColor(base)
            fg = QColor(t.on_accent)
            border = QColor(base)
            return bg, fg, border

        if tone == "muted":
            bg = QColor(255, 255, 255, 10)
            border = QColor(255, 255, 255, 28)
            fg = QColor(t.text_muted)
        elif tone == "normal":
            bg = QColor(255, 255, 255, 16)
            border = QColor(255, 255, 255, 38)
            fg = QColor(t.text_primary)
        else:
            bg = QColor(base)
            bg.setAlpha(36)
            border = QColor(base)
            border.setAlpha(120)
            fg = QColor(base)
        return bg, fg, border

    def _layout_chips(self, avail_w: int) -> list[tuple[dict[str, Any], str, bool, int]]:
        if not self._chips or avail_w <= 0:
            return []
        fm_c = QFontMetrics(self._chip_font)
        fm_m = QFontMetrics(self._meter_font)

        entries: list[dict[str, Any]] = []
        for idx, chip in enumerate(self._chips):
            display, is_meter = self._chip_display_text(chip, fm_m)
            fm = fm_m if is_meter else fm_c
            nat_w = fm.horizontalAdvance(display) + self._PAD_X * 2
            is_fixed = bool(chip.get("emphasis") or is_meter)
            is_muted = chip.get("tone") == "muted" and not is_fixed
            entries.append({
                "idx": idx,
                "chip": chip,
                "display": display,
                "is_meter": is_meter,
                "fm": fm,
                "nat_w": nat_w,
                "cur_w": nat_w,
                "fixed": is_fixed,
                "muted": is_muted,
                "visible": True,
            })

        def total_w() -> int:
            vis = [e for e in entries if e["visible"]]
            if not vis:
                return 0
            return sum(e["cur_w"] for e in vis) + self._CHIP_GAP * (len(vis) - 1)

        if total_w() > avail_w:
            flex = [e for e in entries if e["visible"] and not e["fixed"]]
            flex.sort(key=lambda e: -e["cur_w"])
            min_flex_w = 42
            for e in flex:
                overflow = total_w() - avail_w
                if overflow <= 0:
                    break
                can_cut = max(0, e["cur_w"] - min_flex_w)
                cut = min(overflow, can_cut)
                e["cur_w"] -= cut
                if cut > 0:
                    text_avail = max(12, e["cur_w"] - self._PAD_X * 2)
                    e["display"] = e["fm"].elidedText(e["display"], Qt.TextElideMode.ElideRight, text_avail)

        if total_w() > avail_w:
            for e in entries:
                if total_w() <= avail_w:
                    break
                if e["visible"] and e["muted"]:
                    e["visible"] = False

        if total_w() > avail_w:
            for e in reversed(entries):
                if total_w() <= avail_w:
                    break
                if e["visible"] and not e["fixed"]:
                    e["visible"] = False

        if total_w() > avail_w:
            for e in reversed(entries):
                if total_w() <= avail_w:
                    break
                overflow = total_w() - avail_w
                e["cur_w"] = max(20, e["cur_w"] - overflow)
                text_avail = max(8, e["cur_w"] - self._PAD_X * 2)
                e["display"] = e["fm"].elidedText(e["display"], Qt.TextElideMode.ElideRight, text_avail)

        return [(e["chip"], e["display"], e["is_meter"], e["cur_w"]) for e in entries if e["visible"]]

    def sizeHint(self) -> QSize:
        items = self._layout_chips(420)
        w = sum(x[3] for x in items) + self._CHIP_GAP * max(0, len(items) - 1) if items else 80
        return QSize(max(60, w), self._row_height)

    def paintEvent(self, _event: Any) -> None:
        if not self._chips:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, self._theme.badge_radius > 0)
        layout = self._layout_chips(self.width())
        x = 0
        h = self._row_height - 2
        y = 1
        r = float(self._theme.badge_radius)
        for chip, display, is_meter, w in layout:
            bg, fg, border = self._resolve_colors(chip)
            if chip.get("pulse") is True:
                factor = self._pulse_factor
                bg.setAlpha(int(round(bg.alpha() * factor)))
                border.setAlpha(int(round(border.alpha() * factor)))
                fg.setAlpha(int(round(fg.alpha() * factor)))
            rect = QRectF(x + 0.5, y + 0.5, max(1.0, w - 1.0), max(1.0, h - 1.0))
            painter.setBrush(bg)
            painter.setPen(QPen(border, 1))
            if r > 0:
                painter.drawRoundedRect(rect, r, r)
            else:
                painter.drawRect(rect)
            painter.setFont(self._meter_font if is_meter else self._chip_font)
            painter.setPen(fg)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, display)
            x += w + self._CHIP_GAP
        painter.end()


class CompassArrowWidget(QWidget):
    """Rotating directional bearing widget styled with the active game theme."""

    def __init__(self, parent: QWidget | None = None, *, size: int = 46) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._bearing_deg: float | None = None
        self._accent_override: QColor | None = None
        self._accent = QColor("#D49B38")
        self._border = QColor("#594A32")
        self._text = QColor("#ECE6DA")

    def set_accent_override(self, color: QColor | None) -> None:
        self._accent_override = color
        self.update()

    def set_theme(self, theme: ThemeSpec, accent_key: str | None = None) -> None:
        self._accent = theme.resolve_accent(accent_key) if accent_key else theme.accent
        self._border = theme.border
        self._text = theme.text_primary
        self.update()

    def set_bearing(self, bearing_deg: float | None) -> None:
        self._bearing_deg = bearing_deg
        self.setVisible(bearing_deg is not None)
        self.update()

    def paintEvent(self, _event: Any) -> None:
        if self._bearing_deg is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        radius = 19.0

        ring_pen = QPen(self._border, 1.5)
        painter.setPen(ring_pen)
        painter.setBrush(QColor(0, 0, 0, 70))
        painter.drawEllipse(QPoint(int(cx), int(cy)), int(radius), int(radius))

        # Subtle forward tick at top
        painter.setPen(QPen(self._text, 1.2))
        painter.drawLine(int(cx), int(cy - radius), int(cx), int(cy - radius + 4))

        # Arrow rotated by bearing_deg (0=up, +90=right, -90=left)
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self._bearing_deg)
        from PyQt6.QtCore import QPointF
        from PyQt6.QtGui import QPolygonF

        arrow = QPolygonF(
            [
                QPointF(0.0, -13.5),
                QPointF(7.5, 10.0),
                QPointF(0.0, 5.0),
                QPointF(-7.5, 10.0),
            ]
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._accent_override or self._accent)
        painter.drawPolygon(arrow)
        painter.restore()
        painter.end()


class _OverlayWindow(QWidget):
    include_in_capture = False
    """Shared transparent chrome and game-window tracking for both panels."""

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(None)
        self.games_dir = games_dir
        self._theme = ThemeSpec()
        self._current_game_id: str | None = None
        self._dynamic_accent_key: str | None = None
        self._bindings = load_hotkey_bindings()

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._track_timer = QTimer(self)
        self._track_timer.setInterval(250)
        self._track_timer.timeout.connect(self._track_game_window)

        self._accent_target_key: str | None = None
        self._signal_target_key: str | None = None
        self._accent_target_color: QColor = QColor(self._theme.accent)
        self._signal_target_color: QColor = QColor(self._theme.signal_color)
        self._accent_start_color: QColor = QColor(self._theme.accent)
        self._signal_start_color: QColor = QColor(self._theme.signal_color)
        self._display_accent: QColor = QColor(self._theme.accent)
        self._display_signal: QColor = QColor(self._theme.signal_color)
        self._color_anim = QVariantAnimation(self)
        self._color_anim.setStartValue(0.0)
        self._color_anim.setEndValue(1.0)
        self._color_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._color_anim.valueChanged.connect(self._on_color_anim_value)
        self._color_anim.finished.connect(self._on_color_anim_finished)

    def _reset_color_transition(self) -> None:
        if self._color_anim.state() != QAbstractAnimation.State.Stopped:
            self._color_anim.stop()
        self._accent_target_key = None
        self._signal_target_key = None
        base = QColor(self._theme._base_accent)
        self._accent_target_color = QColor(base)
        self._signal_target_color = QColor(base)
        self._accent_start_color = QColor(base)
        self._signal_start_color = QColor(base)
        self._display_accent = QColor(base)
        self._display_signal = QColor(base)
        self._theme.accent = QColor(base)
        self._theme.signal_color = QColor(base)
        self._theme.update_key_fill(base)

    def _on_color_anim_value(self, value: Any) -> None:
        t = float(value)
        self._display_accent = _lerp_color(self._accent_start_color, self._accent_target_color, t)
        self._display_signal = _lerp_color(self._signal_start_color, self._signal_target_color, t)
        self._theme.accent = QColor(self._display_accent)
        self._theme.signal_color = QColor(self._display_signal)
        self._theme.update_key_fill(self._display_accent)
        self._apply_live_colors(finished=False)

    def _on_color_anim_finished(self) -> None:
        self._display_accent = QColor(self._accent_target_color)
        self._display_signal = QColor(self._signal_target_color)
        self._theme.accent = QColor(self._display_accent)
        self._theme.signal_color = QColor(self._display_signal)
        self._theme.update_key_fill(self._display_accent)
        self._apply_live_colors(finished=True)

    def _apply_live_colors(self, *, finished: bool = False) -> None:
        self.update()

    def set_accent_colors(self, accent_key: str | None, signal_key: str | None = None) -> None:
        cleaned_accent = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        cleaned_signal = signal_key.strip() if isinstance(signal_key, str) and signal_key.strip() else None
        target_accent = QColor(self._theme.resolve_accent(cleaned_accent))
        target_signal = (
            QColor(self._theme.resolve_accent(cleaned_signal))
            if cleaned_signal and cleaned_signal in self._theme.dynamic_accents
            else QColor(target_accent)
        )
        self._accent_target_key = cleaned_accent
        self._signal_target_key = cleaned_signal
        self._dynamic_accent_key = cleaned_accent
        same_target = (
            target_accent.rgba() == self._accent_target_color.rgba()
            and target_signal.rgba() == self._signal_target_color.rgba()
        )
        self._accent_target_color = target_accent
        self._signal_target_color = target_signal

        if same_target and (
            self._color_anim.state() == QAbstractAnimation.State.Running
            or (
                self._display_accent.rgba() == target_accent.rgba()
                and self._display_signal.rgba() == target_signal.rgba()
            )
        ):
            return

        duration = self._theme.accent_transition_ms
        if duration <= 0 or not self.isVisible():
            if self._color_anim.state() != QAbstractAnimation.State.Stopped:
                self._color_anim.stop()
            self._on_color_anim_finished()
            return

        self._accent_start_color = QColor(self._display_accent)
        self._signal_start_color = QColor(self._display_signal)
        if self._color_anim.state() != QAbstractAnimation.State.Stopped:
            self._color_anim.stop()
        self._color_anim.setDuration(duration)
        self._color_anim.setStartValue(0.0)
        self._color_anim.setEndValue(1.0)
        self._color_anim.start()

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        self._bindings = bindings
        self._refresh_footer_text()

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _set_win32_clickthrough(int(self.winId()), self.include_in_capture)
        if not self._track_timer.isActive():
            self._track_timer.start()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        self._track_timer.stop()
        if self._color_anim.state() != QAbstractAnimation.State.Stopped:
            self._color_anim.stop()
            self._on_color_anim_finished()

    def _track_game_window(self) -> None:
        if self.isVisible():
            self.reposition_to_target()

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        bw = t.border_width_px
        rect = self.rect().adjusted(bw, bw, -bw, -bw)
        radius = float(t.corner_radius_px)

        if t.flat_panel:
            painter.setBrush(t.background)
        else:
            fill = QLinearGradient(0, rect.top(), 0, rect.bottom())
            fill.setColorAt(0, t.surface.lighter(116))
            fill.setColorAt(t.highlight_stop, t.surface)
            fill.setColorAt(1, t.background)
            painter.setBrush(fill)
        painter.setPen(QPen(t.border, bw))
        painter.drawRoundedRect(rect, radius, radius)

        if t.top_accent_bar_px > 0:
            painter.setPen(Qt.PenStyle.NoPen)
            glint = QLinearGradient(rect.left(), 0, rect.right(), 0)
            glint.setColorAt(0, t.accent)
            glint.setColorAt(1, Qt.GlobalColor.transparent)
            painter.setBrush(glint)
            inset = max(1, int(radius))
            painter.drawRect(
                rect.left() + inset,
                rect.top() + 1,
                max(1, rect.width() - 2 * inset),
                t.top_accent_bar_px,
            )

        if t.left_rail_px > 0:
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(t.signal_color)
            half_bw = int(math.ceil(bw / 2.0))
            rail_x = rect.left() + half_bw
            rail_y = rect.top() + half_bw
            rail_h = max(1, rect.height() - bw)
            painter.drawRect(rail_x, rail_y, t.left_rail_px, rail_h)
            painter.restore()

        if t.scanline_opacity > 0:
            line_color = QColor(255, 255, 255, int(round(t.scanline_opacity * 120)))
            painter.setPen(line_color)
            for y in range(rect.top() + 4, rect.bottom() - 8, 4):
                painter.drawLine(rect.left() + 2, y, rect.right() - 2, y)
        self._paint_content(painter, rect)
        painter.end()

    def _paint_content(self, painter: QPainter, rect: QRect) -> None:
        """Subclasses may add indicators inside the panel border."""


class HudOverlayWindow(_OverlayWindow):
    """Game-theme-adaptive, transparent, click-through overlay window."""

    became_hidden = pyqtSignal()

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(games_dir)
        self._current_display_name: str = ""
        self._ttl_total_ms: float = 14000.0
        self._ttl_end_mono: float = 0.0
        self._ttl_ratio: float = 1.0
        self._show_ttl_bar: bool = False
        self._fade_window_ms: float = 3000.0
        self._pinned = False
        self.always_on = False
        self.standby = False

        self._active_hint_level: HintLevel = "direction"
        self._active_raw_body: str = ""
        self._active_body_template: str | None = None
        self._active_follow_up: str | None = None
        self._active_anchors: dict[str, SpatialAnchor] = {}
        self._active_target_poi_id: str | None = None
        self._live_location_title: bool = False
        self._secondary_action_label: str = "收集"
        self._status_text: str = ""
        self._status_chips_data: list[dict[str, Any]] = []
        self._voice_phase: str | None = None
        self._objective_nav: dict[str, Any] | None = None
        self._nav_render_key: tuple[Any, ...] | None = None
        self._nav_tone: str = "accent"
        self._nav_dist_m: float | None = None
        self._legacy_bearing_deg: float | None = None
        self._tier_label_overrides: dict[str, str] = {}
        self._active_story_missables: list[str] = []
        self._active_has_enemies: bool = False
        self._valuable_kinds: set[str] = {"valuable"}
        self._priority_supply_kinds: set[str] = {"weapon"}
        self._last_body_html: str = ""
        self._last_missables_html: str = ""

        self._build_ui()
        self._apply_theme_styles()

        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._entrance = QPropertyAnimation(self, b"windowOpacity", self)
        self._entrance.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._entrance.setStartValue(0.68)
        self._entrance.setEndValue(0.98)
        self._fade.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self._fade.setDuration(self._theme.fade_ms)
        self._fade.setEndValue(0.0)
        self._fade.finished.connect(self.hide_with_fade)
        self._ttl_timer = QTimer(self)
        self._ttl_timer.setInterval(50)
        self._ttl_timer.timeout.connect(self._tick_ttl)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(14, 12, 14, 14)
        root.setSpacing(6)
        self._root_layout = root

        # Header badges
        header = QHBoxLayout()
        header.setSpacing(6)
        self._game_badge = QLabel("引路人")
        self._zone_badge = QLabel("")
        self._zone_badge.setTextFormat(Qt.TextFormat.PlainText)
        self._zone_badge.setVisible(False)
        self._tier_badge = QLabel("L1")
        self._tier_badge.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed))
        self._voice_chip = QLabel("")
        self._voice_chip.setTextFormat(Qt.TextFormat.PlainText)
        self._voice_chip.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed))
        self._voice_chip.setVisible(False)
        self._vlm_badge = QLabel("VLM")
        self._vlm_badge.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed))
        self._vlm_badge.setVisible(False)
        self._game_badge.setWordWrap(True)
        self._zone_badge.setWordWrap(True)
        header.addWidget(self._game_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self._zone_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        header.addWidget(self._voice_chip, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self._vlm_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self._tier_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addLayout(header)

        self._status_chips = _StatusChips(self)
        root.addWidget(self._status_chips)

        self._status_label = QLabel("")
        self._status_label.setTextFormat(Qt.TextFormat.RichText)
        self._status_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        self._status_label.setWordWrap(True)
        self._status_label.setVisible(False)
        root.addWidget(self._status_label)

        # Content row: compass + title/body
        body_row = QHBoxLayout()
        body_row.setSpacing(10)
        self._compass = CompassArrowWidget(self)
        self._compass.setVisible(False)
        body_row.addWidget(self._compass, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)
        self._title_label = QLabel("")
        self._title_label.setTextFormat(Qt.TextFormat.PlainText)
        self._title_label.setWordWrap(True)
        self._body_label = QLabel("")
        self._body_label.setWordWrap(True)
        self._body_label.setTextFormat(Qt.TextFormat.RichText)
        text_col.addWidget(self._title_label)
        text_col.addWidget(self._body_label)
        body_row.addLayout(text_col, 1)
        root.addLayout(body_row)

        # Dedicated Elite / Boss tactics block (hidden when no high-threat match)
        self._enemy_label = QLabel("")
        self._enemy_label.setWordWrap(True)
        self._enemy_label.setTextFormat(Qt.TextFormat.RichText)
        self._enemy_label.setVisible(False)
        root.addWidget(self._enemy_label)

        # Missables strip
        self._missables_label = QLabel("")
        self._missables_label.setWordWrap(True)
        self._missables_label.setTextFormat(Qt.TextFormat.RichText)
        self._missables_label.setVisible(False)
        root.addWidget(self._missables_label)

        # Optional bottom real-time directional navigation bar (opt-in via manifest.hud.objective_nav_extension)
        self._nav_bar = QFrame(self)
        self._nav_bar.setObjectName("hudNavBar")
        self._nav_bar.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        self._nav_bar.setVisible(False)
        nav_layout = QHBoxLayout(self._nav_bar)
        nav_layout.setContentsMargins(8, 6, 10, 6)
        nav_layout.setSpacing(10)
        self._nav_compass = CompassArrowWidget(self._nav_bar, size=36)
        self._nav_compass.setVisible(False)
        nav_layout.addWidget(self._nav_compass, 0, Qt.AlignmentFlag.AlignVCenter)
        nav_text_col = QVBoxLayout()
        nav_text_col.setContentsMargins(0, 0, 0, 0)
        nav_text_col.setSpacing(2)
        self._nav_title_label = QLabel("")
        self._nav_title_label.setTextFormat(Qt.TextFormat.RichText)
        self._nav_title_label.setWordWrap(True)
        self._nav_sub_label = QLabel("")
        self._nav_sub_label.setWordWrap(True)
        self._nav_sub_label.setVisible(False)
        nav_text_col.addWidget(self._nav_title_label)
        nav_text_col.addWidget(self._nav_sub_label)
        nav_layout.addLayout(nav_text_col, 1)
        self._nav_dist_label = QLabel("")
        self._nav_dist_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        nav_layout.addWidget(self._nav_dist_label, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(self._nav_bar)

        self._key_bar = _KeyBar()
        root.addWidget(self._key_bar)
        self._footer_label = QLabel("")
        self._footer_label.setTextFormat(Qt.TextFormat.PlainText)
        self._footer_label.setWordWrap(True)
        self._footer_label.hide()
        root.addWidget(self._footer_label)

    def _set_compact(self, compact):
        self.standby = compact
        self._body_label.setVisible(not compact)
        self._title_label.setVisible(not compact)
        self._refresh_footer_text()

    def show_standby(self, region=None, status="待命"):
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        self._set_compact(True)
        for widget in (self._vlm_badge, self._enemy_label, self._missables_label):
            widget.hide()
        self._compass.set_bearing((self._objective_nav or {}).get("bearing_deg"))
        self._zone_badge.setText(region or "")
        self._zone_badge.setVisible(bool(region))
        self._tier_badge.setText(status)
        self._show_animated()
        self.update()

    def set_voice_phase(self, phase: str | None) -> None:
        labels = {
            "opening": "准备中",
            "listening": "正在听",
            "partial": "正在听",
            "thinking": "生成中",
            "playing": "播报中",
        }
        cleaned = labels.get(phase) if isinstance(phase, str) else None
        if not cleaned:
            changed = self._voice_phase is not None or self._voice_chip.isVisible()
            self._voice_phase = None
            self._voice_chip.setText("")
            self._voice_chip.setVisible(False)
            if changed:
                self.update()
            return
        self._voice_phase = phase
        self._voice_chip.setText(cleaned)
        self._voice_chip.setVisible(True)
        self.update()

    def _refresh_footer_text(self) -> None:
        b = self._bindings
        always_lbl = "常显:开" if self.always_on else "常显:关"
        if self.standby:
            pairs = [(b.progressive_guide, "指引"), (b.toggle_collectibles, "罗盘")]
            if getattr(self, "voice_enabled", True):
                pairs.append((b.voice_assistant, "语音"))
            pairs.extend([(b.fade_hint, "收起"), (b.toggle_always_on, always_lbl)])
            self._key_bar.set_keys(self._theme, pairs)
            return
        pairs = [(b.progressive_guide, "下一层"), (b.toggle_collectibles, "收集")]
        if getattr(self, "voice_enabled", True):
            pairs.append((b.voice_assistant, "按住说话"))
        pairs.extend([(b.fade_hint, "收起"), (b.toggle_always_on, always_lbl)])
        self._key_bar.set_keys(self._theme, pairs)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._status_chips._sync_pulse_timer()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        self._status_chips._pulse_timer.stop()

    def set_dynamic_accent(self, accent_key: str | None) -> None:
        cleaned = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        if cleaned != self._dynamic_accent_key:
            self._dynamic_accent_key = cleaned
            self.set_accent_colors(cleaned, signal_key=self._signal_target_key)

    def _apply_live_colors(self, *, finished: bool = False) -> None:
        t = self._theme
        self._compass.set_theme(t)
        self._zone_badge.setStyleSheet(
            f"color: {t.accent.name()}; background: rgba{t.key_fill.getRgb()}; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        badge_bg, badge_fg = t.badge_colors()
        self._tier_badge.setStyleSheet(
            f"color: {badge_fg.name()}; background: {badge_bg.name()}; font-weight: bold; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        if self._status_chips.isVisible():
            self._status_chips.update()
        elif self._status_label.isVisible() and self._status_text:
            self._status_label.setText(
                f"<span style='color:{t.accent.name()};'>●</span> "
                f"<span style='color:{t.text_muted.name()};'>{html.escape(self._status_text)}</span>"
            )
        if self._nav_bar.isVisible() and self._objective_nav is not None:
            is_nearby = self._nav_dist_m is not None and self._nav_dist_m < 4.0
            self._apply_objective_nav_styles(self._nav_tone, is_nearby=is_nearby)
            if finished:
                self._refresh_nav_title_color()
        self._key_bar.update()
        self.update()

    def set_status_line(self, text: str | None) -> None:
        cleaned = (text or "").strip()
        changed = cleaned != self._status_text
        self._status_text = cleaned
        if cleaned:
            accent = self._theme.accent
            self._status_label.setText(
                f"<span style='color:{accent.name()};'>●</span> "
                f"<span style='color:{self._theme.text_muted.name()};'>{html.escape(cleaned)}</span>"
            )
            self._status_label.setVisible(True)
        elif self._status_label.isVisible() or self._status_label.text():
            self._status_label.setText("")
            self._status_label.setVisible(False)
        if changed and self.isVisible():
            self.reposition_to_target()

    def set_live_status(
        self,
        status_text: str | None,
        *,
        accent_key: str | None = None,
        chips: list[dict[str, Any]] | None = None,
        signal_key: str | None = None,
    ) -> None:
        cleaned_accent = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        cleaned_signal = signal_key.strip() if isinstance(signal_key, str) and signal_key.strip() else None
        self._dynamic_accent_key = cleaned_accent
        self.set_accent_colors(cleaned_accent, signal_key=cleaned_signal)

        norm_chips = normalize_chips(chips, self._theme.dynamic_accents.keys()) if chips else []
        prev_chips_vis = self._status_chips.isVisible()
        prev_lbl_vis = self._status_label.isVisible()
        if norm_chips:
            self._status_chips_data = norm_chips
            self._status_chips.set_chips(norm_chips)
            self._status_chips.setVisible(True)
            self._status_chips._sync_pulse_timer()
            if self._status_label.isVisible() or self._status_label.text() or self._status_text:
                self._status_text = ""
                self._status_label.setText("")
                self._status_label.setVisible(False)
            if (not prev_chips_vis or prev_lbl_vis) and self.isVisible():
                self.reposition_to_target()
            return

        if self._status_chips.has_chips() or self._status_chips.isVisible():
            self._status_chips_data = []
            self._status_chips.clear()
        self.set_status_line(status_text)
        if prev_chips_vis and self.isVisible():
            self.reposition_to_target()

    def _resolve_nav_tone_color(self, tone: str | None) -> QColor:
        t = self._theme
        if tone == "danger":
            return t.danger
        if tone == "warning":
            return t.warning
        if tone == "safe":
            return t.safe
        return QColor(t.accent)

    def _refresh_nav_title_color(self) -> None:
        nav = self._objective_nav
        if not isinstance(nav, dict):
            return
        raw_b = nav.get("bearing_deg")
        if not (isinstance(raw_b, (int, float)) and not isinstance(raw_b, bool) and math.isfinite(raw_b)):
            return
        label = str(nav.get("label") or "").strip()
        if not label:
            return
        t = self._theme
        tone = self._nav_tone
        tone_color = self._resolve_nav_tone_color(tone)
        dir_label = bearing_to_direction_label(float(raw_b))
        arrow = bearing_to_arrow(float(raw_b))
        vertical = str(nav.get("vertical") or "").strip()
        vert_html = ""
        if vertical:
            vert_arrow = "↑" if "上" in vertical else ("↓" if "下" in vertical else "")
            vert_html = f"&nbsp;&nbsp;<span style='color:{t.warning.name()}; font-weight:bold;'>{vert_arrow} {html.escape(vertical)}</span>"
        cat_label = str(nav.get("category_label") or "").strip() or ("避险" if tone == "danger" else "目标")
        section_head = f"导航 · {html.escape(cat_label)}:"
        self._nav_title_label.setText(
            f"<span style='color:{t.text_muted.name()}; font-weight:normal;'>{section_head}</span> "
            f"<b style='color:{t.text_primary.name()};'>{html.escape(label)}</b>"
            f"&nbsp;<span style='color:{t.text_muted.name()};'>·</span>&nbsp;"
            f"<b style='color:{tone_color.name()};'>{html.escape(arrow)} {html.escape(dir_label)}</b>"
            f"{vert_html}"
        )

    def _apply_objective_nav_styles(self, tone: str | None = None, *, is_nearby: bool = False) -> None:
        t = self._theme
        tone_color = self._resolve_nav_tone_color(tone)
        # Single-point distance color rule: danger always overrides nearby safe highlight.
        dist_color = t.danger if tone == "danger" else (t.safe if is_nearby else tone_color)
        self._nav_compass.set_theme(t, accent_key=self._dynamic_accent_key)
        self._nav_compass.set_accent_override(tone_color)
        self._nav_title_label.setFont(t.font(9, QFont.Weight.Bold))
        self._nav_sub_label.setFont(t.font(8))
        self._nav_dist_label.setFont(QFont(t.mono_font, 10, QFont.Weight.Bold))
        nbg = t.nav_background
        nbrd = t.nav_border
        self._nav_bar.setStyleSheet(
            f"QFrame#hudNavBar {{ background: rgba({nbg.red()}, {nbg.green()}, {nbg.blue()}, {nbg.alpha()}); "
            f"border: 1px solid rgba({nbrd.red()}, {nbrd.green()}, {nbrd.blue()}, {nbrd.alpha()}); "
            f"border-left: 2px solid {tone_color.name()}; border-radius: {t.nav_radius_px}px; }}"
        )
        self._nav_title_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent; border: none;")
        self._nav_sub_label.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent; border: none;")
        self._nav_dist_label.setStyleSheet(f"color: {dist_color.name()}; background: transparent; border: none;")

    def set_objective_nav(self, nav: dict[str, Any] | None) -> None:
        if not isinstance(nav, dict):
            bearing = None
            label = ""
        else:
            raw_b = nav.get("bearing_deg")
            bearing = (
                float(raw_b)
                if isinstance(raw_b, (int, float)) and not isinstance(raw_b, bool) and math.isfinite(raw_b)
                else None
            )
            label = str(nav.get("label") or "").strip()

        if bearing is None or not label:
            was_visible = self._nav_bar.isVisible()
            self._objective_nav = None
            self._nav_render_key = None
            self._nav_tone = "accent"
            self._nav_dist_m = None
            self._nav_compass.set_bearing(None)
            self._nav_compass.setVisible(False)
            self._compass.set_accent_override(None)
            self._compass.set_bearing(self._legacy_bearing_deg)
            if was_visible:
                self._nav_bar.setVisible(False)
                self._nav_sub_label.setVisible(False)
                if self.isVisible():
                    self.reposition_to_target()
            return

        sub = str(nav.get("sub") or "").strip()
        raw_d = nav.get("distance_m")
        dist_m = (
            float(raw_d)
            if isinstance(raw_d, (int, float)) and not isinstance(raw_d, bool) and math.isfinite(raw_d)
            else None
        )
        vertical = str(nav.get("vertical") or "").strip()
        tone = str(nav.get("tone") or "accent").strip() or "accent"
        cat_label = str(nav.get("category_label") or "").strip() or ("避险" if tone == "danger" else "目标")
        dir_label = bearing_to_direction_label(bearing)
        arrow = bearing_to_arrow(bearing)
        dist_txt = (
            "◎ 附近" if dist_m is not None and dist_m < 4.0
            else f"{dist_m:.0f}m" if dist_m is not None and dist_m < 1000.0
            else f"{dist_m / 1000.0:.1f}km" if dist_m is not None
            else ""
        )
        text_key = (label, sub, dir_label, arrow, vertical, dist_txt, tone, cat_label)
        self._objective_nav = dict(nav)
        self._nav_tone = tone
        self._nav_dist_m = dist_m
        was_visible = self._nav_bar.isVisible()
        tone_color = self._resolve_nav_tone_color(tone)
        self._nav_compass.set_accent_override(tone_color)
        self._nav_compass.set_bearing(bearing)
        self._nav_compass.setVisible(False)
        self._compass.set_accent_override(tone_color)
        self._compass.set_bearing(bearing)
        if text_key == self._nav_render_key and was_visible:
            return
        self._nav_render_key = text_key
        t = self._theme
        vert_html = ""
        if vertical:
            vert_arrow = "↑" if "上" in vertical else ("↓" if "下" in vertical else "")
            vert_html = f"&nbsp;&nbsp;<span style='color:{t.warning.name()}; font-weight:bold;'>{vert_arrow} {html.escape(vertical)}</span>"
        section_head = f"导航 · {html.escape(cat_label)}:"
        self._nav_title_label.setText(
            f"<span style='color:{t.text_muted.name()}; font-weight:normal;'>{section_head}</span> "
            f"<b style='color:{t.text_primary.name()};'>{html.escape(label)}</b>"
            f"&nbsp;<span style='color:{t.text_muted.name()};'>·</span>&nbsp;"
            f"<b style='color:{tone_color.name()};'>{html.escape(arrow)} {html.escape(dir_label)}</b>"
            f"{vert_html}"
        )
        if sub:
            self._nav_sub_label.setText(sub)
            self._nav_sub_label.setVisible(True)
        else:
            self._nav_sub_label.setText("")
            self._nav_sub_label.setVisible(False)
        is_nearby = dist_m is not None and dist_m < 4.0
        self._nav_dist_label.setText(dist_txt)
        self._apply_objective_nav_styles(tone, is_nearby=is_nearby)
        if not was_visible:
            self._nav_bar.setVisible(True)
        if self.isVisible():
            self.reposition_to_target()

    def apply_theme(
        self,
        game_id: str,
        ui_theme: dict[str, Any] | None,
        display_name: str | None = None,
        secondary_action_label: str = "收集",
    ) -> None:
        self._current_game_id = game_id
        self._current_display_name = display_name or game_id
        self._secondary_action_label = secondary_action_label or "收集"
        self._theme = ThemeSpec(ui_theme)
        self._reset_color_transition()
        self._dynamic_accent_key = None
        self._root_layout.setContentsMargins(14 + self._theme.left_rail_px, 12, 14, 14)
        self._game_badge.setText(self._current_display_name.split("(")[0].strip() or game_id)
        self._apply_theme_styles()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        self._compass.set_theme(t)
        self._status_chips.set_theme(t)
        self._refresh_footer_text()

        title_font = t.font(t.title_pt, QFont.Weight.Bold)
        if t.title_letter_spacing_em > 0:
            title_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 100.0 + t.title_letter_spacing_em * 100.0)
        body_font = t.font(t.body_pt)
        meta_font = QFont(t.mono_font, t.meta_pt)

        self._game_badge.setFont(meta_font)
        self._zone_badge.setFont(meta_font)
        self._tier_badge.setFont(meta_font)
        self._voice_chip.setFont(meta_font)
        self._vlm_badge.setFont(meta_font)
        self._status_label.setFont(meta_font)
        self._title_label.setFont(title_font)
        self._body_label.setFont(body_font)
        self._enemy_label.setFont(t.font(9))
        self._missables_label.setFont(t.font(9))
        self._footer_label.setFont(meta_font)

        badge_bg, badge_fg = t.badge_colors()
        self._game_badge.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent;")
        self._zone_badge.setStyleSheet(
            f"color: {t.accent.name()}; background: rgba{t.key_fill.getRgb()}; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self._tier_badge.setStyleSheet(
            f"color: {badge_fg.name()}; background: {badge_bg.name()}; font-weight: bold; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        safe_bg = (t.safe.red(), t.safe.green(), t.safe.blue(), 36)
        self._voice_chip.setStyleSheet(
            f"color: {t.safe.name()}; background: rgba{safe_bg}; border: 1px solid {t.safe.name()}; "
            f"font-weight: bold; padding: 2px 6px; border-radius: {t.badge_radius}px;"
        )
        self._vlm_badge.setStyleSheet(
            f"color: {t.on_accent.name()}; background: {t.safe.name()}; font-weight: bold; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self._status_label.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent;")
        self._title_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._body_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._enemy_label.setStyleSheet(
            f"color: {t.text_primary.name()}; background: rgba{t.surface.getRgb()}; padding: 6px 8px; "
            f"border-left: 3px solid {t.danger.name()}; border-radius: {t.badge_radius}px;"
        )
        self._missables_label.setStyleSheet(
            f"color: {t.warning.name()}; background: rgba{t.background.getRgb()}; padding: 4px 6px; "
            f"border-left: 2px solid {t.warning.name()};"
        )
        self._footer_label.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent;")

    def _paint_content(self, painter: QPainter, rect: QRect) -> None:
        t = self._theme
        # Countdown light bar drawn cleanly inside bottom padding, clear of left rail
        if self._show_ttl_bar and not self.always_on:
            rail_pad = t.left_rail_px + 2 if t.left_rail_px > 0 else 0
            bar_x = rect.left() + max(4, rail_pad)
            bar_w = max(1, rect.right() - bar_x - 3)
            bar_y = rect.bottom() - 5
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 32))
            painter.drawRoundedRect(bar_x, bar_y, bar_w, 3, 1.5, 1.5)
            clamped_ratio = max(0.0, min(1.0, self._ttl_ratio))
            fill_w = int(round(bar_w * clamped_ratio))
            if fill_w > 0:
                rem_ms = clamped_ratio * self._ttl_total_ms
                bar_color = t.warning if rem_ms <= self._fade_window_ms else t.accent
                painter.setBrush(bar_color)
                painter.drawRoundedRect(bar_x, bar_y, fill_w, 3, 1.5, 1.5)

    def show_loading(self, level: HintLevel, message: str, *, used_screen: bool = False) -> None:
        tier_labels = {"direction": "L1 · 方向", "approach": "L2 · 思路", "walkthrough": "L3 · 步骤"}
        self._set_compact(False)
        self._tier_badge.setText(tier_labels.get(level, level.upper()))
        self._vlm_badge.setVisible(used_screen)
        self._compass.set_bearing(None)
        self._active_target_poi_id = None
        self._live_location_title = False
        self._active_body_template = None
        self._title_label.setText("正在分析当前局势...")
        self._body_label.setText(message)
        self._enemy_label.setVisible(False)
        self._missables_label.setVisible(False)
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        self._ttl_ratio = 1.0
        self._show_animated()
        self.update()

    def _format_enemy_tactics_html(self, enemy_tactics: list[dict[str, Any]]) -> str:
        t = self._theme
        blocks: list[str] = []
        for entry in enemy_tactics[:2]:
            if not isinstance(entry, dict):
                continue
            tier_badge = "[BOSS]" if entry.get("tier") == "boss" else "[精英]"
            name = html.escape(str(entry.get("name") or "高危敌人"))
            status_tag = entry.get("status_tag")
            status_html = (
                f" <span style='color:{t.text_muted.name()};'>({html.escape(str(status_tag))})</span>"
                if status_tag
                else ""
            )
            lines = [
                f"<b style='color:{t.danger.name()};'>{tier_badge}</b> "
                f"<b style='color:{t.text_primary.name()};'>{name}</b>{status_html}"
            ]
            weak_pts = [html.escape(str(w)) for w in (entry.get("weak_points") or []) if w]
            if weak_pts:
                lines.append(f"<span style='color:{t.accent.name()};'>弱点:</span> {' · '.join(weak_pts)}")
            atks = [html.escape(str(a)) for a in (entry.get("attack_patterns") or []) if a]
            if atks:
                lines.append(f"<span style='color:{t.warning.name()};'>招式:</span> {' · '.join(atks)}")
            tools = [html.escape(str(tool)) for tool in (entry.get("recommended_tools") or []) if tool]
            if tools:
                lines.append(f"<span style='color:{t.safe.name()};'>推荐:</span> {' · '.join(tools[:3])}")
            strategy = html.escape(str(entry.get("strategy") or "")).replace("\n", "<br/>")
            if strategy:
                lines.append(f"<span style='color:{t.text_primary.name()};'>应对: {strategy}</span>")
            blocks.append("<br/>".join(lines))
        return "<hr style='border:0;border-top:1px solid rgba(255,255,255,35);margin:4px 0;'/>".join(blocks)

    def _format_body_html(
        self,
        live_frame: TelemetryFrame | None,
        zone_group_divisor: int | None,
    ) -> str:
        t = self._theme
        if (
            self._active_body_template
            and "{{loc:" in self._active_body_template
            and live_frame is not None
        ):
            body_html = render_inline_spatial_text(
                self._active_body_template,
                self._active_anchors,
                live_frame,
                as_html=True,
                accent_color=t.accent.name(),
                safe_color=t.safe.name(),
                zone_group_divisor=zone_group_divisor,
            )
        else:
            body_html = html.escape(self._active_raw_body).replace("\n", "<br/>")
        if self._active_follow_up and self._active_hint_level != "walkthrough":
            body_html = f"{body_html}<br/><span style='color:{t.text_muted.name()};'>[提示] {html.escape(self._active_follow_up)}</span>"
        return body_html

    def _format_missables_html(
        self,
        *,
        supplies_nav: CollectibleNavSnapshot | None,
        collectibles_nav: CollectibleNavSnapshot | None,
        hide_collectible_missables: bool,
    ) -> str:
        if self._active_has_enemies:
            return ""
        t = self._theme

        # Fallback to static story_missables if no live supply/collectible telemetry snapshots exist
        if supplies_nav is None and collectibles_nav is None:
            if hide_collectible_missables:
                return ""
            cleaned = [m.strip() for m in self._active_story_missables if m and m.strip()][:2]
            if not cleaned:
                return ""
            return "防漏提醒: " + " | ".join(html.escape(m) for m in cleaned)

        val_kinds = self._valuable_kinds or {"valuable"}
        prio_kinds = self._priority_supply_kinds or set()
        lines: list[str] = []
        if self._active_hint_level in ("direction", "approach"):
            if supplies_nav is not None and supplies_nav.items:
                unique_items: list[Any] = []
                seen_names: set[str] = set()
                for it in supplies_nav.items:
                    if it.name not in seen_names:
                        seen_names.add(it.name)
                        unique_items.append(it)
                    if len(unique_items) >= 6:
                        break
                rendered_names: list[str] = []
                for it in unique_items:
                    if it.kind in prio_kinds:
                        rendered_names.append(
                            f"<b style='color:{t.danger.name()};'>[{html.escape(it.kind_label)}] {html.escape(it.name)}</b>"
                        )
                    elif it.kind in val_kinds:
                        rendered_names.append(
                            f"<b style='color:{t.accent.name()};'>{html.escape(it.name)}</b>"
                        )
                    else:
                        rendered_names.append(html.escape(it.name))
                lines.append(
                    f"<b style='color:{t.warning.name()};'>未拾取物资:</b> "
                    + " · ".join(rendered_names)
                )
            if not hide_collectible_missables:
                col_names: list[str] = []
                if collectibles_nav is not None:
                    col_names.extend(
                        it.name for it in collectibles_nav.items if it.kind not in prio_kinds
                    )
                    for ctr in collectibles_nav.counters:
                        col_names.append(f"{ctr.name}×{ctr.remaining_count}" if ctr.remaining_count > 1 else ctr.name)
                unique_cols = list(dict.fromkeys(col_names))[:5]
                if unique_cols:
                    lines.append(
                        f"<b style='color:{t.accent.name()};'>未收集点位:</b> "
                        + " · ".join(html.escape(n) for n in unique_cols)
                    )
                elif self._active_story_missables:
                    cleaned = [html.escape(m.strip()) for m in self._active_story_missables if m and m.strip()][:2]
                    if cleaned:
                        lines.append("防漏提醒: " + " | ".join(cleaned))
            return "<br/>".join(lines)

        # L3 walkthrough: expanded dynamic directional checklist using pure 8-way arrow + compact vertical layer
        if supplies_nav is not None and supplies_nav.items:
            lines.append(f"<b style='color:{t.warning.name()};'>防漏 · 物资:</b>")
            for it in supplies_nav.items[:6]:
                tag = format_compact_nav_tag(
                    it.distance_m,
                    it.arrow,
                    it.vertical_label,
                    is_nearby=it.is_nearby,
                    inline=False,
                )
                if it.kind in prio_kinds:
                    tag_color = t.safe.name() if it.is_nearby else t.danger.name()
                    lines.append(
                        f"&nbsp;&nbsp;<b style='color:{t.danger.name()};'>[{html.escape(it.kind_label)}] {html.escape(it.name)}</b> "
                        f"<b style='color:{tag_color};'>{html.escape(tag)}</b>"
                    )
                elif it.kind in val_kinds:
                    tag_color = t.safe.name() if it.is_nearby else t.accent.name()
                    lines.append(
                        f"&nbsp;&nbsp;<span style='color:{t.accent.name()};'>[{html.escape(it.kind_label)}] {html.escape(it.name)}</span> "
                        f"<b style='color:{tag_color};'>{html.escape(tag)}</b>"
                    )
                else:
                    tag_color = t.safe.name() if it.is_nearby else t.warning.name()
                    lines.append(
                        f"&nbsp;&nbsp;{html.escape(it.name)} "
                        f"<b style='color:{tag_color};'>{html.escape(tag)}</b>"
                    )
        if not hide_collectible_missables:
            col_rows: list[str] = []
            if collectibles_nav is not None:
                for it in [x for x in collectibles_nav.items if x.kind not in prio_kinds][:4]:
                    tag = format_compact_nav_tag(
                        it.distance_m,
                        it.arrow,
                        it.vertical_label,
                        is_nearby=it.is_nearby,
                        inline=False,
                    )
                    color = t.safe.name() if it.is_nearby else t.accent.name()
                    col_rows.append(
                        f"&nbsp;&nbsp;[{html.escape(it.kind_label)}] {html.escape(it.name)} "
                        f"<b style='color:{color};'>{html.escape(tag)}</b>"
                    )
                for ctr in collectibles_nav.counters:
                    col_rows.append(
                        f"&nbsp;&nbsp;[{html.escape(ctr.kind_label)}] {html.escape(ctr.name)} ×{ctr.remaining_count}"
                    )
            if col_rows:
                lines.append(f"<b style='color:{t.accent.name()};'>防漏 · 特殊收集:</b>")
                lines.extend(col_rows)
            elif self._active_story_missables:
                cleaned = [html.escape(m.strip()) for m in self._active_story_missables if m and m.strip()][:2]
                if cleaned:
                    lines.append("防漏提醒: " + " | ".join(cleaned))
        return "<br/>".join(lines)

    def render_hint(
        self,
        hint: HudHint,
        *,
        used_screen: bool = False,
        missables: list[str] | None = None,
        zone_label: str | None = None,
        follow_up: str | None = None,
        enemy_tactics: list[dict[str, Any]] | None = None,
        suppress_missables: bool = False,
        body_template: str | None = None,
        spatial_anchors: dict[str, Any] | None = None,
        target_poi_id: str | None = None,
        live_frame: TelemetryFrame | None = None,
        supplies_nav: CollectibleNavSnapshot | None = None,
        collectibles_nav: CollectibleNavSnapshot | None = None,
        hide_collectible_missables: bool | None = None,
        zone_group_divisor: int | None = None,
        show: bool = True,
    ) -> None:
        tier_labels = {
            "direction": "L1 · 方向",
            "approach": "L2 · 思路",
            "walkthrough": "L3 · 步骤",
            **self._tier_label_overrides,
        }
        self._tier_badge.setText(tier_labels.get(hint.hint_level, hint.hint_level.upper()))
        self._vlm_badge.setVisible(used_screen)
        if zone_label:
            self._zone_badge.setText(zone_label)
            self._zone_badge.setVisible(True)
        else:
            self._zone_badge.setVisible(False)

        parsed_anchors: dict[str, SpatialAnchor] = {}
        for k, v in (spatial_anchors or {}).items():
            try:
                parsed_anchors[str(k)] = v if isinstance(v, SpatialAnchor) else SpatialAnchor.model_validate(v)
            except Exception:
                pass

        self._active_hint_level = hint.hint_level
        self._active_raw_body = hint.body
        self._active_body_template = body_template
        self._active_follow_up = follow_up
        self._active_anchors = parsed_anchors
        self._active_target_poi_id = target_poi_id
        self._live_location_title = hint.kind == "location"
        self._active_story_missables = [m.strip() for m in (missables or []) if m and m.strip()]

        self._set_compact(False)
        self._title_label.setText(hint.title)
        live_bearing = hint.direction_deg
        if target_poi_id and target_poi_id in parsed_anchors and live_frame is not None:
            anchor_for_tier = parsed_anchors[target_poi_id]
            if hint.hint_level == "walkthrough" and anchor_for_tier.bearing_step_deg:
                anchor_for_tier = anchor_for_tier.model_copy(update={"bearing_step_deg": 0})
                parsed_anchors[target_poi_id] = anchor_for_tier
            st = resolve_anchor_state(
                anchor_for_tier,
                live_frame,
                zone_group_divisor=zone_group_divisor,
            )
            if self._live_location_title:
                self._refresh_location_title(anchor_for_tier, st)
            if st["status"] == "collected":
                live_bearing = None
            elif st["bearing_deg"] is not None:
                live_bearing = st["bearing_deg"]
        self._legacy_bearing_deg = live_bearing
        nav_bearing = (
            self._objective_nav.get("bearing_deg")
            if isinstance(self._objective_nav, dict)
            and isinstance(self._objective_nav.get("bearing_deg"), (int, float))
            and not isinstance(self._objective_nav.get("bearing_deg"), bool)
            and math.isfinite(self._objective_nav.get("bearing_deg"))
            else None
        )
        self._compass.set_bearing(float(nav_bearing) if nav_bearing is not None else live_bearing)

        body_html = self._format_body_html(live_frame, zone_group_divisor)
        self._last_body_html = body_html
        self._body_label.setText(body_html)

        valid_enemies = [e for e in (enemy_tactics or []) if isinstance(e, dict)]
        self._active_has_enemies = bool(valid_enemies)
        if valid_enemies:
            self._enemy_label.setText(self._format_enemy_tactics_html(valid_enemies))
            self._enemy_label.setVisible(True)
        else:
            self._enemy_label.setVisible(False)

        hide_col = suppress_missables if hide_collectible_missables is None else hide_collectible_missables
        miss_html = self._format_missables_html(
            supplies_nav=supplies_nav,
            collectibles_nav=collectibles_nav,
            hide_collectible_missables=hide_col,
        )
        self._last_missables_html = miss_html
        if miss_html:
            self._missables_label.setText(miss_html)
            self._missables_label.setVisible(True)
        else:
            self._missables_label.setVisible(False)

        default_ttl = 22.0 if hint.hint_level == "walkthrough" else 14.0
        ttl_sec = max(default_ttl, float(hint.ttl_sec)) if hint.ttl_sec <= 6.0 else float(hint.ttl_sec)
        self._ttl_total_ms = ttl_sec * 1000.0
        self._ttl_end_mono = time.monotonic() + ttl_sec
        self._ttl_ratio = 1.0
        self._show_ttl_bar = not self._pinned and not self.always_on
        if not show:
            return
        if not self._pinned and not self.always_on:
            self._ttl_timer.start()
        self._show_animated()
        self.update()

    def _refresh_location_title(self, anchor: SpatialAnchor, state: dict[str, Any]) -> bool:
        title = anchor.name
        if state["status"] == "collected":
            title += " · 已拾取"
            self._active_target_poi_id = None
            self._live_location_title = False
            self._active_body_template = None
            self._active_raw_body = "已完成收集。"
            self._last_body_html = self._active_raw_body
            self._body_label.setText(self._last_body_html)
        elif state["distance_m"] is not None:
            title += f" · {state['distance_m']:.1f} 米"
            if state.get("vertical_label"):
                title += f" · {state['vertical_label']}"
        if self._title_label.text() == title:
            return False
        self._title_label.setText(title)
        return True

    def refresh_dynamic_state(
        self,
        frame: TelemetryFrame,
        *,
        supplies_nav: CollectibleNavSnapshot | None,
        collectibles_nav: CollectibleNavSnapshot | None,
        hide_collectible_missables: bool,
        zone_group_divisor: int | None = None,
    ) -> None:
        """Dynamically refresh compass, inline {{loc:...}} tokens, and L1-L3 missables on telemetry update."""
        if not self.isVisible() or not self._active_raw_body:
            return
        changed = False
        if self._active_target_poi_id and self._active_target_poi_id in self._active_anchors:
            anchor = self._active_anchors[self._active_target_poi_id]
            st = resolve_anchor_state(
                anchor,
                frame,
                zone_group_divisor=zone_group_divisor,
            )
            if self._live_location_title:
                changed = self._refresh_location_title(anchor, st)
            new_bearing = None if st["status"] == "collected" else st["bearing_deg"]
            if new_bearing != self._compass._bearing_deg:
                self._compass.set_bearing(new_bearing)
                changed = True

        if self._active_body_template and "{{loc:" in self._active_body_template:
            new_body_html = self._format_body_html(frame, zone_group_divisor)
            if new_body_html != self._last_body_html:
                self._last_body_html = new_body_html
                self._body_label.setText(new_body_html)
                changed = True

        self._refresh_missables(changed, supplies_nav, collectibles_nav, hide_collectible_missables)

    def update_followup_and_enemies(
        self,
        *,
        follow_up: str | None = None,
        enemy_tactics: list[dict[str, Any]] | None = None,
        missables: list[str] | None = None,
        live_frame: TelemetryFrame | None = None,
        supplies_nav: CollectibleNavSnapshot | None = None,
        collectibles_nav: CollectibleNavSnapshot | None = None,
        hide_collectible_missables: bool = False,
        zone_group_divisor: int | None = None,
    ) -> None:
        """Silently refresh follow-up hint, enemy panel, or missables without replacing visible L1 body/title."""
        if not self.isVisible():
            return
        changed = False
        if follow_up is not None and follow_up != self._active_follow_up:
            self._active_follow_up = follow_up
            new_body_html = self._format_body_html(live_frame, zone_group_divisor)
            if new_body_html != self._last_body_html:
                self._last_body_html = new_body_html
                self._body_label.setText(new_body_html)
                changed = True

        if missables is not None:
            cleaned_missables = [m for m in missables if m]
            if cleaned_missables != self._active_story_missables:
                self._active_story_missables = cleaned_missables

        valid_enemies = [e for e in (enemy_tactics or []) if isinstance(e, dict)]
        if valid_enemies and not self._active_has_enemies:
            self._active_has_enemies = True
            self._enemy_label.setText(self._format_enemy_tactics_html(valid_enemies))
            self._enemy_label.setVisible(True)
            changed = True

        self._refresh_missables(changed, supplies_nav, collectibles_nav, hide_collectible_missables)

    def _refresh_missables(
        self, changed: bool, supplies_nav: CollectibleNavSnapshot | None,
        collectibles_nav: CollectibleNavSnapshot | None, hide_collectible_missables: bool,
    ) -> None:
        new_miss_html = self._format_missables_html(
            supplies_nav=supplies_nav,
            collectibles_nav=collectibles_nav,
            hide_collectible_missables=hide_collectible_missables,
        )
        if new_miss_html != self._last_missables_html:
            self._last_missables_html = new_miss_html
            if new_miss_html:
                self._missables_label.setText(new_miss_html)
                self._missables_label.setVisible(True)
            else:
                self._missables_label.setVisible(False)
            changed = True

        if changed:
            self.reposition_to_target()
            self.update()

    def set_missables_suppressed(self, suppressed: bool) -> None:
        if suppressed and self._missables_label.isVisible():
            self._missables_label.setVisible(False)
            if self.isVisible():
                self.reposition_to_target()

    def fade_hint(self) -> None:
        self._entrance.stop()
        self._fade.setDuration(self._theme.fade_ms)
        if self.isVisible():
            self._ttl_timer.stop()
            self._show_ttl_bar = False
            self._fade.stop()
            self._fade.setStartValue(self.windowOpacity())
            self._fade.start()

    def _show_animated(self) -> None:
        self._entrance.stop()
        self._fade.stop()
        self._footer_label.hide()
        self.setWindowOpacity(0.98)
        self.reposition_to_target()
        if not self.isVisible():
            self.show()
            _set_win32_clickthrough(int(self.winId()), self.include_in_capture)

            self._entrance.setDuration(self._theme.enter_ms)
            self._entrance.start()

    def hide_with_fade(self) -> None:
        self._entrance.stop()
        self._fade.stop()
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        if not self.isVisible():
            return
        self.hide()
        self.setWindowOpacity(0.98)
        self.became_hidden.emit()

    def _tick_ttl(self) -> None:
        self._update_ttl()

    def _update_ttl(self, now_mono: float | None = None) -> float:
        if self.always_on:
            return self._ttl_total_ms
        now = time.monotonic() if now_mono is None else now_mono
        remaining_ms = max(0.0, (self._ttl_end_mono - now) * 1000.0)
        self._ttl_ratio = remaining_ms / max(1.0, self._ttl_total_ms)
        if remaining_ms <= 0.0:
            self._ttl_timer.stop()
            self._show_ttl_bar = False
            self.hide()
            self.setWindowOpacity(0.98)
            self.became_hidden.emit()
            return 0.0
        if remaining_ms <= self._fade_window_ms:
            self.setWindowOpacity(round(0.98 * (remaining_ms / self._fade_window_ms), 3))
        elif (now_mono is not None or self._entrance.state() == QAbstractAnimation.State.Stopped) and abs(self.windowOpacity() - 0.98) > 0.01:
            self.setWindowOpacity(0.98)
        self.update()
        return remaining_ms

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide_with_fade()
        else:
            self._show_animated()

    def reposition_to_target(self, rect_override: tuple[int, int, int, int] | None = None) -> QRect:
        """Position HUD inside target game ClientRect (or primary screen fallback)."""
        target_logical = _resolve_game_logical_rect(self._current_game_id, self.games_dir, rect_override)
        return _fit_overlay_to_target(
            self,
            target_logical,
            width_ratio=0.36,
            min_w=290,
            max_w=430,
            anchor=self._theme.preferred_anchor,
            margin_top=self._theme.margin_top_px,
            margin_side=self._theme.margin_side_px,
        )


def _resolve_game_logical_rect(
    game_id: str | None,
    games_dir: Path | None,
    rect_override: tuple[int, int, int, int] | None = None,
) -> QRect:
    target_logical: QRect | None = None
    if rect_override is not None:
        left, top, right, bottom = rect_override
        target_logical = QRect(left, top, max(100, right - left), max(100, bottom - top))
    elif game_id:
        win = find_game_window_rect(game_id, games_dir)
        if win is not None:
            left, top, right, bottom = win.client_rect
            dpr = 1.0
            cx, cy = (left + right) // 2, (top + bottom) // 2
            for scr in QApplication.screens():
                scr_dpr = scr.devicePixelRatio() or 1.0
                geo = scr.geometry()
                phys = QRect(
                    int(geo.x() * scr_dpr),
                    int(geo.y() * scr_dpr),
                    int(geo.width() * scr_dpr),
                    int(geo.height() * scr_dpr),
                )
                if phys.contains(cx, cy):
                    dpr = scr_dpr
                    break
            target_logical = QRect(
                int(round(left / dpr)),
                int(round(top / dpr)),
                max(200, int(round((right - left) / dpr))),
                max(160, int(round((bottom - top) / dpr))),
            )

    if target_logical is None:
        primary = QApplication.primaryScreen()
        target_logical = primary.availableGeometry() if primary else QRect(0, 0, 1280, 720)
    return target_logical


def _fit_overlay_to_target(
    widget: QWidget,
    target_logical: QRect,
    *,
    width_ratio: float,
    min_w: int,
    max_w: int,
    anchor: str,
    margin_top: int = 16,
    margin_side: int = 16,
) -> QRect:
    hud_w = max(min_w, min(max_w, int(target_logical.width() * width_ratio)))
    if widget.minimumWidth() != hud_w or widget.maximumWidth() != hud_w:
        widget.setFixedWidth(hud_w)
    if widget.minimumHeight() != 0:
        widget.setMinimumHeight(0)
    if widget.maximumHeight() != 16777215:
        widget.setMaximumHeight(16777215)
    layout = widget.layout()
    if layout is not None:
        layout.activate()
    calc_h = (
        layout.totalHeightForWidth(hud_w)
        if layout is not None and layout.hasHeightForWidth()
        else widget.sizeHint().height()
    )
    req_h = max(
        calc_h,
        layout.minimumSize().height() if layout is not None else 0,
    )
    max_h = max(180, target_logical.height() - 24)
    hud_h = max(96, min(req_h, max_h))

    if "left" in anchor:
        x = target_logical.left() + margin_side
    else:
        x = target_logical.right() - hud_w - margin_side + 1

    if "bottom" in anchor:
        y = target_logical.bottom() - hud_h - margin_side + 1
    else:
        y = target_logical.top() + margin_top

    x = max(target_logical.left() + 6, min(x, target_logical.right() - hud_w - 6))
    y = max(target_logical.top() + 6, min(y, target_logical.bottom() - hud_h - 6))
    target_rect = QRect(x, y, hud_w, hud_h)
    if widget.geometry() != target_rect:
        widget.setGeometry(target_rect)
    return target_rect


class CollectiblesOverlayWindow(_OverlayWindow):
    """Always-on, left-anchored live dynamic collectible navigator toggled by Alt+H."""

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(games_dir)
        self._build_ui()
        self._apply_theme_styles()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)
        self._root_layout = root

        header = QHBoxLayout()
        header.setSpacing(6)
        self._title_badge = QLabel("全收集导航")
        self._zone_badge = QLabel("")
        self._zone_badge.setTextFormat(Qt.TextFormat.PlainText)
        self._zone_badge.setVisible(False)
        self._zone_badge.setWordWrap(True)
        self._count_badge = QLabel("0 项")
        header.addWidget(self._title_badge)
        header.addWidget(self._zone_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        header.addStretch(1)
        header.addWidget(self._count_badge)
        root.addLayout(header)

        self._list_label = QLabel("")
        self._list_label.setWordWrap(True)
        self._list_label.setTextFormat(Qt.TextFormat.RichText)
        root.addWidget(self._list_label)

        self._footer_label = QLabel("")
        self._footer_label.setWordWrap(True)
        root.addWidget(self._footer_label)
        self._refresh_footer_text()

    def _refresh_footer_text(self) -> None:
        self._footer_label.setText(f"{self._bindings.toggle_collectibles} 关闭  ·  动态实时方位")

    def apply_theme(self, game_id: str, ui_theme: dict[str, Any] | None) -> None:
        self._current_game_id = game_id
        self._theme = ThemeSpec(ui_theme)
        self._reset_color_transition()
        self._dynamic_accent_key = None
        self._root_layout.setContentsMargins(12 + self._theme.left_rail_px, 10, 12, 10)
        self._apply_theme_styles()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def set_dynamic_accent(self, accent_key: str | None) -> None:
        cleaned = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        self.set_accent_colors(cleaned, signal_key=self._signal_target_key)

    def _apply_live_colors(self, *, finished: bool = False) -> None:
        t = self._theme
        badge_bg, badge_fg = t.badge_colors()
        self._title_badge.setStyleSheet(f"color: {t.accent.name()}; background: transparent;")
        self._zone_badge.setStyleSheet(
            f"color: {t.text_primary.name()}; background: rgba{t.key_fill.getRgb()}; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self._count_badge.setStyleSheet(
            f"color: {badge_fg.name()}; background: {badge_bg.name()}; font-weight: bold; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self.update()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        meta_font = QFont(t.mono_font, t.meta_pt)
        self._title_badge.setFont(t.font(10, QFont.Weight.Bold))
        self._zone_badge.setFont(meta_font)
        self._count_badge.setFont(meta_font)
        self._list_label.setFont(t.font(9))
        self._footer_label.setFont(meta_font)

        badge_bg, badge_fg = t.badge_colors()
        self._title_badge.setStyleSheet(f"color: {t.accent.name()}; background: transparent;")
        self._zone_badge.setStyleSheet(
            f"color: {t.text_primary.name()}; background: rgba{t.key_fill.getRgb()}; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self._count_badge.setStyleSheet(
            f"color: {badge_fg.name()}; background: {badge_bg.name()}; font-weight: bold; padding: 1px 6px; border-radius: {t.badge_radius}px;"
        )
        self._list_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._footer_label.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent;")

    def render_snapshot(self, snapshot: CollectibleNavSnapshot | None) -> None:
        t = self._theme
        self._title_badge.setText("全收集导航")
        self._refresh_footer_text()
        if snapshot is None:
            self._zone_badge.setVisible(False)
            self._count_badge.setText("等待遥测")
            self._list_label.setText(f"<span style='color:{t.text_muted.name()};'>等待游戏实时遥测数据...</span>")
            self.reposition_to_target()
            return

        if snapshot.zone_display_name:
            self._zone_badge.setText(snapshot.zone_display_name)
            self._zone_badge.setVisible(True)
        else:
            self._zone_badge.setVisible(False)

        self._count_badge.setText(f"未集 {snapshot.total_remaining}")
        if snapshot.total_remaining == 0:
            if snapshot.zone_complete:
                self._list_label.setText(f"<b style='color:{t.safe.name()};'>✓ 本区收集点已全部清空</b>")
            else:
                self._list_label.setText(f"<span style='color:{t.text_muted.name()};'>未检测到附近可导航收集点</span>")
            self.reposition_to_target()
            return

        rows: list[str] = []
        max_rows = 14
        for item in snapshot.items[:max_rows]:
            kind_txt = html.escape(item.kind_label)
            name_txt = html.escape(item.name)
            tag = format_compact_nav_tag(
                item.distance_m,
                item.arrow,
                item.vertical_label,
                is_nearby=item.is_nearby,
                inline=False,
            )
            if item.is_nearby:
                nav_html = f"<b style='color:{t.safe.name()};'>{html.escape(tag)} ({item.distance_m:.1f}m)</b>"
            else:
                nav_html = f"<b style='color:{t.accent.name()};'>{html.escape(tag)}</b>"
            rows.append(
                f"<span style='color:{t.text_muted.name()};'>[{kind_txt}]</span> "
                f"<b style='color:{t.text_primary.name()};'>{name_txt}</b> — {nav_html}"
            )
        overflow = len(snapshot.items) - max_rows
        if overflow > 0:
            rows.append(f"<span style='color:{t.text_muted.name()};'>… 另有 {overflow} 项较远未拾取点位</span>")

        for ctr in snapshot.counters:
            rows.append(
                f"<span style='color:{t.warning.name()};'>[{html.escape(ctr.kind_label)}]</span> "
                f"<b style='color:{t.text_primary.name()};'>{html.escape(ctr.name)}</b> "
                f"<span style='color:{t.warning.name()};'>×{ctr.remaining_count} 本区未收集</span>"
            )

        self._list_label.setText("<br/>".join(rows))
        self.reposition_to_target()

    def render_briefing(
        self,
        body: str,
        *,
        badge_label: str | None = None,
        title: str = "任务简报",
        footer_label: str = "关闭 · 当前任务简报",
        tag_styles: dict[str, dict[str, str]] | None = None,
    ) -> None:
        t = self._theme
        tone_map = {
            "danger": t.danger.name(),
            "warning": t.warning.name(),
            "safe": t.safe.name(),
            "accent": t.accent.name(),
        }
        styles = tag_styles if isinstance(tag_styles, dict) else {}
        self._title_badge.setText(title)
        if badge_label:
            self._zone_badge.setText(badge_label)
            self._zone_badge.setVisible(True)
        else:
            self._zone_badge.setVisible(False)
        parsed_rows: list[tuple[str | None, str, str]] = []
        total_count = 0
        fm = QFontMetrics(QFont(self._list_label.font().family(), self._list_label.font().pointSize(), QFont.Weight.Bold))
        max_tag_w = 0
        for raw_line in (body or "").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if "：" in line:
                head, rest = line.split("：", 1)
                items = [seg.strip() for seg in rest.split("；") if seg.strip()]
                spec = styles.get(head) if isinstance(styles.get(head), dict) else None
                tag_text = str(spec.get("tag") or head) if spec else head
                tag_color = tone_map.get(str(spec.get("tone") or ""), t.accent.name()) if spec else t.accent.name()
                max_tag_w = max(max_tag_w, fm.horizontalAdvance(f"[{tag_text}]"))
                for item in items:
                    total_count += 1
                    parsed_rows.append((tag_text, tag_color, item))
            else:
                total_count += 1
                parsed_rows.append((None, t.text_primary.name(), line))
        self._count_badge.setText(f"共 {total_count} 项")
        if parsed_rows:
            col_w = max_tag_w + 8 if max_tag_w > 0 else 0
            tr_html: list[str] = []
            for tag_text, tag_color, item in parsed_rows:
                if tag_text is not None:
                    tr_html.append(
                        f"<tr>"
                        f"<td width='{col_w}' valign='top' style='padding-right:6px; padding-bottom:3px; white-space:nowrap;'>"
                        f"<b style='color:{tag_color};'>[{html.escape(tag_text)}]</b></td>"
                        f"<td valign='top' style='padding-bottom:3px;'>{html.escape(item)}</td>"
                        f"</tr>"
                    )
                else:
                    tr_html.append(
                        f"<tr><td colspan='2' valign='top' style='padding-bottom:3px;'>{html.escape(item)}</td></tr>"
                    )
            self._list_label.setText(
                f"<table cellspacing='0' cellpadding='0' width='100%'>{''.join(tr_html)}</table>"
            )
        else:
            self._list_label.setText(html.escape(body or ""))
        resolved_footer = (footer_label or "").replace("{toggle_key}", self._bindings.toggle_collectibles)
        self._footer_label.setText(resolved_footer)
        self.reposition_to_target()

    def reposition_to_target(self, rect_override: tuple[int, int, int, int] | None = None) -> QRect:
        target_logical = _resolve_game_logical_rect(self._current_game_id, self.games_dir, rect_override)
        return _fit_overlay_to_target(
            self,
            target_logical,
            width_ratio=0.30,
            min_w=260,
            max_w=360,
            anchor="top_left",
            margin_top=self._theme.collectibles_margin_top_px,
        )

    def show_nav(self) -> None:
        self.setWindowOpacity(0.95)
        self.reposition_to_target()
        if not self.isVisible():
            self.show()
            _set_win32_clickthrough(int(self.winId()), self.include_in_capture)


class QuickAskPopup(QWidget):
    """Floating quick-ask & player-correction input bar opened from the tray."""

    submitted = pyqtSignal(str, str, str, bool)  # question, hint_level, correction, include_screen

    def __init__(self) -> None:
        super().__init__(None)
        self._theme = ThemeSpec()
        self._game_id: str | None = None
        self._draft_generation: int = 0
        self._pending_submit: bool = False
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(460)
        self._build_ui()
        self._apply_styles()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        self._header = QLabel("引路人 · 快捷提问 / 玩家纠偏 (Enter 发送 · Esc 取消)")
        layout.addWidget(self._header)

        tier_row = QHBoxLayout()
        self._tier_group = QButtonGroup(self)
        self._r1 = QRadioButton("L1 方向")
        self._r2 = QRadioButton("L2 思路")
        self._r3 = QRadioButton("L3 步骤")
        self._r1.setChecked(True)
        for rb in (self._r1, self._r2, self._r3):
            self._tier_group.addButton(rb)
            tier_row.addWidget(rb)
        tier_row.addStretch(1)
        self._screen_chk = QCheckBox("融合单帧截屏 (VLM)")
        self._screen_chk.setChecked(True)
        tier_row.addWidget(self._screen_chk)
        layout.addLayout(tier_row)

        self._question_input = QLineEdit()
        self._question_input.setPlaceholderText("输入问题，例如：面前这扇门怎么开？ / 这关隐藏宝藏在哪？")
        self._question_input.returnPressed.connect(self._on_submit)
        layout.addWidget(self._question_input)

        self._correction_input = QLineEdit()
        self._correction_input.setPlaceholderText("可选玩家纠偏（如：我已经到农场风车了，遥测滞后）")
        self._correction_input.returnPressed.connect(self._on_submit)
        layout.addWidget(self._correction_input)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.clicked.connect(self.close_and_return_focus)
        self._send_btn = QPushButton("发送指引")
        self._send_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._send_btn)
        layout.addLayout(btn_row)

    def set_theme(
        self,
        game_id: str | None,
        theme: ThemeSpec,
        *,
        tier_labels: dict[str, Any] | None = None,
    ) -> None:
        self._game_id = game_id
        self._theme = theme
        tl = tier_labels if isinstance(tier_labels, dict) else {}
        for rb, key, default_lbl in (
            (self._r1, "direction", "L1 方向"),
            (self._r2, "approach", "L2 思路"),
            (self._r3, "walkthrough", "L3 步骤"),
        ):
            raw = tl.get(key)
            rb.setText(raw.strip() if isinstance(raw, str) and raw.strip() else default_lbl)
        self._apply_styles()
        self.update()

    def set_include_screen(self, checked: bool) -> None:
        self._screen_chk.setChecked(bool(checked))

    def _apply_styles(self) -> None:
        t = self._theme
        self._header.setFont(t.font(10, QFont.Weight.Bold))
        self._header.setStyleSheet(f"color: {t.accent.name()};")
        input_css = (
            f"QLineEdit {{ background: rgba{t.background.getRgb()}; color: {t.text_primary.name()}; "
            f"border: 1px solid {t.border.name()}; padding: 6px 8px; border-radius: {t.badge_radius}px; }}"
        )
        self._question_input.setStyleSheet(input_css)
        self._correction_input.setStyleSheet(input_css)
        for rb in (self._r1, self._r2, self._r3, self._screen_chk):
            rb.setStyleSheet(f"color: {t.text_primary.name()};")
        self._send_btn.setStyleSheet(
            f"background: {t.accent.name()}; color: {t.on_accent.name()}; font-weight: bold; padding: 5px 12px; border-radius: {t.badge_radius}px;"
        )
        self._cancel_btn.setStyleSheet(
            f"background: rgba{t.key_fill.getRgb()}; color: {t.text_primary.name()}; padding: 5px 12px; border-radius: {t.badge_radius}px;"
        )

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(t.surface)
        painter.setPen(QPen(t.accent, 1.5))
        radius = 0 if t.flat_panel else max(4, t.corner_radius_px)
        painter.drawRoundedRect(rect, radius, radius)
        painter.end()

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close_and_return_focus()
            return
        super().keyPressEvent(event)

    def open_centered(self) -> None:
        center = _resolve_game_logical_rect(self._game_id, None).center()
        cx, cy = center.x(), center.y()
        self.adjustSize()
        self.move(max(12, cx - self.width() // 2), max(12, cy - self.height() // 2))
        self.show()
        self.raise_()
        self.activateWindow()
        self._question_input.setFocus()
        self._question_input.selectAll()

    def close_and_return_focus(self) -> None:
        self.hide()
        _restore_game_focus(self._game_id)

    def reset_context(self) -> None:
        self._draft_generation += 1
        self._pending_submit = False
        if self.isVisible():
            self.close_and_return_focus()
        self._question_input.clear()
        self._correction_input.clear()

    @property
    def has_pending_submit(self) -> bool:
        return self._pending_submit

    def _on_submit(self) -> None:
        q = self._question_input.text().strip()
        corr = self._correction_input.text().strip()
        if not q and not corr:
            return
        if not q and corr:
            q = "请根据我刚才的位置纠偏给出当前指引。"
        level: HintLevel = "direction"
        if self._r2.isChecked():
            level = "approach"
        elif self._r3.isChecked():
            level = "walkthrough"
        self.close_and_return_focus()
        self._question_input.clear()
        self._correction_input.clear()
        include_screen = self._screen_chk.isChecked()
        if include_screen:
            generation = self._draft_generation
            self._pending_submit = True

            def submit_if_current() -> None:
                if generation == self._draft_generation:
                    self._pending_submit = False
                    self.submitted.emit(q, level, corr, True)

            QTimer.singleShot(180, submit_if_current)
        else:
            self._pending_submit = False
            self.submitted.emit(q, level, corr, False)


def _normalize_key_sequence(seq: QKeySequence) -> str:
    text = seq.toString(QKeySequence.SequenceFormat.PortableText).strip()
    if not text:
        return ""
    first = text.split(",")[0].strip()
    first = first.replace("Meta+", "Win+").replace("Num+", "Num ")
    return first


class HotkeySettingsDialog(QDialog):
    """GUI dialog allowing the player to rebind global hotkeys & persist to hotkeys.json."""

    def __init__(
        self,
        bindings: HotkeyBindings,
        reg_status: dict[str, str | None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("引路人 · 热键设置")
        self.setMinimumWidth(420)
        self._edits: dict[str, QKeySequenceEdit] = {}

        layout = QVBoxLayout(self)
        form = QFormLayout()
        labels = {
            "progressive_guide": "渐进引导 + VLM (L1→L2→L3)",
            "toggle_collectibles": "全收集导航浮窗（常亮左侧）",
            "voice_assistant": "语音助手（按住说话，按下打断）",
            "fade_hint": "收起主提示（取消当前播报）",
            "toggle_always_on": "开关常显（常亮显示不自动渐隐）",
        }
        for key, label in labels.items():
            edit = QKeySequenceEdit(QKeySequence(getattr(bindings, key).replace("Num ", "Num+")))
            self._edits[key] = edit
            if key not in reg_status:
                suffix = " (未验证)"
            else:
                err = reg_status.get(key)
                if err is None:
                    suffix = " (已注册)"
                elif err == "raw_input":
                    suffix = " (物理键)"
                elif err == "disabled":
                    suffix = " (已停用)"
                elif err in ("non_windows_platform", "native_hotkeys_disabled"):
                    suffix = " (未验证)"
                elif isinstance(err, str) and err.startswith("fallback_polling"):
                    suffix = " (轮询兜底)"
                else:
                    suffix = f" [冲突: {err}]"
            form.addRow(label + suffix + ":", edit)
        layout.addLayout(form)

        tip = QLabel("提示：避免使用游戏中常用移动/切枪键（推荐 Alt+字母 或 F6-F12）。")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._validate_and_accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._result_bindings = bindings

    def _validate_and_accept(self) -> None:
        data: dict[str, str] = {}
        for key, edit in self._edits.items():
            spec = _normalize_key_sequence(edit.keySequence())
            try:
                parse_hotkey(spec)
            except ValueError:
                return
            if spec in data.values():
                QMessageBox.warning(self, "热键重复", f"{spec} 已分配给其他操作")
                return
            data[key] = spec
        self._result_bindings = HotkeyBindings.model_validate(data)
        self.accept()

    def result_bindings(self) -> HotkeyBindings:
        return self._result_bindings


class HudAppController(QObject):
    """Bridges WS telemetry stream, global hotkeys, and themed transparent HUD."""

    games_loaded = pyqtSignal(dict)
    telemetry_received = pyqtSignal(dict)
    event_received = pyqtSignal(dict)
    hud_hint_received = pyqtSignal(dict)
    desktop_command_received = pyqtSignal(dict)
    tray_menu_created = pyqtSignal(object)
    turn_event = pyqtSignal(int, str, object)
    hotkey_action_signal = pyqtSignal(str)
    always_on_changed = pyqtSignal(bool)

    def __init__(
        self,
        app: QApplication,
        server_url: str,
        initial_game_id: str | None = None,
        games_dir: Path | None = None,
        hotkeys_path: Path | None = None,
        auto_switch: bool = False,
        include_in_capture: bool = False,
        voice_enabled: bool = True,
        always_on: bool = False,
        pinned: bool = False,
        auto_analysis: bool = False,
        guide_screen_mode: str = "auto",
    ) -> None:
        super().__init__()
        self.auto_switch = auto_switch
        self.always_on = False
        self._force_hidden = False
        self._manual_preview = False
        self._live_frames = {}
        self._fixtures = {}
        self.desktop = None
        self.voice_enabled = voice_enabled
        self._guide_screen_mode = guide_screen_mode
        self._auto_analysis_enabled = auto_analysis
        self._initial_auto_game = initial_game_id
        self._waypoint_picker: WaypointPicker | None = None
        self._pending_waypoint: tuple[str, Any] | None = None
        self._pending_waypoint_session: str | None = None
        self._selected_waypoint: tuple[str, Any] | None = None
        self._selected_waypoint_collected = False
        self._auto: Any = None
        self._guide_generation: int = 0
        self._guide_scope: str | None = None
        self._nav_unlocked_scope: str | None = None
        self._latest_nav_payload: dict[str, Any] | None = None
        self._active_tier_idx: int = -1
        self._last_tier_wp: tuple[str, float, float] | None = None
        self._tier_wp_session: str | None = None
        self._tier_wp_token: str | None = None
        self._tier_wp_status: str = "idle"
        self._tier_wp_tier_idx: int | None = None
        self._consumed_tier_receipts: set[tuple[str | None, str]] = set()
        self._bundle_received_at: float = 0.0
        self._briefing_auto_shown_scope: str | None = None
        self._briefing_dismissed_scope: str | None = None
        self._briefing_was_auto_shown: bool = False
        self._hud_suppressed: bool = False
        self._resume_hud: bool = False
        self._resume_collectibles: bool = False
        self.app = app
        self.server_url = server_url.rstrip("/")
        self.games_dir = games_dir
        self._shared_hotkeys = hotkeys_path or DEFAULT_HOTKEYS_PATH
        self.hotkeys_path = hotkeys_path
        self._pinned = bool(pinned)
        self._games_catalog: dict[str, dict[str, Any]] = discover_manifests(games_dir)
        self._active_game_id: str | None = initial_game_id
        if auto_analysis and initial_game_id:
            entry = self._games_catalog.get(initial_game_id) or {}
            if (entry.get("manifest") or {}).get("auto_analysis"):
                from importlib import import_module

                mod = import_module(f"games.{entry['directory']}.auto_analysis")
                self._auto = mod.AutoAnalyzer()
        self._last_zone_label: str | None = None
        self._voice_context_key = (initial_game_id, None, None)
        self._bundle_pending = False
        self._bundle_items = None
        self._last_context_key: tuple[Any, ...] = (initial_game_id, None, None, None)
        self._request_in_flight = False
        self._turn = 0
        self._guide_future = None
        self._dismissed = False
        self._hidden_reply = None
        self._voice = VoiceAudio()
        self._voice_settings = VoiceSettings.load()
        self._voice_active = self._voice_answered = self._reminding = False
        self._voice_stage: str | None = None
        self._last_reminder = float("-inf")
        self._last_proactive_voice_id: str | None = None
        self._proactive_context: str | None = None
        self._proactive_stage: str | None = None
        self._interactive_prompt_id: str | None = None
        self._pending_proactive: dict[str, Any] | None = None
        self._playing_proactive: dict[str, Any] | None = None
        self._proactive_confirmed: set[str] = set()
        self._proactive_dismissed: set[str] = set()
        self._proactive_attempts: dict[str, int] = {}
        self._released_at = None
        self._voice_text = ""
        self._release_timer = QTimer(self)
        self._release_timer.setInterval(15)
        self._release_timer.timeout.connect(self._check_release)
        self._progressive = ProgressiveTriggerState(reset_timeout_sec=45.0)
        self._cached_bundle: dict[str, Any] | None = None
        self._cached_tier_idx: int = -1
        self._preview_bundle: dict[str, Any] | None = None
        self._desired_tier_idx: int = 0
        self._last_altg_hint: dict[str, Any] | None = None
        self._bindings = load_hotkey_bindings(hotkeys_path)

        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._ws_thread: threading.Thread | None = None
        self._tray: QSystemTrayIcon | None = None
        self._knowledge_engine = FileKnowledgeEngine(games_dir=games_dir)
        self._latest_frame: TelemetryFrame | None = None

        self.hud = HudOverlayWindow(games_dir=games_dir)
        self.hud._pinned = bool(pinned)
        self.hud.voice_enabled = voice_enabled
        self.hud.set_bindings(self._bindings)
        self.hud.became_hidden.connect(self._on_hud_hidden)
        self.collectibles_hud = CollectiblesOverlayWindow(games_dir=games_dir)
        self.collectibles_hud.set_bindings(self._bindings)
        self.hud.include_in_capture = self.collectibles_hud.include_in_capture = include_in_capture
        self.quick_ask = QuickAskPopup()
        self.quick_ask.submitted.connect(self._on_quick_ask_submitted)

        self._native_windows = app.platformName() == "windows"
        hwnd = int(self.hud.winId()) if self._native_windows else None
        self.hotkey_mgr = Win32HotkeyManager(self._emit_hotkey_action, hwnd, native_enabled=self._native_windows)
        if not voice_enabled:
            self.hotkey_mgr.disabled_actions.add("voice_assistant")
        if self._native_windows:
            app.installNativeEventFilter(self.hotkey_mgr)
        # Complete native keyboard dispatch before creating or deleting Qt windows.
        self.hotkey_action_signal.connect(self._handle_hotkey_action, Qt.ConnectionType.QueuedConnection)

        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(30)
        self._fallback_timer.timeout.connect(self.hotkey_mgr.poll_fallback_hotkeys)
        self._load_game_hotkeys()

        self.games_loaded.connect(self._on_games_loaded)
        self.telemetry_received.connect(self._on_telemetry)
        self.event_received.connect(self._on_event)
        self.hud_hint_received.connect(self._on_ws_hud_hint)
        self.turn_event.connect(self._on_turn_event)

        if self._active_game_id:
            self._apply_game_theme(self._active_game_id)

        self.last_voice_metrics = {}
        self._asr_future = None
        if always_on:
            self.set_always_on(True)
        elif pinned:
            self._set_pinned(True, show_initial=True)
        self._setup_tray()
        safe_print(f"[hud] ready server={self.server_url} game={self._active_game_id}", flush=True)
        safe_print(f"[hud] hotkey_status={self._reg_status}", flush=True)

    def _set_pinned(self, pinned: bool, *, show_initial: bool = False) -> None:
        self._pinned = bool(pinned)
        self.hud._pinned = self._pinned
        if self._pinned:
            self.hud._ttl_timer.stop()
            self.hud._show_ttl_bar = False
            options = self._hud_options(self._active_game_id)
            if show_initial and options.get("status_line_extension") and not self._latest_frame:
                self.hud.set_live_status("等待游戏遥测...", accent_key=None)
            if show_initial and not self.hud.isVisible() and not self._hud_suppressed:
                self.hud.render_hint(
                    HudHint(
                        game_id=self._active_game_id or "default",
                        hint_level="direction",
                        title="引路人已就绪",
                        body=(
                            f"按 {self._bindings.progressive_guide} 获取指引 · "
                            f"{self._bindings.toggle_collectibles} 任务/收集 · "
                            f"{self._bindings.voice_assistant} 语音 · "
                            f"{self._bindings.fade_hint} 收起 · "
                            f"{self._bindings.toggle_always_on} 开关常显"
                        ),
                    ),
                    used_screen=False,
                )
        elif self.hud.isVisible() and not self.always_on:
            self.hud._ttl_timer.start()

    def _load_game_hotkeys(self) -> None:
        options = self._hud_options(self._active_game_id)
        defaults = options.get("hotkey_defaults")
        path = self._shared_hotkeys
        bindings = load_hotkey_bindings(path)
        if isinstance(defaults, dict) and defaults and self._active_game_id:
            game_path = path.with_suffix(f".{self._active_game_id}.json")
            if game_path.is_file():
                bindings = load_hotkey_bindings(game_path)
            else:
                merged = {**bindings.model_dump(), **{k: v for k, v in defaults.items() if k in HotkeyBindings.model_fields}}
                bindings = HotkeyBindings.model_validate(merged)
            path = game_path
        self.hotkeys_path = path
        self._bindings = bindings
        self._reload_hotkeys()
        self.hud.set_bindings(bindings)
        self.collectibles_hud.set_bindings(bindings)
        if self._tray is not None:
            self._setup_tray()

    def _reload_hotkeys(self) -> None:
        options = self._hud_options(self._active_game_id)
        aliases = options.get("hotkey_aliases") if isinstance(options.get("hotkey_aliases"), dict) else None
        self._reg_status = self.hotkey_mgr.reload(self._bindings, aliases)
        if self.hotkey_mgr.has_fallback_bindings:
            self._fallback_timer.start()
        else:
            self._fallback_timer.stop()

    def _standby(self):
        if self.always_on and not self._force_hidden:
            if not self._active_game_id:
                self.hud._game_badge.setText("引路人")
            self.hud.show_standby(self._last_zone_label, "预览" if self._manual_preview else "待命")

    def set_always_on(self, enabled):
        enabled = bool(enabled)
        self._force_hidden = self._dismissed = False
        self.hud.always_on = self.always_on = enabled
        self.hud._refresh_footer_text()
        if enabled:
            self.hud._ttl_timer.stop()
            self.hud._show_ttl_bar = False
            if not self.hud.isVisible():
                if self._hidden_reply:
                    reply, self._hidden_reply = self._hidden_reply, None
                    self._on_turn_event(*reply)
                else:
                    self._standby()
            else:
                self.hud.setWindowOpacity(0.98)
        elif self.hud.standby:
            self.hud.hide_with_fade()
        elif self.hud.isVisible() and not self._pinned:
            self.hud._show_ttl_bar = True
            self.hud._ttl_end_mono = time.monotonic() + self.hud._ttl_total_ms / 1000
            self.hud._ttl_timer.start()
        self.hud.update()
        if hasattr(self, "_act_always_on") and self._act_always_on is not None:
            self._act_always_on.blockSignals(True)
            self._act_always_on.setChecked(enabled)
            self._act_always_on.blockSignals(False)
        self.always_on_changed.emit(enabled)

    def set_capture(self, enabled):
        for window in (self.hud, self.collectibles_hud):
            window.include_in_capture = enabled
            _set_win32_clickthrough(int(window.winId()), enabled)

    def set_voice_enabled(self, enabled):
        if self.voice_enabled == enabled:
            return
        self.voice_enabled = self.hud.voice_enabled = enabled
        if enabled:
            self.hotkey_mgr.disabled_actions.discard("voice_assistant")
            if self._ws_thread:
                self._asr_future = self._voice.worker.submit(recognizer)
        else:
            self.hotkey_mgr.disabled_actions.add("voice_assistant")
            self._voice_stage = None
            self.hud.set_voice_phase(None)
            if self._voice_active:
                self._cancel_turn()
                self.hud.fade_hint()
        self._reload_hotkeys()
        self.hud.set_bindings(self._bindings)
        self.hud.reposition_to_target()
        self._setup_tray()

    def _reset_game_visibility(self):
        self._force_hidden = self._dismissed = False
        self._hidden_reply = None
        self._last_altg_hint = None

    def select_game(self, game_id: str, preview: bool = True):
        if game_id not in self._games_catalog:
            raise ValueError("Unknown game")
        seen, live = self._live_frames.get(game_id, (0, None))
        if live and time.monotonic() - seen < 5:
            frame = live
        else:
            frame = self._fixtures.get(game_id) if preview else None
            if frame is None and preview:
                import json
                entry_path = self._games_catalog[game_id].get("path")
                game_root = Path(entry_path) if entry_path else (self._knowledge_engine.games_dir / game_id)
                path = game_root / "fixtures/demo_replay.json"
                if path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8"))
                    sample = validate_telemetry_dict(data)
                    if sample.game_id != game_id or not sample.source or sample.source.adapter != "demo_replay":
                        raise ValueError("Invalid game preview")
                    self._fixtures[game_id] = frame = data
        self._cancel_turn()
        self._clear_bundle()
        if self._active_game_id != game_id:
            self._reset_game_visibility()
        else:
            self._force_hidden = self._dismissed = False
        if frame:
            self._on_telemetry(frame, selected=True)
        else:
            self._active_game_id = game_id
            self._selected_waypoint = None
            self._pending_waypoint = None
            self._pending_waypoint_session = None
            self.hud.set_objective_nav(None)
            if self._waypoint_picker is not None:
                self._waypoint_picker.reject()
            self._load_game_hotkeys()
            self._last_zone_label = self._latest_frame = self._last_altg_hint = None
            self._apply_game_theme(game_id)
            self._refresh_collectibles_hud()
        self._manual_preview = frame is not live or live is None
        if self.always_on:
            self._standby()
        else:
            self.hud.render_hint(HudHint(game_id=game_id, title=self.hud._game_badge.text(),
                                 body="按快捷键或点击主界面查看指引"), zone_label=self._last_zone_label)

    def reload_catalog(self, changed_id=None) -> None:
        from core.adapter_base import default_game_id
        self._games_catalog = discover_manifests(self.games_dir)
        self._fixtures.clear()
        self._knowledge_engine.invalidate_pack()
        for gid in list(self._live_frames):
            if gid == changed_id or gid not in self._games_catalog:
                self._live_frames.pop(gid, None)
        if self._active_game_id not in self._games_catalog or self._active_game_id == changed_id:
            target = (self._active_game_id if self._active_game_id in self._games_catalog
                      else default_game_id(self._games_catalog))
            self._reset_game_visibility()
            self.quick_ask.reset_context()
            self._latest_frame = None
            self._active_game_id = None
            if target:
                self.select_game(target, preview=True)
            else:
                self._cancel_turn()
                self._clear_bundle()
                self.hud.hide_with_fade()
        if self._tray is not None:
            self._setup_tray()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray is not None:
            self._tray.hide()
            self._tray.deleteLater()
            self._tray = None
        tray = QSystemTrayIcon(_build_tray_icon(self.hud._theme.accent), self)
        tray.setToolTip("引路人 · 无缝实时攻略 HUD")
        menu = self._tray_menu = QMenu()

        act_prog = QAction(f"本地渐进引导 ({self._bindings.progressive_guide})", menu)
        act_prog.triggered.connect(lambda: self._handle_hotkey_action("progressive_guide"))
        act_col = QAction(f"全收集导航浮窗 ({self._bindings.toggle_collectibles})", menu)
        act_col.triggered.connect(lambda: self._handle_hotkey_action("toggle_collectibles"))
        act_always = QAction(f"常显模式 ({self._bindings.toggle_always_on})", menu)
        act_always.setCheckable(True)
        act_always.setChecked(self.always_on)
        act_always.toggled.connect(lambda checked: self.set_always_on(checked))
        self._act_always_on = act_always
        act_pin = QAction("常驻显示（不自动隐藏）", menu)
        act_pin.setCheckable(True)
        act_pin.setChecked(self._pinned)
        act_pin.toggled.connect(lambda checked: self._set_pinned(checked))
        act_hk = QAction("热键设置...", menu)
        act_hk.triggered.connect(self._open_hotkey_settings)

        theme_menu = QMenu("预览游戏主题", menu)
        for gid, info in sorted(self._games_catalog.items()):
            manifest = info.get("manifest") or {}
            label = str(manifest.get("display_name") or gid)
            act = QAction(label, theme_menu)
            act.triggered.connect(lambda _checked=False, g=gid: self._preview_theme(g))
            theme_menu.addAction(act)

        act_quit = QAction("退出 HUD", menu)
        act_quit.triggered.connect(self.shutdown)

        menu.addAction(act_prog)
        menu.addAction(act_col)
        voice = menu.addMenu(f"语音助手（按住 {self._bindings.voice_assistant}）")
        voice.setEnabled(self.voice_enabled)
        group = QActionGroup(voice)
        for name, label in (
            ("auto", "跟随性格自动切换（4 音色）"),
            ("warm_friend", "小引 · 暖心老友"),
            ("tactical_coach", "阿策 · 冷静战术参谋"),
            ("banter_buddy", "乐乐 · 幽默开黑搭子"),
            ("concise_wiki", "简简 · 极简干货百科"),
            ("local", "Windows 本地离线语音"),
        ):
            action = voice.addAction(label)
            action.setCheckable(True)
            action.setChecked(self._voice_settings.voice_id == name)
            group.addAction(action)
            action.triggered.connect(lambda _, value=name: self._voice_option("voice_id", value))
        voice.addSeparator()
        for key, label in (("auto_screen", "按需读取一帧前台游戏画面"), ("reminders", "低生命值语音提醒")):
            action = voice.addAction(label)
            action.setCheckable(True)
            action.setChecked(getattr(self._voice_settings, key))
            action.toggled.connect(lambda checked, field=key: self._voice_option(field, checked))
        voice.addAction("播报时降低游戏音量…").triggered.connect(self._choose_duck)
        menu.addAction(f"收起主提示 ({self._bindings.fade_hint})").triggered.connect(
            lambda: self._handle_hotkey_action("fade_hint"))
        menu.addAction(act_always)
        menu.addAction(act_pin)
        menu.addSeparator()
        menu.addAction(act_hk)
        menu.addMenu(theme_menu)
        menu.addSeparator()
        menu.addAction(act_quit)

        if self.desktop is not None:
            self.desktop.attach_tray(tray, menu, act_quit)
        self.tray_menu_created.emit(menu)
        tray.setContextMenu(menu)
        tray.show()
        self._tray = tray

    def _voice_option(self, key, value):
        self._voice_settings = self._voice_settings.model_copy(update={key: value})
        try:
            self._voice_settings.save()
        except OSError:
            self._tray.showMessage("语音助手", "设置仅在本次运行生效，无法写入配置文件")

    def _choose_duck(self):
        value, ok = QInputDialog.getInt(None, "游戏音量", "播报时降低的百分比（0 关闭）",
                                        self._voice_settings.duck_percent, 0, 100, 5)
        if ok:
            self._voice_option("duck_percent", value)

    def _preview_theme(self, game_id: str) -> None:
        if self.desktop:
            self.desktop.choose(game_id)
            return
        self._apply_game_theme(game_id)
        self.hud.render_hint(
            HudHint(
                game_id=game_id,
                hint_level="direction",
                title="主题预览",
                body="当前 HUD 配色、字体层级与锚点已按该游戏 ui_theme.json 实时切换。",
                direction_deg=32.0,
                ttl_sec=10.0,
            ),
            used_screen=False,
        )

    def _open_hotkey_settings(self) -> None:
        dlg = HotkeySettingsDialog(self._bindings, self._reg_status)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_bindings = dlg.result_bindings()
            self._bindings = new_bindings
            save_hotkey_bindings(new_bindings, self.hotkeys_path)
            self._reload_hotkeys()
            self.hud.set_bindings(new_bindings)
            self.collectibles_hud.set_bindings(new_bindings)
            self._setup_tray()
            print(f"[hud] hotkey_reloaded={self._reg_status}", flush=True)

    def _hud_options(self, game_id: str | None) -> dict[str, Any]:
        if not game_id:
            return {}
        manifest = (self._games_catalog.get(game_id) or {}).get("manifest") or {}
        opts = manifest.get("hud")
        return opts if isinstance(opts, dict) else {}

    def _apply_game_theme(self, game_id: str) -> None:
        info = self._games_catalog.get(game_id) or {}
        manifest = info.get("manifest") or {}
        ui_theme = info.get("ui_theme")
        display_name = str((manifest.get("desktop") or {}).get("title") or manifest.get("display_name") or game_id)
        tier_labels = (manifest.get("hud") or {}).get("tier_labels")
        self.hud._tier_label_overrides = dict(tier_labels) if isinstance(tier_labels, dict) else {}
        self.hud.apply_theme(game_id, ui_theme, display_name=display_name)
        self.collectibles_hud.apply_theme(game_id, ui_theme)
        self.quick_ask.set_theme(game_id, self.hud._theme, tier_labels=tier_labels if isinstance(tier_labels, dict) else None)
        self.quick_ask.set_include_screen(bool(manifest.get("quick_ask_include_screen", True)))
        self._voice.configure_vocabulary(manifest.get("voice_vocabulary"))
        if self._tray is not None:
            self._tray.setIcon(_build_tray_icon(self.hud._theme.accent))

    def _compute_collectibles_snapshot(self) -> CollectibleNavSnapshot | None:
        frame = self._latest_frame
        if frame is None:
            return None
        pack = self._knowledge_engine.load_pack(frame.game_id)
        static_pois = None
        radius = self._hud_options(frame.game_id).get("static_collectible_radius")
        if isinstance(radius, (int, float)) and radius > 0 and frame.pose and frame.pose.position:
            pos = frame.pose.position
            chapter = frame.region.chapter if frame.region and isinstance(frame.region.chapter, int) else None
            r2 = float(radius) ** 2
            static_pois = [
                poi
                for poi in pack.pois
                if (chapter is None or poi.chapter is None or poi.chapter <= chapter)
                and ((poi.position.x - pos.x) ** 2 + (poi.position.y - pos.y) ** 2 + (poi.position.z - pos.z) ** 2) <= r2
            ]
        return build_collectible_navigation(
            frame,
            collectible_kinds=pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
            static_pois=static_pois,
        )

    def _compute_supplies_snapshot(self) -> CollectibleNavSnapshot | None:
        frame = self._latest_frame
        if frame is None:
            return None
        pack = self._knowledge_engine.load_pack(frame.game_id)
        self.hud._valuable_kinds = {k.strip().lower() for k in pack.config.valuable_kinds if k.strip()}
        self.hud._priority_supply_kinds = {k.strip().lower() for k in pack.config.priority_supply_kinds if k.strip()}
        return build_supply_navigation(
            frame,
            supply_kinds=pack.config.supply_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
            max_items=6,
            valuable_kinds=pack.config.valuable_kinds,
            priority_kinds=pack.config.priority_supply_kinds,
        )

    def _active_zone_divisor(self) -> int | None:
        gid = self._latest_frame.game_id if self._latest_frame is not None else self._active_game_id
        if not gid:
            return None
        try:
            return self._knowledge_engine.load_pack(gid).config.zone_group_divisor
        except Exception:
            return None

    def _refresh_collectibles_hud(self) -> None:
        frame = self._latest_frame
        if frame is not None:
            options = self._hud_options(frame.game_id)
            briefing_key = options.get("briefing_extension")
            in_mission = bool(frame.objective or (frame.session and frame.session.mode == "mission"))
            if briefing_key and in_mission:
                briefing_body = str((frame.extensions or {}).get(briefing_key) or "").strip()
                badge = (
                    frame.objective.current_text
                    if frame.objective and frame.objective.current_text
                    else self._last_zone_label
                )
                self.collectibles_hud.render_briefing(
                    briefing_body or str(options.get("briefing_empty_text") or "当前任务暂无简报。"),
                    badge_label=badge,
                    title=str(options.get("briefing_title") or "任务简报"),
                    footer_label=str(options.get("briefing_footer") or "关闭 · 当前任务简报"),
                    tag_styles=options.get("briefing_tag_tones"),
                )
                return
        snap = self._compute_collectibles_snapshot()
        self.collectibles_hud.render_snapshot(snap)

    def _set_hud_suppressed(self, suppressed: bool) -> None:
        if suppressed == self._hud_suppressed:
            return
        safe_print(f"[hud] {time.strftime('%H:%M:%S')} suppressed={suppressed}", flush=True)
        self._hud_suppressed = suppressed
        if suppressed:
            if self._voice_active:
                self._cancel_turn()
            self._voice_stage = None
            self.hud.set_voice_phase(None)
            self._resume_hud = self.hud.isVisible()
            self._resume_collectibles |= self.collectibles_hud.isVisible()
            self.hud.hide()
            self.collectibles_hud.hide()
            if self._waypoint_picker is not None:
                self._waypoint_picker.reject()
            if self.quick_ask.isVisible():
                self.quick_ask.close_and_return_focus()
        elif self._resume_hud:
            self._resume_hud = False
            if not self.hud.isVisible():
                self.hud.toggle_visibility()

    def _expire_frame(self) -> None:
        safe_print(f"[hud] {time.strftime('%H:%M:%S')} telemetry_timeout suppressed={self._hud_suppressed}", flush=True)
        self._last_altg_hint = None
        self._cancel_turn()
        self._clear_bundle()
        self._latest_frame = None
        self._latest_nav_payload = None
        self._last_zone_label = None
        if self._auto is not None:
            if hasattr(self._auto, "cancel"):
                self._auto.cancel()
            clear_fn = getattr(self._auto, "clear_frame", None)
            if callable(clear_fn):
                clear_fn()
            elif hasattr(self._auto, "_latest_frame"):
                self._auto._latest_frame = None
        if self._hud_suppressed:
            self._set_hud_suppressed(False)
        if self.collectibles_hud.isVisible():
            self._refresh_collectibles_hud()
            self._resume_collectibles = True
            self.collectibles_hud.hide()
        self.hud.set_objective_nav(None)
        if self._pinned:
            options = self._hud_options(self._active_game_id)
            if options.get("status_line_extension") or options.get("status_chips_extension"):
                self.hud.set_live_status("遥测已离线 · 等待重连", accent_key=None, chips=None, signal_key=None)
            self.collectibles_hud.set_accent_colors(None, signal_key=None)
            return
        if not self.always_on:
            self.hud.hide()
        elif self.hud.isVisible():
            self.hud.set_live_status("遥测暂不可用 · 已降级为纯画面 / 本地百科陪伴", accent_key=None, chips=None, signal_key=None)
        self.hud._compass.set_bearing(None)

    def _discard_guide(self) -> None:
        self._guide_generation += 1
        self._cancel_turn()
        self._clear_bundle()
        self._request_in_flight = False
        self._active_tier_idx = -1
        self._last_tier_wp = None
        self._tier_wp_session = None
        self._tier_wp_token = None
        self._tier_wp_status = "idle"
        self._tier_wp_tier_idx = None
        self._progressive.reset()
        self.hud.render_hint(
            HudHint(
                game_id=self._active_game_id or "guide",
                title="引路人",
                body=f"按 {self._bindings.progressive_guide} 获取当前指引，按 {self._bindings.voice_assistant} 语音提问。",
            ),
            show=self.hud.isVisible(),
        )

    def _item_key(self):
        frame = self._latest_frame
        if frame is None:
            return None
        try:
            pack = self._knowledge_engine.load_pack(frame.game_id)
        except (OSError, ValueError):
            return None
        return completed_item_ids(frame, pack.pickups, pack.config.zone_group_divisor) & pack.tracked_items

    def _clear_bundle(self) -> None:
        if self._bundle_pending:
            self._turn += 1  # Ignore already queued results from the previous context.
            if self._guide_future:
                self._guide_future.cancel()
                self._guide_future = None
            self._request_in_flight = self._bundle_pending = False
        self._bundle_items = None
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0

    def _navigation(self) -> dict[str, Any]:
        return {
            "supplies_nav": self._compute_supplies_snapshot(),
            "collectibles_nav": self._compute_collectibles_snapshot(),
            "hide_collectible_missables": self.collectibles_hud.isVisible(),
            "zone_group_divisor": self._active_zone_divisor(),
        }

    def _on_hud_hidden(self) -> None:
        self._clear_bundle()
        self._progressive.reset()
        if self.always_on and not self._force_hidden:
            QTimer.singleShot(0, self._restore_standby)
        safe_print("[hud] hidden -> cache_cleared (next Alt+G starts fresh from L1)", flush=True)

    def _restore_standby(self):
        if not self.hud.isVisible() and not self._stop_event.is_set():
            self._standby()

    def _build_instant_local_bundle(self, game_id: str) -> dict[str, Any] | None:
        frame = self._latest_frame
        if frame is None or frame.game_id != game_id:
            return None
        try:
            advice = build_local_advisory(frame, games_dir=self._knowledge_engine.games_dir)
            if advice:
                return advice.bundle(frame)
            ext = frame.extensions or {}
            local_spec = self._hud_options(game_id).get("local_hints")
            if isinstance(local_spec, dict) and ext.get(local_spec.get("requires", "")):
                title = str(ext.get(local_spec.get("title", "")) or "")
                title_dir = str(ext.get(local_spec.get("title_direction", "")) or title)
                l1 = str(ext.get(local_spec.get("direction_override", "")) or ext.get(local_spec.get("direction", "")) or "")
                l2 = str(ext.get(local_spec.get("approach", "")) or "")
                l3 = str(ext.get(local_spec.get("walkthrough", "")) or "")
                if title and l1 and l2 and l3:
                    bearing = ext.get(local_spec.get("bearing", ""))
                    bearing_val = float(bearing) if isinstance(bearing, (int, float)) and not isinstance(bearing, bool) else None
                    return {
                        "game_id": game_id,
                        "session_id": game_id,
                        "lock_local": True,
                        "tiers": {
                            "direction": {
                                "hud_hint": HudHint(game_id=game_id, hint_level="direction", title=title_dir, body=l1, direction_deg=bearing_val).model_dump(mode="json"),
                                "follow_up_prompt": f"再按 {self._bindings.progressive_guide} 查看战术思路 (L2)",
                            },
                            "approach": {
                                "hud_hint": HudHint(game_id=game_id, hint_level="approach", title=title, body=l2, direction_deg=bearing_val).model_dump(mode="json"),
                                "follow_up_prompt": f"再按 {self._bindings.progressive_guide} 查看分步解法 (L3)",
                            },
                            "walkthrough": {
                                "hud_hint": HudHint(game_id=game_id, hint_level="walkthrough", title=title, body=l3, direction_deg=bearing_val).model_dump(mode="json"),
                                "follow_up_prompt": None,
                            },
                        },
                        "target_poi_id": None,
                        "spatial_anchors": {},
                        "used_screen": False,
                        "capture_info": None,
                        "llm_metrics": {"latency_ms": 0, "total_tokens": 0, "source": "local_hints"},
                        "context_summary": {"zone_display_name": self._last_zone_label},
                    }
            frame_adv = FrameLocalAdvisory.from_frame(frame)
            if frame_adv is not None:
                return {
                    "game_id": game_id,
                    "session_id": game_id,
                    "lock_local": True,
                    "tiers": {
                        lvl: {
                            "hud_hint": frame_adv.hint(game_id, lvl).model_dump(mode="json"),
                            "follow_up_prompt": None if lvl == "walkthrough" else f"再按 {self._bindings.progressive_guide} 查看下一层",
                        }
                        for lvl in TIERS
                    },
                    "target_poi_id": None,
                    "spatial_anchors": {},
                    "used_screen": False,
                    "capture_info": None,
                    "llm_metrics": {"latency_ms": 0, "total_tokens": 0, "source": "local_advisory"},
                    "context_summary": {"zone_display_name": self._last_zone_label},
                }
            ctx_l1 = self._knowledge_engine.build_context(frame, hint_level="direction")
        except Exception:
            return None
        if not (ctx_l1.get("active_story_node") or ctx_l1.get("matched_cards") or ctx_l1.get("matched_enemies")):
            return None
        sug_l1 = ctx_l1.get("suggested_hud_hint")
        if not isinstance(sug_l1, dict) or not sug_l1.get("title") or not sug_l1.get("body"):
            return None

        from core.guide_agent import LlmGuideAgent, _collect_spatial_anchors

        prog_kinds = {"key_item", "puzzle"}
        try:
            cfg = self._knowledge_engine.load_pack(game_id).config
            prog_kinds = {
                str(k).strip().lower()
                for k in [*(cfg.progression_item_kinds or []), *(cfg.priority_supply_kinds or [])]
                if str(k).strip()
            } or prog_kinds
        except Exception:
            pass
        all_anchors = _collect_spatial_anchors(ctx_l1, frame, progression_kinds=prog_kinds)
        target_poi_id = ctx_l1.get("suggested_target_poi_id")
        if not isinstance(target_poi_id, str) or target_poi_id not in all_anchors:
            target_poi_id = None
        spatial_anchors = (
            {target_poi_id: all_anchors[target_poi_id].model_dump(mode="json")}
            if target_poi_id
            else {}
        )

        follow_ups: dict[HintLevel, str | None] = {
            "direction": f"再按 {self._bindings.progressive_guide} 查看战术思路 (L2)",
            "approach": f"再按 {self._bindings.progressive_guide} 查看分步解法 (L3)",
            "walkthrough": None,
        }
        tiers: dict[str, Any] = {}
        for level, follow_up in follow_ups.items():
            ctx = ctx_l1 if level == "direction" else self._knowledge_engine.build_context(frame, hint_level=level)
            tier = LlmGuideAgent.local_tier(game_id, level, ctx, follow_up, default_hint=sug_l1)
            tiers[level] = tier.model_dump(mode="json")

        return {
            "game_id": game_id,
            "session_id": game_id,
            "tiers": tiers,
            "target_poi_id": target_poi_id,
            "spatial_anchors": spatial_anchors,
            "used_screen": False,
            "capture_info": None,
            "llm_metrics": {"latency_ms": 0, "total_tokens": 0},
            "context_summary": {
                "zone_display_name": ctx_l1.get("zone_display_name"),
            },
        }

    def _emit_hotkey_action(self, action: str) -> None:
        self.hotkey_action_signal.emit(action)

    def _cancel_turn(self):
        self._turn += 1
        self._playing_proactive = None
        self._release_timer.stop()
        self._voice.cancel()
        if self._guide_future:
            self._guide_future.cancel()
            self._guide_future = None
        self._bundle_pending = False
        self._voice_active = self._request_in_flight = self._reminding = False
        self._voice_stage = None
        self.hud.set_voice_phase(None)
        self._hidden_reply = None

    def _check_release(self):
        if not hotkey_held(self._bindings.voice_assistant):
            self._release_timer.stop()
            self._released_at = time.monotonic()
            self._voice.release.set()

    def _queue_proactive(self, cue: Any, context: str | None, *, valid: bool, stage: str | None = None) -> None:
        if stage is not None and stage != self._proactive_stage:
            self._pending_proactive = None
            # A silent new stage invalidates in-flight automatic speech too.
            # PTT owns its turn and must never be canceled by telemetry.
            if cue is None and self._playing_proactive is not None and self._reminding:
                self._cancel_turn()
        self._proactive_stage = stage
        if not valid or context != self._proactive_context:
            self._pending_proactive = None
            self._proactive_confirmed.clear()
            self._proactive_dismissed.clear()
            self._proactive_attempts.clear()
            if self._playing_proactive is not None:
                self._cancel_turn()
            self._playing_proactive = None
            self._proactive_context = context if valid else None
        if not valid:
            return
        if (isinstance(cue, dict) and isinstance(cue.get("id"), str) and cue["id"]
                and isinstance(cue.get("text"), str) and cue["text"].strip()
                and cue.get("context") == context
                and cue["id"] not in self._proactive_confirmed
                and cue["id"] not in self._proactive_dismissed
                and self._proactive_attempts.get(cue["id"], 0) < 2
                and (self._playing_proactive or {}).get("id") != cue["id"]):
            self._pending_proactive = dict(cue)
            self._pending_proactive["_stage"] = stage
            # Only preempt an automatic normal prompt; user push-to-talk always wins.
            if (cue.get("priority") == "urgent" and self._playing_proactive is not None
                    and self._playing_proactive.get("priority") != "urgent" and self._reminding):
                self._cancel_turn()
                self._playing_proactive = None
        self._consume_proactive()

    def _consume_proactive(self) -> None:
        cue = self._pending_proactive
        if (cue is None or not self.voice_enabled or self._voice_active or self._request_in_flight
                or self._loop is None or not self._active_game_id
                or self._hud_suppressed or cue.get("context") != self._proactive_context):
            return
        if cue.get("_stage") != self._proactive_stage:
            self._pending_proactive = None
            return
        if cue["id"] in self._proactive_confirmed or self._proactive_attempts.get(cue["id"], 0) >= 2:
            self._pending_proactive = None
            return
        self._pending_proactive = None
        self._playing_proactive = cue
        self._proactive_attempts[cue["id"]] = self._proactive_attempts.get(cue["id"], 0) + 1
        self._start_voice(reminder=True, speak_text=cue["text"].strip()[:160])

    def _start_voice(self, reminder=False, speak_text: str | None = None):
        if not self.voice_enabled:
            return
        gid = self._active_game_id
        if not gid or self._loop is None:
            if not reminder:
                self._on_ask_failed("请先连接游戏与攻略服务")
            return
        if not reminder:
            self._cancel_turn()
            self._interactive_prompt_id = None
        self.last_voice_metrics = {}
        self._voice_active, self._voice_answered, self._reminding = True, False, bool(reminder or speak_text)
        if not reminder and not speak_text:
            self._dismissed = False
            self._clear_bundle()
            self._released_at = None
            self._voice_text = ""
            self._release_timer.start()
            self._on_turn_event(self._turn, "opening", "请稍候，麦克风就绪后开始说话")
        manifest = (self._games_catalog.get(gid) or {}).get("manifest") or {}
        processes = (manifest.get("window_capture") or {}).get("process_names") or []
        recent_hud_hint = None
        if not reminder and not speak_text and self._last_altg_hint and self._last_altg_hint.get("game_id") == gid:
            lvl_tag = {"direction": "L1", "approach": "L2", "walkthrough": "L3"}.get(
                str(self._last_altg_hint.get("hint_level") or ""), "HUD"
            )
            h_title = str(self._last_altg_hint.get("title") or "").strip()
            h_body = str(self._last_altg_hint.get("body") or "").strip()
            if h_body:
                recent_hud_hint = f"[{lvl_tag} · {h_title}] {h_body}"[:300]
        turn = self._turn
        self._voice.start(
            self._loop,
            self.server_url,
            gid,
            self._voice_settings,
            processes,
            lambda kind, value: self.turn_event.emit(turn, kind, value),
            bool(reminder or speak_text),
            recent_hud_hint=recent_hud_hint,
            speak_text=speak_text,
            prompt_id=(self._playing_proactive or {}).get("id") if speak_text else None,
            prompt_context=(self._playing_proactive or {}).get("context") if speak_text else None,
        )

    def _on_turn_event(self, turn, kind, value):
        if turn != self._turn:
            return
        if kind == "answer" and not self._reminding and isinstance(value, dict):
            summary = value.get("context_summary") or {}
            context = summary.get("spoken_prompt_context")
            if context and context != self._proactive_context:
                self._pending_proactive = None
                self._proactive_confirmed.clear()
                self._proactive_dismissed.clear()
                self._proactive_attempts.clear()
                self._proactive_context = context
            self._interactive_prompt_id = summary.get("spoken_prompt_id")
            if self._interactive_prompt_id and self._voice_stage == "playing":
                self._proactive_confirmed.add(self._interactive_prompt_id)
        if kind == "playing" and self._interactive_prompt_id and not self._reminding:
            self._proactive_confirmed.add(self._interactive_prompt_id)
        if self._voice_active and self._released_at and not self._reminding:
            elapsed = max(0, round(1000 * (time.monotonic() - self._released_at)))
            if kind == "thinking":
                self.last_voice_metrics["asr_ms"] = elapsed
            if kind == "done":
                self.last_voice_metrics["total_ms"] = elapsed
        if kind == "playing" and self._playing_proactive is not None:
            key = self._playing_proactive["id"]
            self._proactive_confirmed.add(key)
            self._last_proactive_voice_id = key
        if kind == "done":
            cue = self._playing_proactive
            self._playing_proactive = None
            if (cue is not None and cue["id"] not in self._proactive_confirmed
                    and self._proactive_attempts.get(cue["id"], 0) < 2
                    and self._pending_proactive is None and cue.get("context") == self._proactive_context
                    and cue.get("_stage") == self._proactive_stage):
                self._pending_proactive = cue
            self._voice_active = self._reminding = False
            self._voice_stage = None
            self.hud.set_voice_phase(None)
            self._release_timer.stop()
            QTimer.singleShot(0, self._consume_proactive)
            return
        if kind == "metrics":
            self.last_voice_metrics.update(value)
            print(f"[voice] turn={turn} " + " ".join(f"{k}={v}" for k, v in value.items()), flush=True)
            return
        if self._reminding:
            return
        if kind == "text_delta":
            self._voice_text += value
            if self._voice_stage != "playing":
                self._voice_stage = "thinking"
            if not self._dismissed:
                self.hud.set_voice_phase(self._voice_stage)
                if self.hud._title_label.text() == "正在回答…":
                    self.hud._title_label.setText("实时指引")
                self.hud._body_label.setText(html.escape(self._voice_text))
                self.hud.adjustSize()
                self.hud.reposition_to_target()
            return
        if self._voice_active and self._released_at and kind in ("thinking", "answer", "playing"):
            stage = {"thinking": "asr_done", "answer": "text_ready", "playing": "first_audio_write"}[kind]
            now = value if kind == "playing" else time.monotonic()
            print(f"[voice] turn={turn} {stage}_ms={round(1000 * (now - self._released_at))}", flush=True)
        if kind == "playing":
            self._voice_stage = "playing"
            if not self._dismissed:
                self.hud.set_voice_phase("playing")
            return
        if kind in ("answer", "bundle", "error"):
            self._request_in_flight = False
            if kind == "error" and self._voice_active and self._voice_answered:
                if not self._dismissed:
                    self.hud._footer_label.setText(value)
                    self.hud._footer_label.show()
                    self.hud.reposition_to_target()
                return
            if kind == "error":
                self._voice_stage = None
                self.hud.set_voice_phase(None)
            self._voice_answered = kind == "answer"
            if self._dismissed:
                self._hidden_reply = (turn, kind, value)
                return
            {"answer": self._on_ask_finished, "bundle": self._on_bundle_finished,
             "error": self._on_ask_failed}[kind](value)
            if kind == "answer" and self._voice_stage == "playing" and not self._dismissed:
                self.hud.set_voice_phase("playing")
        elif not self._dismissed:
            if kind == "cancel":
                self._voice_stage = None
                self.hud.set_voice_phase(None)
                self.hud.fade_hint()
            else:
                next_stage = {"opening": "opening", "partial": "listening", "thinking": "thinking"}.get(kind)
                if next_stage and self._voice_stage != "playing":
                    self._voice_stage = next_stage
                self.hud.show_loading("direction", html.escape(value))
                self.hud._tier_badge.setText("语音")
                self.hud._title_label.setText(
                    {"opening": "准备中…", "partial": "正在听…", "thinking": "正在回答…"}[kind])
                if self._voice_stage:
                    self.hud.set_voice_phase(self._voice_stage)
        elif kind == "cancel":
            self._voice_stage = None
            self.hud.set_voice_phase(None)

    def _open_waypoint_picker(self) -> bool:
        frame = self._latest_frame
        if not frame or frame.objective or (frame.session and frame.session.mode == "mission"):
            return False
        if not self._hud_options(frame.game_id).get("waypoint_picker"):
            return False
        ext = frame.extensions or {}
        session = ext.get("waypoint_session")
        snapshot = self._compute_collectibles_snapshot()
        if not session or not snapshot or not snapshot.items:
            return False
        pack = self._knowledge_engine.load_pack(frame.game_id)
        picker = WaypointPicker(
            snapshot,
            pack.pois,
            str(ext.get("waypoint_note") or ""),
            self.hud._theme.accent.name(),
            theme=self.hud._theme.snapshot_for_picker(),
        )
        self._waypoint_picker = picker
        area = _resolve_game_logical_rect(frame.game_id, self.games_dir)
        picker.resize(min(450, area.width()), min(550, area.height() - 32))
        picker.move(area.center() - picker.rect().center())

        def finished(_result: int) -> None:
            self._waypoint_picker = None
            picker.deleteLater()
            if self._hud_suppressed or self._active_game_id != frame.game_id:
                return
            _restore_game_focus(frame.game_id)
            if picker.passive:
                self._refresh_collectibles_hud()
                self.collectibles_hud.show_nav()
                return
            point = picker.choice
            if not point:
                return
            current = self._latest_frame
            live = (current.extensions or {}) if current else {}
            if (current is None or current.game_id != frame.game_id
                    or current.objective or (current.session and current.session.mode == "mission")
                    or live.get("waypoint_session") != session
                    or point.poi_id in (live.get("collected_item_ids") or [])):
                self._waypoint_message("点位状态已变化，请重新选择。")
                return
            try:
                token = request_waypoint(session, point)
            except (OSError, ValueError):
                self._waypoint_message("导航请求写入失败，请检查本机临时目录。")
                return
            self._pending_waypoint = (token, point)
            self._pending_waypoint_session = session
            QTimer.singleShot(15500, lambda tok=token: self._waypoint_timeout(tok))
            self._waypoint_message(f"正在向游戏发送「{point.name}」导航点…")

        picker.finished.connect(finished)
        picker.show()
        picker.raise_()
        picker.activateWindow()
        return True

    def _current_source_session(self) -> str | None:
        frame = self._latest_frame
        if frame is None:
            return None
        ext = frame.extensions or {}
        raw_sid = ext.get("source_session") or ext.get("waypoint_session")
        return raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None

    def _current_live_scope(self) -> str | None:
        frame = self._latest_frame
        if frame is None:
            return None
        sc = guide_scope(frame)
        return sc.strip() if isinstance(sc, str) and sc.strip() else None

    def _waypoint_message(self, body: str) -> None:
        if not self._hud_suppressed and self._active_game_id:
            self.hud.render_hint(HudHint(game_id=self._active_game_id, title="地图导航", body=body, ttl_sec=6))

    def _waypoint_timeout(self, token: str) -> None:
        if self._pending_waypoint and self._pending_waypoint[0] == token:
            self._pending_waypoint = None
            self._pending_waypoint_session = None
            self._waypoint_message("游戏尚未确认。回到自由探索后请重新选择。")

    def _write_tier_waypoint(self, session: str, x: float, y: float, *, user_initiated: bool = False) -> str | None:
        sig = (session, round(float(x), 1), round(float(y), 1))
        if self._last_tier_wp == sig:
            if self._tier_wp_status in ("pending", "confirmed"):
                return None
            if self._tier_wp_status in ("rejected", "timeout") and not user_initiated:
                return None
        elif not user_initiated:
            return None
        try:
            token = write_waypoint_coords(session, float(x), float(y), allow_mission=True)
            self._last_tier_wp = sig
            self._tier_wp_session = session
            self._tier_wp_token = token
            self._tier_wp_status = "pending"
            self._tier_wp_tier_idx = self._active_tier_idx
            QTimer.singleShot(15500, lambda tok=token: self._tier_waypoint_timeout(tok))
            return token
        except (OSError, ValueError):
            return None

    def _tier_waypoint_timeout(self, token: str) -> None:
        if self._tier_wp_token == token and self._tier_wp_status == "pending":
            self._tier_wp_status = "timeout"
            self._tier_wp_token = None
            if self._tier_wp_tier_idx is not None and self._active_tier_idx == self._tier_wp_tier_idx:
                self._waypoint_message("L3 导航请求超时未确认，可再次按 Alt+G 切至 L3 重试。")

    def _waypoint_reply(self, receipt: str | None, *, session: str | None = None) -> None:
        if not receipt:
            return
        resolved_session = session.strip() if isinstance(session, str) and session.strip() else None
        if resolved_session is None:
            resolved_session = self._current_source_session()
        if (
            self._tier_wp_token
            and self._tier_wp_status == "pending"
            and (self._tier_wp_session is None or resolved_session == self._tier_wp_session)
            and receipt in (f"sent:{self._tier_wp_token}", f"rejected:{self._tier_wp_token}")
        ):
            receipt_key = (self._tier_wp_session or resolved_session, receipt)
            if receipt_key in self._consumed_tier_receipts:
                return
            self._consumed_tier_receipts.add(receipt_key)
            self._tier_wp_token = None
            if receipt.startswith("sent:"):
                self._tier_wp_status = "confirmed"
            else:
                self._tier_wp_status = "rejected"
                if self._tier_wp_tier_idx is not None and self._active_tier_idx == self._tier_wp_tier_idx:
                    self._waypoint_message("游戏当前未接受 L3 导航请求，可稍后再次按 Alt+G 切至 L3 重试。")
            safe_print(f"[hud] {time.strftime('%H:%M:%S')} tier_waypoint={receipt.split(':')[0]}", flush=True)
            return
        if not self._pending_waypoint:
            return
        token, point = self._pending_waypoint
        if resolved_session != self._pending_waypoint_session:
            return
        if receipt not in (f"sent:{token}", f"rejected:{token}"):
            return
        self._pending_waypoint = None
        self._pending_waypoint_session = None
        safe_print(f"[hud] {time.strftime('%H:%M:%S')} waypoint={receipt.split(':')[0]}", flush=True)
        if receipt.startswith("sent:"):
            self._selected_waypoint = (resolved_session, point)
            self._selected_waypoint_collected = False
            self._waypoint_message(f"已向游戏发送「{point.name}」路点。{point.summary or '请沿地图路线前往附近。'}")
            self._apply_objective_nav_with_gate(self._latest_nav_payload)
        else:
            self._waypoint_message("当前无法导航，请在自由探索、角色可操作时重试。")

    def _apply_objective_nav_with_gate(self, nav: dict[str, Any] | None, *, user_initiated: bool = False) -> None:
        self._latest_nav_payload = nav if isinstance(nav, dict) else None
        if self._selected_waypoint and self._latest_frame:
            session, point = self._selected_waypoint
            frame = self._latest_frame
            waypoint = (frame.extensions or {}).get("waypoint")
            moved = (isinstance(waypoint, dict)
                     and isinstance(waypoint.get("x"), (int, float))
                     and isinstance(waypoint.get("y"), (int, float))
                     and math.hypot(waypoint["x"] - point.position.x, waypoint["y"] - point.position.y) > 5)
            if (self._current_source_session() != session or frame.objective
                    or (frame.session and frame.session.mode == "mission") or moved):
                self._selected_waypoint = None
            else:
                anchor = SpatialAnchor(poi_id=point.poi_id, name=point.name, position=point.position)
                state = resolve_anchor_state(anchor, frame, zone_group_divisor=self._active_zone_divisor())
                danger = isinstance(nav, dict) and nav.get("tone") == "danger"
                if state["status"] == "collected":
                    if not self._selected_waypoint_collected:
                        self._selected_waypoint_collected = True
                        self._waypoint_message(f"「{point.name}」已完成收集。")
                    if not danger:
                        self.hud.set_objective_nav(None)
                        return
                elif not danger:
                    self.hud.set_objective_nav({
                        "label": point.name,
                        "sub": point.summary or "",
                        "bearing_deg": state["bearing_deg"],
                        "distance_m": state["distance_m"],
                        "vertical": state.get("vertical_label") or "",
                        "tone": "accent",
                    })
                    return
        if isinstance(nav, dict) and isinstance(nav.get("min_tier"), int) and nav["min_tier"] > 0:
            unlocked = self._active_tier_idx >= int(nav["min_tier"])
            self.hud.set_objective_nav(nav if unlocked else None)
            if unlocked and isinstance(nav.get("map_waypoint"), dict):
                mw = nav["map_waypoint"]
                req_tier = mw.get("min_tier") if isinstance(mw.get("min_tier"), int) else nav["min_tier"]
                if (
                    self._active_tier_idx >= int(req_tier)
                    and isinstance(mw.get("session"), str)
                    and isinstance(mw.get("x"), (int, float))
                    and isinstance(mw.get("y"), (int, float))
                ):
                    self._write_tier_waypoint(
                        mw["session"],
                        float(mw["x"]),
                        float(mw["y"]),
                        user_initiated=user_initiated,
                    )
            return
        if isinstance(nav, dict) and nav.get("requires_request") is True:
            unlocked = (
                self._nav_unlocked_scope is not None
                and (self._guide_scope is None or self._nav_unlocked_scope in (self._guide_scope, "__unlocked__"))
            )
            self.hud.set_objective_nav(nav if unlocked else None)
            return
        self.hud.set_objective_nav(nav if isinstance(nav, dict) else None)

    def _voice_command_hook(
        self,
        text: str,
        *,
        expected_scope: Any = _HUD_UNSET,
        expected_session: Any = _HUD_UNSET,
        start_binding_valid: bool | None = None,
    ) -> dict[str, Any] | None:
        if not (self._auto and self._active_game_id == self._initial_auto_game):
            return None
        is_local_cmd = getattr(self._auto, "is_local_command", None)
        if callable(is_local_cmd) and not is_local_cmd(text):
            return None
        live_frame = self._latest_frame
        live_scope = self._current_live_scope()
        live_session = self._current_source_session()
        if start_binding_valid is False or live_frame is None or not live_scope or not live_session:
            return {"blocked": True, "error": "当前缺少有效实时遥测会话或进度绑定，本地指令已取消。"}
        if expected_scope is not _HUD_UNSET:
            if not isinstance(expected_scope, str) or not expected_scope.strip() or live_scope != expected_scope.strip():
                return {"blocked": True, "error": "游戏进度或会话已变化，本次语音指令已取消。"}
            eff_scope = expected_scope.strip()
        else:
            eff_scope = live_scope
        if expected_session is not _HUD_UNSET:
            if not isinstance(expected_session, str) or not expected_session.strip() or live_session != expected_session.strip():
                return {"blocked": True, "error": "游戏进度或会话已变化，本次语音指令已取消。"}
            eff_session = expected_session.strip()
        else:
            eff_session = live_session
        resp = self._auto.command(
            text,
            expected_session=eff_session,
            expected_scope=eff_scope,
            current_frame=live_frame.model_dump(mode="json"),
            require_binding=True,
        )
        if resp is not None:
            return {"hint": resp.model_dump(mode="json"), "speak": f"{resp.title}。{resp.body}".replace("\n", " ")[:70]}
        return None

    def _deliver_guide(self, generation: int, kind: str, data: dict[str, Any]) -> None:
        if generation != self._guide_generation:
            return
        self.turn_event.emit(self._turn, kind, data)

    def _handle_hotkey_action(self, action: str) -> None:
        safe_print(f"[hud] hotkey_triggered={action}", flush=True)
        if self._hud_suppressed:
            if action == "toggle_hud":
                self._resume_hud = not self._resume_hud
            return
        if action in ("progressive_guide", "screen_analyze", "voice_assistant", "quick_ask"):
            self._force_hidden = False
        if action == "voice_assistant":
            self._start_voice()
            return
        if action == "fade_hint":
            # F2 is an explicit dismissal, not a failed first audio write.
            for cue in (self._playing_proactive, self._pending_proactive):
                if cue is not None:
                    self._proactive_dismissed.add(cue["id"])
            self._pending_proactive = None
            if self._voice_active:
                self._cancel_turn()
            self._dismissed = True
            self._force_hidden = True
            self.hud.fade_hint()
            return
        if action == "toggle_always_on":
            self.set_always_on(not self.always_on)
            return
        if action == "toggle_hud":
            self._dismissed = self.hud.isVisible()
            self._force_hidden = self._dismissed
            if self.always_on and not self._force_hidden and not self._hidden_reply:
                self._standby()
                return
            if not self._dismissed and self._hidden_reply:
                reply, self._hidden_reply = self._hidden_reply, None
                self._on_turn_event(*reply)
            else:
                self.hud.toggle_visibility()
            return
        if action == "toggle_collectibles":
            self._resume_collectibles = False
            if self._waypoint_picker is not None:
                self._waypoint_picker.reject()
                return
            if self.collectibles_hud.isVisible():
                if self._briefing_was_auto_shown:
                    self._briefing_dismissed_scope = self._guide_scope or "__active__"
                self.collectibles_hud.hide()
                print("[hud] collectibles_nav=hidden", flush=True)
            elif self._open_waypoint_picker():
                return
            else:
                self._refresh_collectibles_hud()
                self.collectibles_hud.show_nav()
                print("[hud] collectibles_nav=shown", flush=True)
            if self.hud.isVisible() and self._latest_frame is not None:
                self.hud.refresh_dynamic_state(
                    self._latest_frame,
                    **self._navigation(),
                )
            elif self.hud.isVisible() and self.collectibles_hud.isVisible():
                self.hud.set_missables_suppressed(True)
            return
        if action == "quick_ask":
            if self.quick_ask.isVisible():
                self.quick_ask.close_and_return_focus()
            else:
                self.quick_ask.open_centered()
            return
        if self._dismissed or self._voice_active:
            self._cancel_turn()
            self._clear_bundle()
        self._dismissed = False
        if action == "progressive_guide" and self._request_in_flight:
            if self._preview_bundle is not None and self.hud.isVisible():
                self._desired_tier_idx = (self._desired_tier_idx + 1) % 3
                lvl = TIERS[self._desired_tier_idx]
                self._render_bundle_tier(
                    self._preview_bundle,
                    lvl,
                    self._desired_tier_idx,
                    cached=True,
                    log_switch=False,
                )
            return
        if self._request_in_flight:
            return
        gid = self._active_game_id
        if not gid:
            self.hud.show_loading("direction", "尚未检测到活跃游戏，请确认桥接器正在推流。")
            return

        if action == "progressive_guide":
            ext_now = (self._latest_frame.extensions or {}) if self._latest_frame else {}
            stale_unconfirmed = bool(
                self.hud._pinned
                and ext_now.get("guide_objective_pending") is True
                and self._bundle_received_at > 0
                and (time.monotonic() - self._bundle_received_at) >= 15.0
            )
            if self.hud.isVisible() and self._cached_bundle is not None and not stale_unconfirmed:
                next_idx = (self._cached_tier_idx + 1) % 3
                lvl = TIERS[next_idx]
                self._render_bundle_tier(self._cached_bundle, lvl, next_idx, cached=True)
                return

            self._clear_bundle()
            if not stale_unconfirmed and ext_now.get("guide_tier_sticky") is True and self._active_tier_idx >= 0:
                preview = self._build_instant_local_bundle(gid)
                if preview is not None and preview.get("lock_local"):
                    next_idx = (self._active_tier_idx + 1) % 3
                    lvl = TIERS[next_idx]
                    self._cached_bundle = preview
                    self._bundle_received_at = time.monotonic()
                    self._render_bundle_tier(preview, lvl, next_idx, cached=True)
                    return
            self._dispatch_progressive_bundle(game_id=gid)
            return

        if action == "screen_analyze":
            self._dispatch_ask(
                game_id=gid,
                question="请重点分析当前游戏画面中的门锁、机关、物品或敌人状况，并结合遥测给出指引。",
                hint_level="approach",
                screen_mode="always",
                player_correction=None,
                source="hud_screen",
            )

    def _on_quick_ask_submitted(
        self,
        question: str,
        hint_level: str,
        correction: str,
        include_screen: bool,
    ) -> None:
        gid = self._active_game_id
        if not gid or self._request_in_flight:
            return
        self._cancel_turn()
        self._dismissed = False
        if self._auto is not None and hasattr(self._auto, "command"):
            frame_dict = self._latest_frame.model_dump(mode="json") if self._latest_frame else None
            local_cmd = self._auto.command(
                question,
                expected_session=self._current_source_session(),
                expected_scope=self._current_live_scope(),
                current_frame=frame_dict,
                require_binding=bool(frame_dict),
            )
            if local_cmd is not None:
                self.hud.render_hint(local_cmd, zone_label=self._last_zone_label, live_frame=self._latest_frame)
                return
        if question.startswith("/search "):
            include_screen = False
        self._dispatch_ask(
            game_id=gid,
            question=question,
            hint_level=hint_level,  # type: ignore[arg-type]
            screen_mode="always" if include_screen else "never",
            player_correction=correction or None,
            source="hud_quick_ask",
        )

    def _dispatch_progressive_bundle(self, *, game_id: str) -> None:
        ext = (self._latest_frame.extensions or {}) if self._latest_frame else {}
        objective_pending = ext.get("guide_objective_pending") is True
        local_bundle = self._build_instant_local_bundle(game_id)
        if not local_bundle and self._latest_frame and self._latest_frame.source and self._latest_frame.source.adapter == "demo_replay":
            self._on_ask_failed("回放指引缺失，请检查样例帧。")
            return
        if local_bundle and (
            (local_bundle.get("lock_local") and not objective_pending)
            or (local_bundle.get("llm_metrics") or {}).get("source") == "local_advisory"
        ):
            self._bundle_items = self._item_key()
            self._cached_bundle = local_bundle
            self._bundle_received_at = time.monotonic()
            self._render_bundle_tier(
                local_bundle,
                "direction",
                0,
                cached=True,
                log_switch=bool(local_bundle.get("lock_local")),
            )
            return
        self._request_in_flight = self._bundle_pending = True
        self._desired_tier_idx = 0
        self._preview_bundle = local_bundle
        self._bundle_items = self._item_key()
        if local_bundle is not None:
            self._render_bundle_tier(local_bundle, "direction", 0, cached=True, log_switch=False)
        else:
            self.hud.show_loading(
                "direction", "本地知识库未覆盖当前区域，正在调用 AI 生成 L1/L2/L3 渐进指引...",
                used_screen=False,
            )
        if self._loop is None:
            self._on_ask_failed("后台网络线程尚未就绪。")
            return
        payload = {
            "game_id": game_id,
            "question": DEFAULT_PROGRESSIVE_QUESTION,
            "screen_mode": "auto",
            "source": "hud_hotkey",
        }
        self._guide_future = asyncio.run_coroutine_threadsafe(self._post_guide(self._turn, "progressive", payload), self._loop)

    def _dispatch_ask(
        self,
        *,
        game_id: str,
        question: str,
        hint_level: HintLevel,
        screen_mode: str,
        player_correction: str | None,
        source: str = "hud_hotkey",
    ) -> None:
        self._request_in_flight = True
        self.hud.show_loading(
            hint_level,
            "正在查询社区攻略…" if question.startswith("/search ") else
            "正在融合单帧截屏与实时遥测生成指引..." if screen_mode == "always" else "正在根据实时遥测生成指引...",
            used_screen=(screen_mode == "always"),
        )
        if self._loop is None:
            self._request_in_flight = False
            self.hud.render_hint(
                HudHint(game_id=game_id, hint_level=hint_level, title="未连接服务", body="后台网络线程尚未就绪。")
            )
            return
        payload = {
            "game_id": game_id,
            "question": question,
            "hint_level": hint_level,
            "screen_mode": screen_mode,
            "player_correction": player_correction,
            "push_to_hud": False,
            "source": source,
        }
        self._guide_future = asyncio.run_coroutine_threadsafe(self._post_guide(self._turn, "ask", payload), self._loop)

    async def _post_guide(self, turn: int, endpoint: str, payload: dict[str, Any]) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=45.0)
            async with client_session(timeout=timeout) as session:
                async with session.post(f"{self.server_url}/api/v1/guide/{endpoint}", json=payload) as resp:
                    data = await resp.json()
                    if resp.status >= 400:
                        self.turn_event.emit(turn, "error", str(data.get("error") or f"HTTP {resp.status}"))
                    else:
                        self.turn_event.emit(turn, "bundle" if endpoint == "progressive" else "answer", data)
        except Exception as exc:
            self.turn_event.emit(turn, "error", str(exc))

    async def _post_guide_log(self, payload: dict[str, Any]) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with client_session(timeout=timeout) as session:
                await session.post(f"{self.server_url}/api/v1/guide/log", json=payload)
        except Exception:
            pass

    def _render_bundle_tier(
        self,
        bundle_data: dict[str, Any],
        lvl: HintLevel,
        idx: int,
        *,
        cached: bool,
        log_switch: bool = True,
    ) -> None:
        tiers = bundle_data.get("tiers") or {}
        tier_raw = tiers.get(lvl)
        if not isinstance(tier_raw, dict) or not isinstance(tier_raw.get("hud_hint"), dict):
            return
        hint = HudHint.model_validate(tier_raw["hud_hint"])
        ctx_sum = bundle_data.get("context_summary") or {}
        zone_label = ctx_sum.get("zone_display_name") or self._last_zone_label
        if (bundle_data.get("llm_metrics") or {}).get("source") == "local_advisory":
            zone_label = self._last_zone_label or zone_label
        used_screen = bool(bundle_data.get("used_screen"))
        enemy_tactics = tier_raw.get("enemy_tactics") or []
        self._cached_tier_idx = idx
        self._active_tier_idx = idx
        self._nav_unlocked_scope = self._guide_scope or "__unlocked__"
        self._apply_objective_nav_with_gate(self._latest_nav_payload, user_initiated=True)
        self._last_altg_hint = {
            "game_id": hint.game_id,
            "hint_level": lvl,
            "title": hint.title,
            "body": hint.body,
            "zone": zone_label,
        }
        self.hud.render_hint(
            hint,
            used_screen=used_screen,
            missables=tier_raw.get("missables") or [],
            zone_label=zone_label,
            follow_up=tier_raw.get("follow_up_prompt"),
            enemy_tactics=enemy_tactics,
            body_template=tier_raw.get("body_template"),
            spatial_anchors=bundle_data.get("spatial_anchors"),
            target_poi_id=bundle_data.get("target_poi_id"),
            live_frame=self._latest_frame,
            **self._navigation(),
        )
        metrics = bundle_data.get("llm_metrics") or {}
        cap_path = (bundle_data.get("capture_info") or {}).get("saved_path")
        if cached and log_switch:
            safe_print(f"[hud] cache_switch level={lvl} title={hint.title!r}", flush=True)
            if self._loop is not None:
                asyncio.run_coroutine_threadsafe(
                    self._post_guide_log(
                        {
                            "source": "hud_hotkey",
                            "game_id": hint.game_id,
                            "hint_level": lvl,
                            "title": hint.title,
                            "body": hint.body,
                            "direction_deg": hint.direction_deg,
                            "used_screen": used_screen,
                            "capture_path": cap_path,
                            "latency_ms": 0,
                            "total_tokens": 0,
                            "zone_display_name": zone_label,
                            "enemy_tactics": enemy_tactics,
                            "cached": True,
                        }
                    ),
                    self._loop,
                )
        elif not cached:
            safe_print(
                f"[hud] bundle_ready level={lvl} used_screen={used_screen} "
                f"latency={metrics.get('latency_ms')}ms tokens={metrics.get('total_tokens')} "
                f"capture={cap_path}",
                flush=True,
            )

    def _on_bundle_finished(self, data: dict[str, Any]) -> None:
        self._bundle_pending = False
        was_previewing = self._preview_bundle is not None
        self._request_in_flight = False
        self._preview_bundle = None
        self._cached_bundle = data
        self._bundle_received_at = time.monotonic()
        idx = self._desired_tier_idx if 0 <= self._desired_tier_idx < 3 else 0
        if was_previewing and self.hud.isVisible() and idx == 0:
            self._cached_tier_idx = 0
            tiers = data.get("tiers") or {}
            tier_raw = tiers.get("direction") if isinstance(tiers.get("direction"), dict) else {}
            metrics = data.get("llm_metrics") or {}
            cap_path = (data.get("capture_info") or {}).get("saved_path")
            self.hud.update_followup_and_enemies(
                follow_up=tier_raw.get("follow_up_prompt"),
                enemy_tactics=tier_raw.get("enemy_tactics") or [],
                missables=tier_raw.get("missables"),
                live_frame=self._latest_frame,
                **self._navigation(),
            )
            safe_print(
                f"[hud] bundle_ready level=direction (cached silently; keeping visible L1 to prevent jump) "
                f"used_screen={bool(data.get('used_screen'))} latency={metrics.get('latency_ms')}ms "
                f"tokens={metrics.get('total_tokens')} capture={cap_path}",
                flush=True,
            )
            return
        self._render_bundle_tier(data, TIERS[idx], idx, cached=False)

    def _on_ask_finished(self, data: dict[str, Any]) -> None:
        self._request_in_flight = False
        self._clear_bundle()
        hint_raw = data.get("hud_hint")
        if not isinstance(hint_raw, dict):
            return
        hint = HudHint.model_validate(hint_raw)
        ctx_sum = data.get("context_summary") or {}
        zone_label = ctx_sum.get("zone_display_name") or self._last_zone_label
        metrics = data.get("llm_metrics") or {}
        safe_print(
            f"[hud] ask_finished level={hint.hint_level} used_screen={bool(data.get('used_screen'))} "
            f"latency={metrics.get('latency_ms')}ms tokens={metrics.get('total_tokens')}",
            flush=True,
        )
        self.hud.render_hint(
            hint,
            used_screen=bool(data.get("used_screen")),
            missables=data.get("missables") or [],
            zone_label=zone_label,
            follow_up=data.get("follow_up_prompt"),
            enemy_tactics=data.get("enemy_tactics") or [],
            body_template=data.get("body_template"),
            spatial_anchors=data.get("spatial_anchors"),
            target_poi_id=data.get("target_poi_id"),
            live_frame=self._latest_frame,
            **self._navigation(),
        )

    def _on_ask_failed(self, err: str) -> None:
        self._request_in_flight = self._bundle_pending = False
        if self._preview_bundle is not None:
            self._cached_bundle, self._preview_bundle = self._preview_bundle, None
            return
        self._desired_tier_idx = 0
        gid = self._active_game_id or "guide"
        self.hud.render_hint(
            HudHint(
                game_id=gid,
                hint_level="direction",
                title="请求失败",
                body=f"未能获取引导结果：{err}",
                ttl_sec=8.0,
            )
        )

    def _on_games_loaded(self, catalog: dict[str, Any]) -> None:
        if catalog:
            self._games_catalog.update(catalog)
            if self._active_game_id:
                self._apply_game_theme(self._active_game_id)

    def _on_telemetry(self, frame: dict[str, Any], selected=False) -> None:
        try:
            latest = validate_telemetry_dict(frame)
        except (ValueError, JsonSchemaValidationError):
            return
        gid = latest.game_id
        replay = bool(latest.source and latest.source.adapter == "demo_replay")
        if not selected:
            self._manual_preview = False
            if not replay:
                self._live_frames[gid] = (time.monotonic(), frame)
                if self.desktop:
                    self.desktop.live_frame(gid)
        old = self._latest_frame
        was_offline = old is None
        was_replay = bool(old and old.source and old.source.adapter == "demo_replay")
        game_switched = gid != self._active_game_id
        if game_switched:
            self._reset_game_visibility()
        changed = game_switched or replay != was_replay or old is None
        self._latest_frame = latest
        if self._pending_waypoint and (latest.extensions or {}).get("waypoint_session") != self._pending_waypoint_session:
            self._pending_waypoint = None
            self._pending_waypoint_session = None
        if changed:
            if old is not None:
                self._cancel_turn()
                self._clear_bundle()
                self.hud.hide_with_fade()
                self.quick_ask.reset_context()
                self._last_reminder = float("-inf")
            self._active_game_id = gid
            if game_switched:
                self._selected_waypoint = None
                self.hud.set_objective_nav(None)
                self.hud.set_live_status(None, accent_key=None, chips=None, signal_key=None)
                self.collectibles_hud.set_accent_colors(None, signal_key=None)
                if self._waypoint_picker is not None:
                    self._waypoint_picker.reject()
                self._load_game_hotkeys()
            self._apply_game_theme(gid)
            self._progressive.reset()

        region = frame.get("region") or {}
        obj = frame.get("objective") or {}
        raw_zid = region.get("zone_id")
        raw_zname = region.get("zone_name")
        resolved_zname = None
        try:
            pack = self._knowledge_engine.load_pack(gid)
            resolved_zname = resolve_zone_display_name(
                raw_zid,
                zone_names=pack.config.zone_names,
                zone_group_divisor=pack.config.zone_group_divisor,
                fallback_name=raw_zname,
            )
        except Exception:
            resolved_zname = raw_zname or (str(raw_zid) if raw_zid is not None else None)
        self._last_zone_label = resolved_zname
        if self.collectibles_hud.isVisible():
            self._refresh_collectibles_hud()
        if self.hud.isVisible() and self._latest_frame is not None:
            self.hud.refresh_dynamic_state(
                self._latest_frame,
                **self._navigation(),
            )

        chapter = region.get("chapter")
        prev_gid, prev_chapter, prev_zone = self._voice_context_key
        same_game = gid == prev_gid
        chapter_changed = chapter is not None and prev_chapter is not None and str(chapter) != str(prev_chapter)
        zone_changed = (raw_zid is not None and prev_zone is not None
                        and not zones_match(raw_zid, prev_zone, self._active_zone_divisor()))
        cancel_on_zone = self._hud_options(gid).get("cancel_voice_on_zone_change", True) is not False
        if self._voice_active and (
            (prev_gid and not same_game)
            or chapter_changed
            or (cancel_on_zone and zone_changed)
        ):
            if not self._reminding:
                self.hud.fade_hint()
            self._cancel_turn()
        # Missing fields in a transient frame do not establish a move.
        self._voice_context_key = (
            gid, chapter if chapter is not None or not same_game else prev_chapter,
            raw_zid if raw_zid is not None or not same_game or chapter_changed else prev_zone,
        )
        ext = latest.extensions or {}
        options = self._hud_options(gid)
        suppressed = bool(
            isinstance(options.get("suppress_extension"), str)
            and ext.get(options["suppress_extension"]) is True
        )
        control_key = options.get("control_extension")
        self._set_hud_suppressed(
            suppressed and not (isinstance(control_key, str) and ext.get(control_key) is True)
        )
        accent_field = options.get("accent_extension")
        status_field = options.get("status_line_extension")
        chips_field = options.get("status_chips_extension")
        if (
            (isinstance(status_field, str) and status_field)
            or (isinstance(chips_field, str) and chips_field)
            or (isinstance(accent_field, str) and accent_field)
        ):
            status_info = read_hud_status(options, ext, self.hud._theme.dynamic_accents.keys())
            self.hud.set_live_status(
                status_info["line"],
                accent_key=status_info["accent_key"],
                chips=status_info["chips"],
                signal_key=status_info["signal_key"],
            )
            self.collectibles_hud.set_accent_colors(
                status_info["accent_key"],
                signal_key=status_info["signal_key"],
            )
        scope = guide_scope(latest)
        if scope != self._guide_scope:
            self._nav_unlocked_scope = None
            self._active_tier_idx = -1
            self._last_tier_wp = None
            self._tier_wp_session = None
            self._tier_wp_token = None
            self._tier_wp_status = "idle"
            self._tier_wp_tier_idx = None
            self._consumed_tier_receipts.clear()
            self._briefing_auto_shown_scope = None
            self._briefing_dismissed_scope = None
            self.quick_ask.reset_context()
            if self._guide_scope is not None or self._guide_generation or self._cached_bundle:
                self._discard_guide()
            self._guide_scope = scope
        elif scope and was_offline:
            self._discard_guide()
        if self._nav_unlocked_scope == "__unlocked__" and scope:
            self._nav_unlocked_scope = scope
        nav_field = options.get("objective_nav_extension")
        if isinstance(nav_field, str) and nav_field:
            nav_val = ext.get(nav_field)
            self._apply_objective_nav_with_gate(nav_val if isinstance(nav_val, dict) else None)
        proactive_cue = ext.get("proactive_voice_prompt")
        self._queue_proactive(proactive_cue, ext.get("proactive_voice_context"), stage=ext.get("proactive_voice_stage"), valid=bool(
            self.voice_enabled and not replay and not self._hud_suppressed
            and ext.get("proactive_voice_context")
            and not (latest.session and (latest.session.in_cutscene or latest.session.in_menu or latest.session.paused))
        ))
        if self._resume_collectibles and not self._hud_suppressed and self._latest_frame is not None:
            self._resume_collectibles = False
            self.collectibles_hud.show_nav()
        briefing_field = options.get("briefing_extension")
        if options.get("auto_show_briefing_panel") and briefing_field:
            in_mission_briefing = bool(
                (latest.objective or (latest.session and latest.session.mode == "mission"))
                and ext.get(briefing_field)
            )
            cur_scope = self._guide_scope or "__active__"
            if in_mission_briefing and not self._hud_suppressed:
                if self._briefing_auto_shown_scope != cur_scope and self._briefing_dismissed_scope != cur_scope:
                    self._briefing_auto_shown_scope = cur_scope
                    self._briefing_was_auto_shown = True
                    self._refresh_collectibles_hud()
                    self.collectibles_hud.show_nav()
            elif not in_mission_briefing and self._briefing_was_auto_shown:
                self._briefing_was_auto_shown = False
                if self.collectibles_hud.isVisible():
                    self.collectibles_hud.hide()
        self._waypoint_reply(
            ext.get("waypoint_receipt"),
            session=ext.get("waypoint_session") or ext.get("source_session"),
        )
        extra_ctx_keys = tuple(
            ext.get(k) for k in (options.get("context_extensions") or []) if isinstance(k, str)
        )
        epoch = ext.get("context_epoch")
        prev_epoch = (old.extensions or {}).get("context_epoch") if old else None
        new_key = (gid, chapter, raw_zid, obj.get("current_id"), epoch, *extra_ctx_keys)
        pickups_changed = self._bundle_items is not None and self._bundle_items != self._item_key()
        if pickups_changed and self.hud._active_target_poi_id:
            self.hud._active_target_poi_id = None
            self.hud._compass.set_bearing(None)
        if new_key != self._last_context_key or pickups_changed:
            self._guide_generation += 1
            self._hidden_reply = None
            if new_key[:4] != (self._last_context_key or ())[:4]:
                self._last_altg_hint = None
            self._last_context_key = new_key
            self._progressive.reset()
            self._clear_bundle()
            if (prev_epoch is not None and epoch != prev_epoch) or (
                old is not None and (old.extensions or {}).get("source_session") != ext.get("source_session")
            ):
                self.quick_ask.reset_context()
                self.hud.hide_with_fade()
            reset_hint = ext.get("guide_context_reset_hint")
            if isinstance(reset_hint, dict) and reset_hint.get("title") and reset_hint.get("body"):
                self._active_tier_idx = -1
                self.hud.render_hint(
                    HudHint(game_id=gid, title=str(reset_hint["title"]), body=str(reset_hint["body"])),
                    zone_label=self._last_zone_label,
                    live_frame=self._latest_frame,
                    show=self.hud.isVisible() and not self._force_hidden,
                )
            elif ext.get("guide_tier_sticky") is True and self._active_tier_idx >= 0:
                preview = self._build_instant_local_bundle(gid)
                if preview is not None and preview.get("lock_local"):
                    keep_idx = min(2, self._active_tier_idx)
                    self._cached_bundle = preview
                    self._bundle_received_at = time.monotonic()
                    if self.hud.isVisible() and not self._hud_suppressed:
                        self._render_bundle_tier(
                            preview,
                            TIERS[keep_idx],
                            keep_idx,
                            cached=True,
                            log_switch=False,
                        )
                    else:
                        self._cached_tier_idx = keep_idx
        if self._auto is not None and not selected:
            if hasattr(self._auto, "tick"):
                self._auto.tick(
                    frame,
                    self._loop,
                    busy=self._request_in_flight or self._voice_active,
                    reading=self.hud.isVisible(),
                )
            elif hasattr(self._auto, "on_frame"):
                self._auto.on_frame(frame)

        if selected:
            return
        if self.always_on and not replay and (changed or self.hud.standby):
            if changed or self.hud._zone_badge.text() != (resolved_zname or ""):
                self._standby()
            return
        if changed and self.auto_switch and not self._dismissed:
            if replay:
                self._dispatch_progressive_bundle(game_id=gid)
            else:
                name = (self._games_catalog.get(gid, {}).get("manifest") or {}).get("display_name", gid)
                self.hud.render_hint(HudHint(game_id=gid, title=name,
                    body=f"已连接 · {self._bindings.progressive_guide} 查看指引"), zone_label=resolved_zname)

    def _on_event(self, event: dict[str, Any]) -> None:
        if event.get("game_id") and event["game_id"] != self._active_game_id:
            return
        if self._latest_frame and self._latest_frame.source and self._latest_frame.source.adapter == "demo_replay":
            return
        if (event.get("type") == "LOW_HEALTH" and event.get("game_id") == self._active_game_id
                and self._voice_settings.reminders and not self._voice_active and not self._request_in_flight
                and time.monotonic() - self._last_reminder >= 60):
            self._last_reminder = time.monotonic()
            self._start_voice(reminder=True)
        if event.get("type") in ("REGION_CHANGED", "OBJECTIVE_CHANGED", "GAME_CONNECTED"):
            self._progressive.reset()
            self._clear_bundle()

    def _on_ws_hud_hint(self, payload: dict[str, Any]) -> None:
        hint = HudHint.model_validate(payload)
        if self._force_hidden or (self.auto_switch and hint.game_id != self._active_game_id):
            return
        self._clear_bundle()
        if hint.game_id != self._active_game_id:
            self._active_game_id = hint.game_id
            self._load_game_hotkeys()
            self._apply_game_theme(hint.game_id)
        options = self._hud_options(hint.game_id)
        if options.get("auto_show_briefing_panel") and hint.kind == "briefing":
            cur_scope = self._guide_scope or "__active__"
            frame = self._latest_frame
            briefing_key = options.get("briefing_extension")
            if briefing_key and frame and (frame.extensions or {}).get(briefing_key):
                self._refresh_collectibles_hud()
            else:
                badge = (
                    frame.objective.current_text
                    if frame and frame.objective and frame.objective.current_text
                    else self._last_zone_label
                )
                self.collectibles_hud.render_briefing(
                    hint.body,
                    badge_label=badge,
                    title=str(options.get("briefing_title") or "任务简报"),
                    footer_label=str(options.get("briefing_footer") or "关闭 · 当前任务简报"),
                    tag_styles=options.get("briefing_tag_tones"),
                )
            if self._briefing_dismissed_scope != cur_scope:
                self._briefing_auto_shown_scope = cur_scope
                self._briefing_was_auto_shown = True
                self.collectibles_hud.show_nav()
            frame_ext = (frame.extensions or {}) if frame is not None else {}
            if frame_ext.get("guide_tier_sticky") is True:
                if self._active_tier_idx < 0:
                    tier_labels = options.get("tier_labels") or {}
                    l1_lbl = str(tier_labels.get("direction") or "L1 方向")
                    l2_lbl = str(tier_labels.get("approach") or "L2 思路")
                    l3_lbl = str(tier_labels.get("walkthrough") or "L3 详步")
                    self.hud.render_hint(
                        HudHint(
                            game_id=hint.game_id,
                            hint_level="direction",
                            title="任务已就绪 · 渐进引导待命",
                            body=f"左侧已展示任务简报。按 {self._bindings.progressive_guide} 开启 {l1_lbl}，再按依次切换 {l2_lbl} 与 {l3_lbl}。",
                        ),
                        zone_label=self._last_zone_label,
                        live_frame=self._latest_frame,
                    )
                return
        self.hud.render_hint(
            hint,
            zone_label=self._last_zone_label,
            live_frame=self._latest_frame,
            **self._navigation(),
        )

    def start_background_ws(self) -> None:
        if self._ws_thread is not None:
            return
        self._ws_thread = threading.Thread(target=self._run_ws_loop, daemon=True)
        if self.voice_enabled:
            self._asr_future = self._voice.worker.submit(recognizer)
        self._ws_thread.start()

    def _run_ws_loop(self) -> None:
        try:
            asyncio.run(self._ws_worker())
        except asyncio.CancelledError:
            pass
        finally:
            self._loop = None
            self._ws_task = None

    async def _ws_worker(self) -> None:
        self._ws_task = asyncio.current_task()
        self._loop = asyncio.get_running_loop()
        try:
            await self._stream_updates()
        finally:
            await self._voice.aclose()

    async def _stream_updates(self):
        ws_url = self.server_url.replace("http://", "ws://").replace("https://", "wss://") + "/ws/stream"
        while not self._stop_event.is_set():
            try:
                async with client_session() as session:
                    async with session.get(f"{self.server_url}/api/v1/games", timeout=aiohttp.ClientTimeout(total=4)) as resp:
                        if resp.status == 200:
                            body = await resp.json()
                            self.games_loaded.emit(body.get("games") or {})
                    async with session.ws_connect(ws_url, heartbeat=15.0) as ws:
                        print(f"[hud] ws_connected={ws_url}", flush=True)
                        async for msg in ws:
                            if self._stop_event.is_set():
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                data = msg.json()
                                mtype = data.get("type")
                                payload = data.get("payload") or {}
                                if mtype == "telemetry":
                                    gid = payload.get("game_id", "")
                                    if gid in self._games_catalog:
                                        try:
                                            self._knowledge_engine.load_pack(gid)
                                            load_hook(self._knowledge_engine.games_dir, gid)
                                        except Exception:
                                            pass  # optional pack or plugin, normal fallback still available
                                    self.telemetry_received.emit(payload)
                                elif mtype == "event":
                                    self.event_received.emit(payload)
                                elif mtype == "hud_hint":
                                    self.hud_hint_received.emit(payload)
                                elif mtype == "desktop_command":
                                    self.desktop_command_received.emit(payload)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
            except Exception:
                pass
            await asyncio.sleep(1.5)

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._waypoint_picker is not None:
            self._waypoint_picker.reject()
        if self.desktop:
            self.desktop.tour.stop()
            self.desktop.timer.stop()
        self._cancel_turn()
        self._fallback_timer.stop()
        if self._native_windows:
            self.app.removeNativeEventFilter(self.hotkey_mgr)
        self.hotkey_mgr.unregister_all()
        self.collectibles_hud.hide()
        self.hud.hide()
        loop, task = self._loop, self._ws_task
        if loop and task and not task.done():
            loop.call_soon_threadsafe(task.cancel)
        if self._ws_thread and self._ws_thread is not threading.current_thread():
            self._ws_thread.join(timeout=2.0)
        self._voice.close()
        if self._tray is not None:
            self._tray.hide()
        self.app.quit()


def _run_self_test() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    catalog = discover_manifests()
    hud = HudOverlayWindow()
    col_hud = CollectiblesOverlayWindow()
    for gid, info in catalog.items():
        manifest = info.get("manifest") or {}
        hud.apply_theme(gid, info.get("ui_theme"), display_name=manifest.get("display_name"))
        col_hud.apply_theme(gid, info.get("ui_theme"))
        hud.render_hint(
            HudHint(
                game_id=gid,
                hint_level="approach",
                title="自检引导卡片",
                body="验证透明悬浮窗渲染、旋转方位罗盘与游戏主题自适应。",
                direction_deg=-64.4,
            ),
            used_screen=True,
            missables=["测试防漏提示条"],
            zone_label="自检区域",
        )
        placed = hud.reposition_to_target(rect_override=(100, 80, 1060, 620))
        assert placed.width() >= 290 and placed.left() >= 100 and placed.right() <= 1060
        col_hud.render_snapshot(None)
        col_placed = col_hud.reposition_to_target(rect_override=(100, 80, 1060, 620))
        assert col_placed.left() >= 100 and col_placed.center().x() < 580
    app.processEvents()
    hud.hide()
    col_hud.hide()
    print(f"HUD self-test passed across {len(catalog)} game themes.")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Theme-adaptive transparent click-through HUD overlay")
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="Unified server base URL")
    parser.add_argument("--always-on", action="store_true")
    parser.add_argument("--auto-switch", action="store_true", help="Show active game on telemetry changes")
    parser.add_argument("--include-in-capture", action="store_true", help="Allow OBS to capture overlays")
    parser.add_argument("--no-voice", action="store_true")
    parser.add_argument("--auto-analysis", action="store_true")
    parser.add_argument("--guide-screen-mode", default="auto", choices=("auto", "always", "never"))
    parser.add_argument("--game", default=None, help="Optional initial game_id")
    parser.add_argument("--self-test", action="store_true", help="Run headless HUD theme/layout self-test")
    args = parser.parse_args(argv)

    if args.self_test:
        return _run_self_test()

    lock_dir = ROOT / "data" / "runtime"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = QLockFile(str(lock_dir / "hud_overlay.lock"))
    lock_file.setStaleLockTime(0)
    if not lock_file.tryLock(100):
        print("[hud] duplicate instance detected (hud_overlay.lock held); exiting.", flush=True)
        return 0

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    controller = HudAppController(app=app, server_url=args.server, initial_game_id=args.game,
                                  auto_switch=args.auto_switch, include_in_capture=args.include_in_capture,
                                  voice_enabled=not args.no_voice, always_on=args.always_on,
                                  auto_analysis=args.auto_analysis, guide_screen_mode=args.guide_screen_mode)
    controller.start_background_ws()

    def _sigint(_signum: int, _frame: Any) -> None:
        controller.shutdown()

    signal.signal(signal.SIGINT, _sigint)
    signal.signal(signal.SIGTERM, _sigint)
    if sys.platform == "win32":
        signal.signal(signal.SIGBREAK, _sigint)
    # Periodic no-op timer lets Python process SIGINT inside Qt event loop
    sig_pump = QTimer()
    sig_pump.start(250)
    sig_pump.timeout.connect(lambda: None)

    try:
        return app.exec()
    finally:
        lock_file.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
