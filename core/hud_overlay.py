from __future__ import annotations

import argparse
import asyncio
import ctypes
import html
import math
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any

import aiohttp
from PyQt6.QtCore import (
    QLockFile,
    QObject,
    QPoint,
    QRect,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QLinearGradient, QPainter, QPen, QPixmap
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

from core.adapter_base import discover_manifests
from core.waypoint_picker import WaypointPicker, request_waypoint, write_waypoint_coords
from core.hotkeys import (
    DEFAULT_HOTKEYS_PATH,
    HotkeyBindings,
    ProgressiveTriggerState,
    Win32HotkeyManager,
    hotkey_held,
    load_hotkey_bindings,
    parse_hotkey,
    save_hotkey_bindings,
)
from core.interfaces import HintLevel, LocalAdvisory, guide_scope, safe_print
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint, TelemetryFrame
from core.poi_matcher import (
    CollectibleNavSnapshot,
    PoiEntry,
    SpatialAnchor,
    bearing_to_arrow,
    bearing_to_direction_label,
    build_collectible_navigation,
    build_supply_navigation,
    format_compact_nav_tag,
    render_inline_spatial_text,
    resolve_anchor_state,
    resolve_zone_display_name,
)
from core.screen_capture import find_game_window_rect
from core.voice import VoiceSettings, load_voice_settings, save_voice_settings
from core.voice_audio import VoiceAudio


_INCLUDE_HUD_IN_CAPTURE = False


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
        "top_accent_bar_px": 2,
        "margin_top_px": 16,
        "margin_side_px": 16,
        "style_preset": "default",
        "scanline_opacity": 0.0,
        "preferred_anchor": "top_right",
    },
}

_RGBA_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
    re.IGNORECASE,
)


def parse_css_color(value: str | None, fallback: str = "#FFFFFF") -> QColor:
    if not value:
        return QColor(fallback)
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
    return color if color.isValid() else QColor(fallback)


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
        raw_dyn = pal.get("dynamic_accents") or {}
        self.dynamic_accents: dict[str, QColor] = {
            str(k): parse_css_color(str(v), self.accent.name())
            for k, v in raw_dyn.items()
            if isinstance(k, str) and v
        }

        self.font_family = _pick_primary_font(typo.get("font_family"), "Microsoft YaHei UI")
        self.mono_font = _pick_primary_font(typo.get("mono_font"), "Cascadia Mono")
        self.corner_radius_px = max(0, int(ov.get("corner_radius_px") or 0))
        self.border_width_px = max(1, int(ov.get("border_width_px") or 1))
        self.top_accent_bar_px = max(1, min(6, int(ov.get("top_accent_bar_px") or 2)))
        self.margin_top_px = max(6, min(220, int(ov.get("margin_top_px") or 16)))
        self.margin_side_px = max(6, min(64, int(ov.get("margin_side_px") or 16)))
        preset = str(ov.get("style_preset") or "default").strip().lower()
        self.style_preset = preset if preset in ("default", "tactical_hybrid") else "default"
        self.scanline_opacity = max(0.0, min(0.35, float(ov.get("scanline_opacity") or 0.0)))
        anchor = str(ov.get("preferred_anchor") or "top_right")
        self.preferred_anchor = anchor if anchor in ("top_left", "top_right", "bottom_left", "bottom_right") else "top_right"

    def resolve_accent(self, key: str | None = None) -> QColor:
        if key and key in self.dynamic_accents:
            return self.dynamic_accents[key]
        return self.accent


def _set_win32_capture_visibility(hwnd: int, include_in_capture: bool) -> None:
    if sys.platform != "win32" or QApplication.platformName() != "windows" or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        WDA_EXCLUDEFROMCAPTURE = 0x00000011
        affinity = 0 if include_in_capture else WDA_EXCLUDEFROMCAPTURE
        user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.c_uint(affinity))
    except Exception:
        pass


def _set_win32_clickthrough(hwnd: int) -> None:
    if sys.platform != "win32" or QApplication.platformName() != "windows" or not hwnd:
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
        handle = ctypes.c_void_p(hwnd)
        style_type = ctypes.c_ssize_t if is_64 else ctypes.c_long
        get_fn.restype = style_type
        ex_style = get_fn(handle, GWL_EXSTYLE)
        ex_style |= WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        set_fn(handle, GWL_EXSTYLE, style_type(ex_style))
        _set_win32_capture_visibility(hwnd, _INCLUDE_HUD_IN_CAPTURE)
    except Exception:
        pass


def _restore_game_focus(game_id: str | None) -> None:
    if sys.platform != "win32" or QApplication.platformName() != "windows" or not game_id:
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


class CompassArrowWidget(QWidget):
    """Rotating directional bearing widget styled with the active game theme."""

    def __init__(self, parent: QWidget | None = None, *, size: int = 46) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._bearing_deg: float | None = None
        self._accent = QColor("#D49B38")
        self._accent_override: QColor | None = None
        self._border = QColor("#594A32")
        self._text = QColor("#ECE6DA")

    def set_theme(self, theme: ThemeSpec, *, accent_key: str | None = None) -> None:
        self._accent = theme.resolve_accent(accent_key)
        self._border = theme.border
        self._text = theme.text_primary
        self.update()

    def set_accent_override(self, color: QColor | None) -> None:
        if color != self._accent_override:
            self._accent_override = color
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
        radius = max(8.0, min(self.width(), self.height()) / 2.0 - 4.0)

        ring_pen = QPen(self._border, 1.5)
        painter.setPen(ring_pen)
        painter.setBrush(QColor(0, 0, 0, 80))
        painter.drawEllipse(QPoint(int(cx), int(cy)), int(radius), int(radius))

        # Subtle forward tick at top
        painter.setPen(QPen(self._text, 1.2))
        tick_len = max(3.0, radius * 0.22)
        painter.drawLine(int(cx), int(cy - radius), int(cx), int(cy - radius + tick_len))

        # Arrow rotated by bearing_deg (0=up, +90=right, -90=left)
        painter.save()
        painter.translate(cx, cy)
        painter.rotate(self._bearing_deg)
        from PyQt6.QtGui import QPolygonF
        from PyQt6.QtCore import QPointF

        arrow = QPolygonF(
            [
                QPointF(0.0, -radius * 0.72),
                QPointF(radius * 0.42, radius * 0.54),
                QPointF(0.0, radius * 0.26),
                QPointF(-radius * 0.42, radius * 0.54),
            ]
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._accent_override or self._accent)
        painter.drawPolygon(arrow)
        painter.restore()
        painter.end()


class HudOverlayWindow(QWidget):
    """Game-theme-adaptive, transparent, click-through overlay window."""

    became_hidden = pyqtSignal()

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(None)
        self.games_dir = games_dir
        self._theme = ThemeSpec()
        self._current_game_id: str | None = None
        self._current_display_name: str = ""
        self._secondary_action_label = "收集"
        self._tier_labels: dict[str, str] = {
            "direction": "L1 · 方向",
            "approach": "L2 · 思路",
            "walkthrough": "L3 · 步骤",
        }
        self._bindings = load_hotkey_bindings()
        self._ttl_total_ms: float = 14000.0
        self._ttl_end_mono: float = 0.0
        self._ttl_ratio: float = 1.0
        self._show_ttl_bar: bool = False
        self._fade_window_ms: float = 3000.0
        self._pinned = False

        self._active_hint_level: HintLevel = "direction"
        self._active_raw_body: str = ""
        self._active_body_template: str | None = None
        self._active_follow_up: str | None = None
        self._active_anchors: dict[str, SpatialAnchor] = {}
        self._active_target_poi_id: str | None = None
        self._live_location_title = False
        self._active_story_missables: list[str] = []
        self._active_has_enemies: bool = False
        self._valuable_kinds: set[str] = {"valuable"}
        self._priority_supply_kinds: set[str] = {"weapon"}
        self._last_body_html: str = ""
        self._last_missables_html: str = ""
        self._dynamic_accent_key: str | None = None
        self._live_status_text: str = ""
        self._voice_banner_text: str = ""
        self._voice_banner_recording: bool = False
        self._voice_banner_error: bool = False
        self._objective_nav: dict[str, Any] | None = None
        self._nav_render_key: tuple[Any, ...] | None = None
        self._legacy_bearing_deg: float | None = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._build_ui()
        self._apply_theme_styles()

        self._ttl_timer = QTimer(self)
        self._ttl_timer.setInterval(50)
        self._ttl_timer.timeout.connect(self._tick_ttl)

        self._track_timer = QTimer(self)
        self._track_timer.setInterval(250)
        self._track_timer.timeout.connect(self._track_game_window)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(14, 12, 14, 14)
        root.setSpacing(6)

        # Header badges
        header = QHBoxLayout()
        header.setSpacing(6)
        header.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        badge_policy = QSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._game_badge = QLabel("引路人")
        self._zone_badge = QLabel("")
        self._zone_badge.setVisible(False)
        self._tier_badge = QLabel("L1")
        self._vlm_badge = QLabel("VLM")
        self._vlm_badge.setVisible(False)
        for badge in (self._game_badge, self._zone_badge, self._tier_badge, self._vlm_badge):
            badge.setSizePolicy(badge_policy)
        header.addWidget(self._game_badge)
        header.addWidget(self._zone_badge)
        header.addStretch(1)
        header.addWidget(self._vlm_badge)
        header.addWidget(self._tier_badge)
        root.addLayout(header)

        # Single-line live telemetry status strip (shown only when status text is provided)
        self._status_label = QLabel("")
        self._status_label.setTextFormat(Qt.TextFormat.RichText)
        self._status_label.setWordWrap(True)
        self._status_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        self._status_label.setVisible(False)
        root.addWidget(self._status_label)

        # Click-through live voice dictation status banner (non-focusing)
        self._voice_banner = QLabel("")
        self._voice_banner.setTextFormat(Qt.TextFormat.RichText)
        self._voice_banner.setWordWrap(True)
        self._voice_banner.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        self._voice_banner.setVisible(False)
        root.addWidget(self._voice_banner)

        # Content row: compass + title/body
        body_row = QHBoxLayout()
        body_row.setSpacing(10)
        self._compass = CompassArrowWidget(self)
        self._compass.setVisible(False)
        body_row.addWidget(self._compass, 0, Qt.AlignmentFlag.AlignTop)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)
        self._title_label = QLabel("")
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

        # Bottom-docked real-time mission / waypoint directional pointer strip
        self._nav_bar = QFrame(self)
        self._nav_bar.setObjectName("hudNavBar")
        self._nav_bar.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        self._nav_bar.setVisible(False)
        nav_layout = QHBoxLayout(self._nav_bar)
        nav_layout.setContentsMargins(8, 6, 10, 6)
        nav_layout.setSpacing(10)
        self._nav_compass = CompassArrowWidget(self._nav_bar, size=36)
        nav_layout.addWidget(self._nav_compass, 0, Qt.AlignmentFlag.AlignVCenter)

        nav_text_col = QVBoxLayout()
        nav_text_col.setContentsMargins(0, 0, 0, 0)
        nav_text_col.setSpacing(2)
        self._nav_title_label = QLabel("")
        self._nav_title_label.setTextFormat(Qt.TextFormat.RichText)
        self._nav_title_label.setWordWrap(True)
        self._nav_title_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed))
        self._nav_sub_label = QLabel("")
        self._nav_sub_label.setWordWrap(True)
        self._nav_sub_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed))
        self._nav_sub_label.setVisible(False)
        nav_text_col.addWidget(self._nav_title_label)
        nav_text_col.addWidget(self._nav_sub_label)
        nav_layout.addLayout(nav_text_col, 1)

        self._nav_dist_label = QLabel("")
        self._nav_dist_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed))
        self._nav_dist_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        nav_layout.addWidget(self._nav_dist_label, 0, Qt.AlignmentFlag.AlignVCenter)
        root.addWidget(self._nav_bar)

        # Footer hotkey bar
        self._footer_label = QLabel("")
        self._footer_label.setWordWrap(True)
        self._footer_label.setTextFormat(Qt.TextFormat.RichText)
        self._footer_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        root.addWidget(self._footer_label)

        self._refresh_footer_text()

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        self._bindings = bindings
        self._refresh_footer_text()

    def _refresh_footer_text(self) -> None:
        b = self._bindings
        t = self._theme
        if t.style_preset == "tactical_hybrid":
            def cap(key: str, label: str) -> str:
                return (
                    f"<span style='background:rgba(255,255,255,20); color:{t.text_primary.name()}; "
                    f"padding:1px 3px; border-radius:2px; font-weight:bold;'>{html.escape(key)}</span> "
                    f"<span style='color:{t.text_muted.name()};'>{html.escape(label)}</span>"
                )
            self._footer_label.setText(
                "&nbsp;".join([
                    cap(b.progressive_guide, "下一层"),
                    cap(b.toggle_collectibles, self._secondary_action_label),
                    cap(b.voice_ask, "语音"),
                    cap(b.fade_hud, "渐隐"),
                    cap(b.toggle_hud, "显隐"),
                ])
            )
        else:
            self._footer_label.setText(
                html.escape(
                    f"{b.progressive_guide} 下一层  ·  {b.toggle_collectibles} {self._secondary_action_label}  ·  {b.voice_ask} 语音  ·  {b.fade_hud} 渐隐  ·  {b.toggle_hud} 显隐"
                )
            )

    def set_live_status(self, status_text: str | None, *, accent_key: str | None = None) -> None:
        cleaned = (status_text or "").strip()
        new_key = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        key_changed = new_key != self._dynamic_accent_key
        text_changed = cleaned != self._live_status_text
        if not key_changed and not text_changed:
            return
        self._dynamic_accent_key = new_key
        self._live_status_text = cleaned
        if key_changed:
            self._apply_theme_styles()
            self.update()
        if cleaned:
            accent = self._theme.resolve_accent(self._dynamic_accent_key)
            self._status_label.setText(
                f"<span style='color:{accent.name()};'>●</span> "
                f"<span style='color:{self._theme.text_muted.name()};'>{html.escape(cleaned)}</span>"
            )
            self._status_label.setVisible(True)
        elif self._status_label.isVisible():
            self._status_label.setText("")
            self._status_label.setVisible(False)
        if text_changed and self.isVisible():
            self.reposition_to_target()

    def _apply_voice_banner_styles(self) -> None:
        t = self._theme
        dot_color = (
            t.danger if (self._voice_banner_recording or self._voice_banner_error)
            else t.resolve_accent(self._dynamic_accent_key)
        )
        bg = "rgba(48, 16, 22, 165)" if self._voice_banner_recording else "rgba(255, 255, 255, 14)"
        self._voice_banner.setFont(QFont(t.font_family, 9))
        self._voice_banner.setStyleSheet(
            f"color: {t.text_primary.name()}; background: {bg}; "
            f"padding: 4px 8px; border-left: 3px solid {dot_color.name()}; border-radius: 2px;"
        )

    def set_voice_banner(self, text: str | None, *, recording: bool = False, error: bool = False) -> None:
        cleaned = (text or "").strip()
        if not cleaned:
            was_visible = self._voice_banner.isVisible()
            self._voice_banner_text = ""
            self._voice_banner_recording = False
            self._voice_banner_error = False
            if was_visible:
                self._voice_banner.setText("")
                self._voice_banner.setVisible(False)
                if self.isVisible():
                    self.reposition_to_target()
            return

        changed = (
            cleaned != self._voice_banner_text
            or recording != self._voice_banner_recording
            or error != self._voice_banner_error
            or not self._voice_banner.isVisible()
        )
        self._voice_banner_text = cleaned
        self._voice_banner_recording = recording
        self._voice_banner_error = error
        t = self._theme
        dot_color = t.danger if (recording or error) else t.resolve_accent(self._dynamic_accent_key)
        self._voice_banner.setText(
            f"<b style='color:{dot_color.name()};'>●</b> "
            f"<span style='color:{t.text_primary.name()};'>{html.escape(cleaned)}</span>"
        )
        self._apply_voice_banner_styles()
        self._voice_banner.setVisible(True)
        if not self.isVisible():
            self._show_animated()
        elif changed:
            self.reposition_to_target()

    def _resolve_nav_tone_color(self, tone: str | None) -> QColor:
        t = self._theme
        if tone == "danger":
            return t.danger
        if tone == "warning":
            return t.warning
        if tone == "safe":
            return t.safe
        return t.resolve_accent(self._dynamic_accent_key)

    def _apply_objective_nav_styles(self, tone: str | None = None) -> None:
        t = self._theme
        tone_color = self._resolve_nav_tone_color(tone)
        self._nav_compass.set_theme(t, accent_key=self._dynamic_accent_key)
        self._nav_compass.set_accent_override(tone_color)
        self._nav_title_label.setFont(QFont(t.font_family, 9, QFont.Weight.Bold))
        self._nav_sub_label.setFont(QFont(t.font_family, 8))
        self._nav_dist_label.setFont(QFont(t.mono_font, 10, QFont.Weight.Bold))
        self._nav_bar.setStyleSheet(
            f"QFrame#hudNavBar {{ background: rgba(0, 0, 0, 72); "
            f"border: 1px solid rgba(255,255,255,22); "
            f"border-left: 2px solid {tone_color.name()}; border-radius: 2px; }}"
        )
        self._nav_title_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent; border: none;")
        self._nav_sub_label.setStyleSheet(f"color: {t.text_muted.name()}; background: transparent; border: none;")
        self._nav_dist_label.setStyleSheet(f"color: {tone_color.name()}; background: transparent; border: none;")

    def set_objective_nav(self, nav: dict[str, Any] | None) -> None:
        if not isinstance(nav, dict):
            bearing = None
            label = ""
        else:
            raw_b = nav.get("bearing_deg")
            bearing = float(raw_b) if isinstance(raw_b, (int, float)) and not isinstance(raw_b, bool) and math.isfinite(raw_b) else None
            label = str(nav.get("label") or "").strip()

        if bearing is None or not label:
            was_visible = self._nav_bar.isVisible()
            self._objective_nav = None
            self._nav_render_key = None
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
        dist_m = float(raw_d) if isinstance(raw_d, (int, float)) and not isinstance(raw_d, bool) and math.isfinite(raw_d) else None
        vertical = str(nav.get("vertical") or "").strip()
        tone = str(nav.get("tone") or "accent").strip() or "accent"

        dir_label = bearing_to_direction_label(bearing)
        arrow = bearing_to_arrow(bearing)
        dist_txt = (
            "◎ 附近" if dist_m is not None and dist_m < 4.0
            else f"{dist_m:.0f}m" if dist_m is not None and dist_m < 1000.0
            else f"{dist_m / 1000.0:.1f}km" if dist_m is not None
            else ""
        )
        text_key = (label, sub, dir_label, arrow, vertical, dist_txt, tone)
        self._objective_nav = dict(nav)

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
            vert_html = (
                f"&nbsp;&nbsp;<span style='color:{t.warning.name()}; font-weight:bold;'>"
                f"{vert_arrow} {html.escape(vertical)}</span>"
            )
        section_head = "导航 · 避险:" if tone == "danger" else "导航 · 目标:"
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

        if dist_m is not None and dist_m < 4.0:
            self._nav_dist_label.setStyleSheet(f"color: {t.safe.name()}; background: transparent; border: none;")
        else:
            self._nav_dist_label.setStyleSheet(f"color: {tone_color.name()}; background: transparent; border: none;")
        self._nav_dist_label.setText(dist_txt)
        self._apply_objective_nav_styles(tone)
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
        tier_labels: dict[str, str] | None = None,
    ) -> None:
        self._secondary_action_label = secondary_action_label
        default_tiers = {"direction": "L1 · 方向", "approach": "L2 · 思路", "walkthrough": "L3 · 步骤"}
        if isinstance(tier_labels, dict):
            for k in ("direction", "approach", "walkthrough"):
                val = tier_labels.get(k)
                if isinstance(val, str) and val.strip():
                    default_tiers[k] = val.strip()
        self._tier_labels = default_tiers
        self._current_game_id = game_id
        self._current_display_name = display_name or game_id
        self._theme = ThemeSpec(ui_theme)
        self._dynamic_accent_key = None
        self.set_objective_nav(None)
        self._game_badge.setText(self._current_display_name.split("(")[0].strip() or game_id)
        self._apply_theme_styles()
        self._refresh_footer_text()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        accent = t.resolve_accent(self._dynamic_accent_key)
        self._compass.set_theme(t, accent_key=self._dynamic_accent_key)
        self._apply_objective_nav_styles(str((self._objective_nav or {}).get("tone") or "accent"))

        is_hybrid = t.style_preset == "tactical_hybrid"
        title_font = QFont(t.font_family, 12 if is_hybrid else 12, QFont.Weight.Bold)
        body_font = QFont(t.font_family, 10)
        meta_font = QFont(t.mono_font, 8)

        self._game_badge.setFont(meta_font)
        self._zone_badge.setFont(meta_font)
        self._tier_badge.setFont(meta_font)
        self._vlm_badge.setFont(meta_font)
        self._status_label.setFont(QFont(t.font_family, 8))
        self._apply_voice_banner_styles()
        self._title_label.setFont(title_font)
        self._body_label.setFont(body_font)
        self._enemy_label.setFont(QFont(t.font_family, 9))
        self._missables_label.setFont(QFont(t.font_family, 9))
        self._footer_label.setFont(meta_font)

        self._game_badge.setStyleSheet(
            f"color: {t.text_muted.name()}; font-weight: bold; background: transparent;"
            if is_hybrid
            else f"color: {t.text_muted.name()}; background: transparent;"
        )
        self._zone_badge.setStyleSheet(
            f"color: {accent.name()}; background: rgba(255,255,255,14); border: 1px solid rgba(255,255,255,24); "
            f"padding: 1px 6px; border-radius: 2px;"
            if is_hybrid
            else f"color: {accent.name()}; background: rgba(255,255,255,14); padding: 1px 6px; border-radius: 2px;"
        )
        self._tier_badge.setStyleSheet(
            f"color: #0B0E14; background: {accent.name()}; font-weight: bold; padding: 1px 7px; border-radius: 2px;"
        )
        self._vlm_badge.setStyleSheet(
            f"color: #0B0E14; background: {t.safe.name()}; font-weight: bold; padding: 1px 6px; border-radius: 2px;"
        )
        self._status_label.setStyleSheet(
            f"color: {t.text_muted.name()}; background: transparent; padding: 0px 2px;"
        )
        self._title_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._body_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._enemy_label.setStyleSheet(
            f"color: {t.text_primary.name()}; background: rgba(48, 14, 18, 175); padding: 6px 8px; "
            f"border-left: 3px solid {t.danger.name()}; border-radius: 2px;"
        )
        self._missables_label.setStyleSheet(
            f"color: {t.warning.name()}; background: rgba(0,0,0,65); padding: 4px 8px; "
            f"border-left: 2px solid {t.warning.name()}; border-radius: 2px;"
        )
        self._footer_label.setStyleSheet(
            f"color: {t.text_muted.name()}; background: transparent; "
            f"border-top: 1px solid rgba(255,255,255,22); padding-top: 6px; margin-top: 2px;"
            if is_hybrid
            else f"color: {t.text_muted.name()}; background: transparent;"
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _set_win32_clickthrough(int(self.winId()))
        if not self._track_timer.isActive():
            self._track_timer.start()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        self._track_timer.stop()

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        accent = t.resolve_accent(self._dynamic_accent_key)
        bw = t.border_width_px
        rect = self.rect().adjusted(bw, bw, -bw, -bw)
        radius = float(t.corner_radius_px)

        if t.style_preset == "tactical_hybrid":
            grad = QLinearGradient(float(rect.left()), float(rect.top()), float(rect.left()), float(rect.bottom()))
            grad.setColorAt(0.0, t.surface)
            grad.setColorAt(1.0, t.background)
            painter.setBrush(grad)
        else:
            painter.setBrush(t.background)
        painter.setPen(QPen(t.border, bw))
        painter.drawRoundedRect(rect, radius, radius)

        # Accent top bar
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRect(rect.left() + 1, rect.top() + 1, max(1, rect.width() - 2), t.top_accent_bar_px)
        if t.style_preset == "tactical_hybrid":
            painter.setBrush(QColor(255, 255, 255, 22))
            painter.drawRect(rect.left() + 1, rect.top() + 1 + t.top_accent_bar_px, max(1, rect.width() - 2), 1)

        # Optional subtle scanlines (e.g., RE4 attache theme)
        if t.scanline_opacity > 0:
            line_color = QColor(255, 255, 255, int(round(t.scanline_opacity * 120)))
            painter.setPen(line_color)
            for y in range(rect.top() + 4, rect.bottom() - 8, 4):
                painter.drawLine(rect.left() + 2, y, rect.right() - 2, y)

        # Countdown light bar drawn cleanly inside bottom padding
        if self._show_ttl_bar:
            bar_x = rect.left() + 4
            bar_w = max(1, rect.width() - 8)
            bar_y = rect.bottom() - 5
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 32))
            painter.drawRoundedRect(bar_x, bar_y, bar_w, 3, 1.5, 1.5)
            clamped_ratio = max(0.0, min(1.0, self._ttl_ratio))
            fill_w = int(round(bar_w * clamped_ratio))
            if fill_w > 0:
                rem_ms = clamped_ratio * self._ttl_total_ms
                bar_color = t.warning if rem_ms <= self._fade_window_ms else accent
                painter.setBrush(bar_color)
                painter.drawRoundedRect(bar_x, bar_y, fill_w, 3, 1.5, 1.5)
        painter.end()

    def show_loading(self, level: HintLevel, message: str, *, used_screen: bool = False) -> None:
        self._tier_badge.setText(self._tier_labels.get(level, level.upper()))
        self._vlm_badge.setVisible(used_screen)
        self._legacy_bearing_deg = None
        if self._objective_nav is None:
            self._compass.set_bearing(None)
        self._active_target_poi_id = None
        self._title_label.setText("正在分析当前局势...")
        self._body_label.setText(message)
        self._enemy_label.setVisible(False)
        self._missables_label.setVisible(False)
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        self._ttl_ratio = 1.0
        self._show_animated()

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
            if t.style_preset == "tactical_hybrid" and "\n" in self._active_raw_body:
                accent = t.resolve_accent(self._dynamic_accent_key)
                formatted_lines: list[str] = []
                for raw_line in self._active_raw_body.splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    tag_match = re.match(r"^(阶段|目标|行动|理由|操作|避免|重判|依据|不确定性|来源)：(.*)$", line)
                    step_match = re.match(r"^(\d+\.)\s*(.*)$", line)
                    if tag_match:
                        label, rest = tag_match.group(1), tag_match.group(2).strip()
                        tag_color = (
                            t.danger.name() if label == "避免"
                            else t.text_muted.name() if label in ("依据", "不确定性", "来源")
                            else accent.name()
                        )
                        formatted_lines.append(
                            f"<b style='color:{tag_color};'>{html.escape(label)}：</b>{html.escape(rest)}"
                        )
                    elif step_match:
                        num, rest = step_match.group(1), step_match.group(2).strip()
                        formatted_lines.append(
                            f"<b style='color:{accent.name()};'>{html.escape(num)}</b> {html.escape(rest)}"
                        )
                    else:
                        formatted_lines.append(html.escape(line))
                body_html = f"<div style='line-height:1.42;'>{'<br/>'.join(formatted_lines)}</div>"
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
        show: bool = True,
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
    ) -> None:
        self._tier_badge.setText(self._tier_labels.get(hint.hint_level, hint.hint_level.upper()))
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

        self._title_label.setText(hint.title)
        live_bearing = hint.direction_deg
        if target_poi_id and target_poi_id in parsed_anchors and live_frame is not None:
            st = resolve_anchor_state(
                parsed_anchors[target_poi_id],
                live_frame,
                zone_group_divisor=zone_group_divisor,
            )
            if self._live_location_title:
                self._refresh_location_title(parsed_anchors[target_poi_id], st)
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
        self._show_ttl_bar = not self._pinned
        if not show:
            return
        if not self._pinned:
            self._ttl_timer.start()
        self._show_animated()
        self.update()

    def _refresh_location_title(self, anchor: SpatialAnchor, state: dict[str, Any]) -> bool:
        title = anchor.name
        if state["status"] == "collected":
            title += " · 已拾取"
            self._active_target_poi_id = None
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
            st = resolve_anchor_state(
                self._active_anchors[self._active_target_poi_id],
                frame,
                zone_group_divisor=zone_group_divisor,
            )
            if self._live_location_title:
                changed = self._refresh_location_title(self._active_anchors[self._active_target_poi_id], st)
            new_bearing = None if st["status"] == "collected" else st["bearing_deg"]
            self._legacy_bearing_deg = new_bearing
            nav_bearing = (
                self._objective_nav.get("bearing_deg")
                if isinstance(self._objective_nav, dict)
                and isinstance(self._objective_nav.get("bearing_deg"), (int, float))
                and not isinstance(self._objective_nav.get("bearing_deg"), bool)
                and math.isfinite(self._objective_nav.get("bearing_deg"))
                else None
            )
            display_bearing = float(nav_bearing) if nav_bearing is not None else new_bearing
            if display_bearing != self._compass._bearing_deg:
                self._compass.set_bearing(display_bearing)
                changed = True

        if self._active_body_template and "{{loc:" in self._active_body_template:
            new_body_html = self._format_body_html(frame, zone_group_divisor)
            if new_body_html != self._last_body_html:
                self._last_body_html = new_body_html
                self._body_label.setText(new_body_html)
                changed = True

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

    def _show_animated(self) -> None:
        self.setWindowOpacity(0.98)
        self.reposition_to_target()
        if not self.isVisible():
            self.show()
            _set_win32_clickthrough(int(self.winId()))

    def hide_with_fade(self) -> None:
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        if not self.isVisible():
            return
        self.hide()
        self.setWindowOpacity(0.98)
        self.became_hidden.emit()

    def fade_out_hint(self, duration_ms: int = 320) -> None:
        """Fade out the main HUD panel smoothly without interrupting voice playback."""
        if not self.isVisible():
            return
        self._ttl_timer.stop()
        self._show_ttl_bar = False
        steps = max(1, duration_ms // 40)
        timer = QTimer(self)
        timer.setInterval(40)
        state = {"step": 0}

        def _tick() -> None:
            state["step"] += 1
            if state["step"] >= steps or not self.isVisible():
                timer.stop()
                timer.deleteLater()
                self.hide()
                self.setWindowOpacity(0.98)
                self.became_hidden.emit()
                return
            self.setWindowOpacity(round(0.98 * (1.0 - state["step"] / steps), 3))

        timer.timeout.connect(_tick)
        timer.start()

    def set_voice_stream_text(self, title: str, text: str) -> None:
        """Update main HUD panel incrementally during real-time streaming voice output."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        self._tier_badge.setText("F1 · 语音")
        self._vlm_badge.setVisible(False)
        self._title_label.setText(title)
        self._active_target_poi_id = None
        self._active_raw_body = cleaned
        self._active_body_template = None
        self._last_body_html = html.escape(cleaned).replace("\n", "<br/>")
        self._body_label.setText(self._last_body_html)
        if not self.isVisible():
            self._show_animated()
        else:
            self.reposition_to_target()
            self.update()

    def _tick_ttl(self) -> None:
        self._update_ttl()

    def _update_ttl(self, now_mono: float | None = None) -> float:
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
        elif abs(self.windowOpacity() - 0.98) > 0.01:
            self.setWindowOpacity(0.98)
        self.update()
        return remaining_ms

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self._ttl_timer.stop()
            self._show_ttl_bar = False
            self.hide()
            self.setWindowOpacity(0.98)
            self.became_hidden.emit()
        else:
            self._show_animated()

    def _track_game_window(self) -> None:
        if self.isVisible():
            self.reposition_to_target()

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
        l, t, r, b = rect_override
        target_logical = QRect(l, t, max(100, r - l), max(100, b - t))
    elif game_id and QApplication.platformName() == "windows":
        win = find_game_window_rect(game_id, games_dir)
        if win is not None:
            l, t, r, b = win.client_rect
            dpr = 1.0
            cx, cy = (l + r) // 2, (t + b) // 2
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
                int(round(l / dpr)),
                int(round(t / dpr)),
                max(200, int(round((r - l) / dpr))),
                max(160, int(round((b - t) / dpr))),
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
    if layout is not None and layout.hasHeightForWidth():
        calc_h = layout.totalHeightForWidth(hud_w)
        req_h = max(calc_h, layout.minimumSize().height())
    else:
        req_h = max(
            layout.sizeHint().height() if layout is not None else 0,
            layout.minimumSize().height() if layout is not None else 0,
            widget.sizeHint().height(),
        )
    eff_top = min(margin_top, max(16, int(target_logical.height() * 0.14)))
    max_h = max(180, target_logical.height() - eff_top - 16)
    hud_h = max(64, min(req_h, max_h))

    if "left" in anchor:
        x = target_logical.left() + margin_side
    else:
        x = target_logical.right() - hud_w - margin_side + 1

    if "bottom" in anchor:
        y = target_logical.bottom() - hud_h - margin_side + 1
    else:
        y = target_logical.top() + eff_top

    x = max(target_logical.left() + 6, min(x, target_logical.right() - hud_w - 6))
    y = max(target_logical.top() + 6, min(y, target_logical.bottom() - hud_h - 6))
    target_rect = QRect(x, y, hud_w, hud_h)
    if widget.geometry() != target_rect:
        widget.setGeometry(target_rect)
    return target_rect


class CollectiblesOverlayWindow(QWidget):
    """Always-on, left-anchored live dynamic collectible navigator toggled by the configured shortcut."""

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(None)
        self.games_dir = games_dir
        self._theme = ThemeSpec()
        self._current_game_id: str | None = None
        self._bindings = load_hotkey_bindings()
        self._dynamic_accent_key: str | None = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._build_ui()
        self._apply_theme_styles()

        self._track_timer = QTimer(self)
        self._track_timer.setInterval(250)
        self._track_timer.timeout.connect(self._track_game_window)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(6)

        header = QHBoxLayout()
        header.setSpacing(6)
        header.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        badge_policy = QSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._title_badge = QLabel("全收集导航")
        self._zone_badge = QLabel("")
        self._zone_badge.setVisible(False)
        self._count_badge = QLabel("0 项")
        for badge in (self._title_badge, self._zone_badge, self._count_badge):
            badge.setSizePolicy(badge_policy)
        header.addWidget(self._title_badge)
        header.addWidget(self._zone_badge)
        header.addStretch(1)
        header.addWidget(self._count_badge)
        root.addLayout(header)

        self._list_label = QLabel("")
        self._list_label.setWordWrap(True)
        self._list_label.setTextFormat(Qt.TextFormat.RichText)
        root.addWidget(self._list_label)

        self._footer_label = QLabel("")
        self._footer_label.setWordWrap(True)
        self._footer_label.setTextFormat(Qt.TextFormat.RichText)
        self._footer_label.setSizePolicy(QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed))
        root.addWidget(self._footer_label)
        self._refresh_footer_text()

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        self._bindings = bindings
        self._refresh_footer_text()

    def _refresh_footer_text(self) -> None:
        t = self._theme
        if t.style_preset == "tactical_hybrid":
            self._footer_label.setText(
                f"<span style='background:rgba(255,255,255,20); color:{t.text_primary.name()}; "
                f"padding:1px 4px; border-radius:2px; font-weight:bold;'>{html.escape(self._bindings.toggle_collectibles)}</span> "
                f"<span style='color:{t.text_muted.name()};'>关闭 · 动态实时方位</span>"
            )
        else:
            self._footer_label.setText(html.escape(f"{self._bindings.toggle_collectibles} 关闭  ·  动态实时方位"))

    def set_dynamic_accent(self, accent_key: str | None) -> None:
        cleaned = accent_key.strip() if isinstance(accent_key, str) and accent_key.strip() else None
        if cleaned != self._dynamic_accent_key:
            self._dynamic_accent_key = cleaned
            self._apply_theme_styles()
            self.update()

    def apply_theme(self, game_id: str, ui_theme: dict[str, Any] | None) -> None:
        self._current_game_id = game_id
        self._theme = ThemeSpec(ui_theme)
        self._dynamic_accent_key = None
        self._apply_theme_styles()
        self._refresh_footer_text()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        accent = t.resolve_accent(self._dynamic_accent_key)
        meta_font = QFont(t.mono_font, 8)
        self._title_badge.setFont(QFont(t.font_family, 10, QFont.Weight.Bold))
        self._zone_badge.setFont(meta_font)
        self._count_badge.setFont(meta_font)
        self._list_label.setFont(QFont(t.font_family, 9))
        self._footer_label.setFont(meta_font)

        self._title_badge.setStyleSheet(f"color: {accent.name()}; background: transparent;")
        self._zone_badge.setStyleSheet(
            f"color: {t.text_primary.name()}; background: rgba(255,255,255,14); padding: 1px 6px; border-radius: 2px;"
        )
        self._count_badge.setStyleSheet(
            f"color: #0B0E14; background: {accent.name()}; font-weight: bold; padding: 1px 6px; border-radius: 2px;"
        )
        self._list_label.setStyleSheet(f"color: {t.text_primary.name()}; background: transparent;")
        self._footer_label.setStyleSheet(
            f"color: {t.text_muted.name()}; background: transparent; "
            f"border-top: 1px solid rgba(255,255,255,22); padding-top: 5px;"
            if t.style_preset == "tactical_hybrid"
            else f"color: {t.text_muted.name()}; background: transparent;"
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        _set_win32_clickthrough(int(self.winId()))
        if not self._track_timer.isActive():
            self._track_timer.start()

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)
        self._track_timer.stop()

    def _track_game_window(self) -> None:
        if self.isVisible():
            self.reposition_to_target()

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        accent = t.resolve_accent(self._dynamic_accent_key)
        bw = t.border_width_px
        rect = self.rect().adjusted(bw, bw, -bw, -bw)
        radius = float(t.corner_radius_px)

        if t.style_preset == "tactical_hybrid":
            grad = QLinearGradient(float(rect.left()), float(rect.top()), float(rect.left()), float(rect.bottom()))
            grad.setColorAt(0.0, t.surface)
            grad.setColorAt(1.0, t.background)
            painter.setBrush(grad)
        else:
            painter.setBrush(t.background)
        painter.setPen(QPen(t.border, bw))
        painter.drawRoundedRect(rect, radius, radius)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawRect(rect.left() + 1, rect.top() + 1, max(1, rect.width() - 2), t.top_accent_bar_px)

        if t.scanline_opacity > 0:
            line_color = QColor(255, 255, 255, int(round(t.scanline_opacity * 120)))
            painter.setPen(line_color)
            for y in range(rect.top() + 4, rect.bottom() - 8, 4):
                painter.drawLine(rect.left() + 2, y, rect.right() - 2, y)
        painter.end()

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
        total_count = 0
        if t.style_preset == "tactical_hybrid":
            rows: list[str] = []
            for raw_line in body.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if "：" in line:
                    head, rest = line.split("：", 1)
                    items = [seg.strip() for seg in rest.split("；") if seg.strip()]
                    spec = styles.get(head) if isinstance(styles.get(head), dict) else None
                    tag_text = str(spec.get("tag") or head) if spec else head
                    tag_color = tone_map.get(str(spec.get("tone") or ""), t.accent.name()) if spec else t.accent.name()
                    for item in items:
                        total_count += 1
                        rows.append(
                            f"<span style='color:{tag_color};'>[{html.escape(tag_text)}]</span> "
                            f"<b style='color:{t.text_primary.name()};'>{html.escape(item)}</b>"
                        )
                else:
                    total_count += 1
                    rows.append(html.escape(line))
            body_html = f"<div style='line-height:1.45;'>{'<br/>'.join(rows)}</div>"
        else:
            lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
            total_count = len(lines)
            body_html = html.escape(body).replace("\n", "<br/>")

        title_text = title.strip() or "任务简报"
        zone_text = badge_label.strip() if isinstance(badge_label, str) and badge_label.strip() else ""
        count_text = f"共 {total_count} 项"
        if (
            self._title_badge.text() == title_text
            and self._zone_badge.text() == zone_text
            and self._zone_badge.isVisible() == bool(zone_text)
            and self._count_badge.text() == count_text
            and self._list_label.text() == body_html
        ):
            return

        self._title_badge.setText(title_text)
        if zone_text:
            self._zone_badge.setText(zone_text)
            self._zone_badge.show()
        else:
            self._zone_badge.setText("")
            self._zone_badge.hide()
        self._count_badge.setText(count_text)
        self._count_badge.show()
        footer_text = footer_label.strip() or "关闭 · 当前任务简报"
        self._footer_label.setText(
            f"<span style='background:rgba(255,255,255,20); color:{t.text_primary.name()}; "
            f"padding:1px 4px; border-radius:2px; font-weight:bold;'>{html.escape(self._bindings.toggle_collectibles)}</span> "
            f"<span style='color:{t.text_muted.name()};'>{html.escape(footer_text)}</span>"
            if t.style_preset == "tactical_hybrid"
            else html.escape(f"{self._bindings.toggle_collectibles} {footer_text}")
        )
        self._list_label.setText(body_html)
        self.reposition_to_target()

    def render_snapshot(self, snapshot: CollectibleNavSnapshot | None, *, map_points: bool = False,
                        progress_verified: bool = False) -> None:
        t = self._theme
        title = "附近未完成" if progress_verified else "附近点位 · 进度待核实"
        self._title_badge.setText(title if map_points else "全收集导航")
        self._count_badge.show()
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

        self._count_badge.setText(f"点位 {snapshot.total_remaining}" if map_points else f"未集 {snapshot.total_remaining}")
        if snapshot.total_remaining == 0:
            empty_text = "附近暂无符合章节条件的点位" if map_points else "✓ 本区收集点已全部清空"
            self._list_label.setText(f"<b style='color:{t.safe.name()};'>{empty_text}</b>")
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
            rows.append(f"<span style='color:{t.text_muted.name()};'>… 另有 {overflow} 个较远点位</span>")

        for ctr in snapshot.counters:
            rows.append(
                f"<span style='color:{t.warning.name()};'>[{html.escape(ctr.kind_label)}]</span> "
                f"<b style='color:{t.text_primary.name()};'>{html.escape(ctr.name)}</b> "
                f"<span style='color:{t.warning.name()};'>×{ctr.remaining_count} 本区未收集</span>"
            )

        body = "<br/>".join(rows)
        if self._list_label.text() != body:
            self._list_label.setText(body)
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
            margin_top=20 if self._theme.style_preset == "tactical_hybrid" else 16,
            margin_side=self._theme.margin_side_px,
        )

    def show_nav(self) -> None:
        self.setWindowOpacity(0.95)
        self.reposition_to_target()
        if not self.isVisible():
            self.show()
            _set_win32_clickthrough(int(self.winId()))


class QuickAskPopup(QWidget):
    """Floating quick-ask & player-correction input bar toggled by F9."""

    submitted = pyqtSignal(str, str, str, bool)  # question, hint_level, correction, include_screen

    def __init__(self) -> None:
        super().__init__(None)
        self._theme = ThemeSpec()
        self._game_id: str | None = None
        self._draft_generation = 0
        self._pending_submit = False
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

        self._voice_status = QLabel("提示：游戏内按住 F1 可不切出游戏实时语音提问与听取播报。")
        self._voice_status.setWordWrap(True)
        layout.addWidget(self._voice_status)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._cancel_btn = QPushButton("取消")
        self._cancel_btn.clicked.connect(self.close_and_return_focus)
        self._send_btn = QPushButton("发送指引")
        self._send_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._send_btn)
        layout.addLayout(btn_row)

    def set_theme(self, game_id: str | None, theme: ThemeSpec) -> None:
        self._game_id = game_id
        self._theme = theme
        self._apply_styles()
        self.update()

    def _apply_styles(self) -> None:
        t = self._theme
        self._header.setFont(QFont(t.font_family, 10, QFont.Weight.Bold))
        self._header.setStyleSheet(f"color: {t.accent.name()};")
        input_css = (
            f"QLineEdit {{ background: rgba(10,12,16,220); color: {t.text_primary.name()}; "
            f"border: 1px solid {t.border.name()}; padding: 6px 8px; border-radius: 3px; }}"
            f"QLineEdit:focus {{ border: 1px solid {t.accent.name()}; }}"
        )
        self._question_input.setStyleSheet(input_css)
        self._correction_input.setStyleSheet(input_css)
        for rb in (self._r1, self._r2, self._r3, self._screen_chk):
            rb.setStyleSheet(f"color: {t.text_primary.name()};")
        self._send_btn.setStyleSheet(
            f"background: {t.accent.name()}; color: #101216; font-weight: bold; padding: 5px 12px; border-radius: 3px;"
        )
        self._cancel_btn.setStyleSheet(
            f"background: rgba(255,255,255,25); color: {t.text_primary.name()}; padding: 5px 12px; border-radius: 3px;"
        )
        self._voice_status.setStyleSheet(f"color: {t.text_muted.name()};")

    def hideEvent(self, event: Any) -> None:
        super().hideEvent(event)

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        rect = self.rect().adjusted(1, 1, -1, -1)
        radius = float(t.corner_radius_px if t.style_preset == "tactical_hybrid" else max(4, t.corner_radius_px))
        if t.style_preset == "tactical_hybrid":
            grad = QLinearGradient(float(rect.left()), float(rect.top()), float(rect.left()), float(rect.bottom()))
            grad.setColorAt(0.0, t.surface)
            grad.setColorAt(1.0, t.background)
            painter.setBrush(grad)
        else:
            painter.setBrush(t.surface)
        painter.setPen(QPen(t.border if t.style_preset == "tactical_hybrid" else t.accent, 1.5))
        painter.drawRoundedRect(rect, radius, radius)
        if t.style_preset == "tactical_hybrid":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(t.accent)
            painter.drawRect(rect.left() + 1, rect.top() + 1, max(1, rect.width() - 2), t.top_accent_bar_px)
        painter.end()

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close_and_return_focus()
            return
        super().keyPressEvent(event)

    def open_centered(self) -> None:
        win = find_game_window_rect(self._game_id) if self._game_id else None
        if win is not None:
            l, t, r, b = win.client_rect
            dpr = 1.0
            primary = QApplication.primaryScreen()
            if primary:
                dpr = primary.devicePixelRatio() or 1.0
            cx = int(round(((l + r) / 2.0) / dpr))
            cy = int(round(((t + b) / 2.0) / dpr))
        else:
            primary = QApplication.primaryScreen()
            geo = primary.availableGeometry() if primary else QRect(0, 0, 1280, 720)
            cx, cy = geo.center().x(), geo.center().y()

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
        # Give the game a chance to regain foreground focus before capture.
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
            "voice_ask": "按住实时语音提问（不切出游戏）",
            "fade_hud": "渐隐主提示（不打断语音）",
            "screen_analyze": "单独单帧截屏分析 (VLM)",
            "quick_ask": "唤出悬浮提问 / 玩家纠偏框",
            "toggle_hud": "显示 / 隐藏 HUD 悬浮窗",
        }
        for key, label in labels.items():
            edit = QKeySequenceEdit(QKeySequence(getattr(bindings, key).replace("Num ", "Num+")))
            self._edits[key] = edit
            err = reg_status.get(key)
            if err in (None, "raw_input"):
                suffix = " (OK)"
            elif err.startswith("fallback_polling"):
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
            data[key] = spec
        self._result_bindings = HotkeyBindings.model_validate(data)
        self.accept()

    def result_bindings(self) -> HotkeyBindings:
        return self._result_bindings


_HUD_UNSET = object()


class HudAppController(QObject):
    """Bridges WS telemetry stream, global hotkeys, and themed transparent HUD."""

    games_loaded = pyqtSignal(dict)
    telemetry_received = pyqtSignal(dict)
    event_received = pyqtSignal(dict)
    hud_hint_received = pyqtSignal(dict)
    guide_response = pyqtSignal(int, str, dict)
    hotkey_action_signal = pyqtSignal(str)
    voice_event = pyqtSignal(dict)

    def __init__(
        self,
        app: QApplication,
        server_url: str,
        initial_game_id: str | None = None,
        games_dir: Path | None = None,
        hotkeys_path: Path | None = None,
        *,
        pinned: bool = False,
        auto_analysis: bool = False,
        guide_screen_mode: str = "auto",
    ) -> None:
        super().__init__()
        self.app = app
        self.server_url = server_url.rstrip("/")
        self.games_dir = games_dir
        self._shared_hotkeys = hotkeys_path or DEFAULT_HOTKEYS_PATH
        self._games_catalog: dict[str, dict[str, Any]] = discover_manifests(games_dir)
        self._active_game_id: str | None = initial_game_id
        self._guide_screen_mode = guide_screen_mode
        self._auto = None
        self._initial_auto_game = initial_game_id
        entry = self._games_catalog.get(initial_game_id, {})
        if auto_analysis and entry.get("manifest", {}).get("auto_analysis"):
            from importlib import import_module
            module = import_module(f"games.{entry['directory']}.auto_analysis")
            self._auto = module.AutoAnalyzer()
        self._auto_hidden = False
        self._last_zone_label: str | None = None
        self._hud_suppressed = False
        self._resume_hud = False
        self._resume_collectibles = False
        self._suppression_generation = 0
        self._request_scope: tuple | None = None
        self._guide_scope: str | None = None
        self._guide_generation = 0
        self._last_context_key: tuple[Any, ...] = (initial_game_id, None, None, None)
        self._request_in_flight = False
        self._progressive = ProgressiveTriggerState(reset_timeout_sec=45.0)
        self._cached_bundle: dict[str, Any] | None = None
        self._bundle_received_at = 0.0
        self._cached_tier_idx: int = -1
        self._active_tier_idx: int = -1
        self._last_tier_wp: tuple[str, float, float] | None = None
        self._tier_wp_session: str | None = None
        self._tier_wp_token: str | None = None
        self._tier_wp_status: str = "idle"
        self._tier_wp_tier_idx: int | None = None
        self._consumed_tier_receipts: set[tuple[str | None, str]] = set()
        self._preview_bundle: dict[str, Any] | None = None
        self._desired_tier_idx: int = 0
        self._briefing_auto_shown_scope: str | None = None
        self._briefing_dismissed_scope: str | None = None
        self._briefing_was_auto_shown: bool = False
        self._voice_issue_shown: bool = False

        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws_thread: threading.Thread | None = None
        self._ws_task: asyncio.Task | None = None
        self._tray: QSystemTrayIcon | None = None
        self._knowledge_engine = FileKnowledgeEngine(games_dir=games_dir)
        self._latest_frame: TelemetryFrame | None = None
        self._collectible_scan: tuple[tuple[str, int | None], tuple[float, float, float], list[PoiEntry]] | None = None

        self.hud = HudOverlayWindow(games_dir=games_dir)
        self.hud.became_hidden.connect(self._on_hud_hidden)
        self.collectibles_hud = CollectiblesOverlayWindow(games_dir=games_dir)
        self._waypoint_picker: WaypointPicker | None = None
        self._pending_waypoint: tuple[str, PoiEntry] | None = None
        self.quick_ask = QuickAskPopup()
        self.quick_ask.submitted.connect(self._on_quick_ask_submitted)
        self._voice_settings: VoiceSettings = load_voice_settings()
        self._voice_audio = VoiceAudio(self.server_url)
        self._voice_release: threading.Event | None = None
        self._voice_saw_key_down = False
        self._voice_active = False
        self._voice_stream_buf = ""
        self._voice_question = ""
        self._last_altg_hint: str | None = None
        self._voice_reminder_cooldowns: dict[str, float] = {}
        self._voice_hold_timer = QTimer(self)
        self._voice_hold_timer.setInterval(15)
        self._voice_hold_timer.timeout.connect(self._poll_voice_release)
        self._voice_clear_timer = QTimer(self)
        self._voice_clear_timer.setSingleShot(True)
        self._voice_clear_timer.timeout.connect(lambda: self.hud.set_voice_banner(None))
        self.voice_event.connect(self._on_voice_event, Qt.ConnectionType.QueuedConnection)
        self._quick_ask_origin_scope: str | None = None
        self._quick_ask_origin_session: str | None = None
        self._preserve_ask_scope: tuple[str, float] | None = None
        self._nav_unlocked_scope: str | None = None
        self._latest_nav_payload: dict[str, Any] | None = None

        self._native_windows = app.platformName() == "windows"
        hwnd = int(self.hud.winId()) if self._native_windows else None
        self.hotkey_mgr = Win32HotkeyManager(self._emit_hotkey_action, hwnd, native_enabled=self._native_windows)
        if self._native_windows:
            app.installNativeEventFilter(self.hotkey_mgr)
        # Finish processing native keyboard messages before opening or closing Qt windows.
        self.hotkey_action_signal.connect(self._handle_hotkey_action, Qt.ConnectionType.QueuedConnection)

        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(30)
        self._fallback_timer.timeout.connect(self.hotkey_mgr.poll_fallback_hotkeys)
        self._load_game_hotkeys()
        self._frame_timeout = QTimer(self)
        self._frame_timeout.setSingleShot(True)
        self._frame_timeout.timeout.connect(self._expire_frame)

        self.games_loaded.connect(self._on_games_loaded)
        self.telemetry_received.connect(self._on_telemetry)
        self.event_received.connect(self._on_event)
        self.hud_hint_received.connect(self._on_ws_hud_hint)
        self.guide_response.connect(self._deliver_guide)

        if self._active_game_id:
            self._apply_game_theme(self._active_game_id)

        self._set_pinned(pinned, show_initial=pinned)
        self._setup_tray()
        print(f"[hud] ready server={self.server_url} game={self._active_game_id}", flush=True)
        print(f"[hud] hotkey_status={self._reg_status}", flush=True)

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
                            f"{self._bindings.voice_ask} 语音 · "
                            f"{self._bindings.screen_analyze} 识图 · "
                            f"{self._bindings.quick_ask} 提问 · "
                            f"{self._bindings.toggle_hud} 显隐"
                        ),
                    ),
                    used_screen=False,
                )
        elif self.hud.isVisible():
            self.hud._ttl_timer.start()

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray is not None:
            self._tray.hide()
            self._tray.deleteLater()
            self._tray = None
        tray = QSystemTrayIcon(_build_tray_icon(self.hud._theme.accent), self)
        tray.setToolTip("引路人 · 无缝实时攻略 HUD")
        menu = QMenu()

        act_prog = QAction(f"渐进引导 ({self._bindings.progressive_guide})", menu)
        act_prog.triggered.connect(lambda: self._handle_hotkey_action("progressive_guide"))
        act_col = QAction(f"全收集导航浮窗 ({self._bindings.toggle_collectibles})", menu)
        act_col.triggered.connect(lambda: self._handle_hotkey_action("toggle_collectibles"))
        act_voice = QAction(f"按住实时语音 ({self._bindings.voice_ask})", menu)
        act_voice.triggered.connect(lambda: self._handle_hotkey_action("voice_ask"))
        act_fade = QAction(f"渐隐主提示 ({self._bindings.fade_hud})", menu)
        act_fade.triggered.connect(lambda: self._handle_hotkey_action("fade_hud"))
        act_scr = QAction(f"单帧画面分析 ({self._bindings.screen_analyze})", menu)
        act_scr.triggered.connect(lambda: self._handle_hotkey_action("screen_analyze"))
        act_ask = QAction(f"快捷提问 / 纠偏 ({self._bindings.quick_ask})", menu)
        act_ask.triggered.connect(lambda: self._handle_hotkey_action("quick_ask"))
        act_tog = QAction(f"显示 / 隐藏 HUD ({self._bindings.toggle_hud})", menu)
        act_tog.triggered.connect(lambda: self._handle_hotkey_action("toggle_hud"))
        act_pin = QAction("常驻显示（不自动隐藏）", menu)
        act_pin.setCheckable(True)
        act_pin.setChecked(self._pinned)
        act_pin.toggled.connect(lambda checked: self._set_pinned(checked))
        act_cap = QAction("允许 OBS / 录屏捕获浮窗", menu)
        act_cap.setCheckable(True)
        act_cap.setChecked(_INCLUDE_HUD_IN_CAPTURE)
        act_cap.toggled.connect(self._set_capture_visibility)
        act_hk = QAction("热键设置...", menu)
        act_hk.triggered.connect(self._open_hotkey_settings)

        voice_menu = QMenu("语音设置", menu)
        for vid, vlabel in (
            ("stella", "音色：Stella (默认)"),
            ("tide", "音色：Tide"),
            ("local", "音色：本地"),
        ):
            act_v = QAction(vlabel, voice_menu)
            act_v.setCheckable(True)
            act_v.setChecked(self._voice_settings.voice_id == vid)
            act_v.triggered.connect(lambda _c=False, v=vid: self._update_voice_setting(voice_id=v))
            voice_menu.addAction(act_v)
        voice_menu.addSeparator()
        for pct in (0, 25, 35, 50):
            act_d = QAction(f"游戏降音：{pct}%", voice_menu)
            act_d.setCheckable(True)
            act_d.setChecked(self._voice_settings.duck_percent == pct)
            act_d.triggered.connect(lambda _c=False, d=pct: self._update_voice_setting(duck_percent=d))
            voice_menu.addAction(act_d)
        voice_menu.addSeparator()
        act_as = QAction("按需自动看图 (auto_screen)", voice_menu)
        act_as.setCheckable(True)
        act_as.setChecked(self._voice_settings.auto_screen)
        act_as.toggled.connect(lambda c: self._update_voice_setting(auto_screen=c))
        voice_menu.addAction(act_as)
        act_rem = QAction("主动语音提醒 (低血量/战术预警)", voice_menu)
        act_rem.setCheckable(True)
        act_rem.setChecked(self._voice_settings.reminders)
        act_rem.toggled.connect(lambda c: self._update_voice_setting(reminders=c))
        voice_menu.addAction(act_rem)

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
        menu.addAction(act_voice)
        menu.addAction(act_fade)
        menu.addAction(act_scr)
        menu.addAction(act_ask)
        menu.addAction(act_tog)
        menu.addAction(act_pin)
        menu.addAction(act_cap)
        if self._auto:
            action = menu.addAction("自动识图（发送前台游戏画面）")
            action.setCheckable(True)
            action.setChecked(self._auto.enabled)
            self._auto_action = action
            action.toggled.connect(self._auto.set_enabled)
            scan = menu.addAction("立即分析下一帧游戏画面")
            scan.triggered.connect(self._auto.request_scan)
        menu.addSeparator()
        menu.addMenu(voice_menu)
        menu.addAction(act_hk)
        menu.addMenu(theme_menu)
        menu.addSeparator()
        menu.addAction(act_quit)

        self._tray_menu = menu  # QSystemTrayIcon does not own its context menu.
        tray.setContextMenu(menu)
        tray.show()
        self._tray = tray

    def _preview_theme(self, game_id: str) -> None:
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

    def _load_game_hotkeys(self) -> None:
        options = self._hud_options(self._active_game_id)
        defaults = options.get("hotkey_defaults")
        path = self._shared_hotkeys
        bindings = load_hotkey_bindings(path)
        if defaults:
            path = path.with_suffix(f".{self._active_game_id}.json")
            bindings = load_hotkey_bindings(path) if path.is_file() else HotkeyBindings.model_validate(
                {**bindings.model_dump(), **defaults}
            )
        self.hotkeys_path = path
        self._bindings = bindings
        self._reg_status = self.hotkey_mgr.reload(bindings, options.get("hotkey_aliases"))
        if self.hotkey_mgr.has_fallback_bindings:
            self._fallback_timer.start()
        else:
            self._fallback_timer.stop()
        self.hud.set_bindings(bindings)
        self.collectibles_hud.set_bindings(bindings)
        if self._tray is not None:
            self._setup_tray()

    def _set_capture_visibility(self, enabled: bool) -> None:
        global _INCLUDE_HUD_IN_CAPTURE
        _INCLUDE_HUD_IN_CAPTURE = bool(enabled)
        _set_win32_capture_visibility(int(self.hud.winId()), _INCLUDE_HUD_IN_CAPTURE)
        _set_win32_capture_visibility(int(self.collectibles_hud.winId()), _INCLUDE_HUD_IN_CAPTURE)
        print(f"[hud] capture_visible={_INCLUDE_HUD_IN_CAPTURE}", flush=True)

    def _update_voice_setting(self, **kwargs: Any) -> None:
        self._voice_settings = self._voice_settings.model_copy(update=kwargs)
        save_voice_settings(self._voice_settings)
        if self._tray is not None:
            self._setup_tray()

    def _open_hotkey_settings(self) -> None:
        dlg = HotkeySettingsDialog(self._bindings, self._reg_status)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            save_hotkey_bindings(dlg.result_bindings(), self.hotkeys_path)
            self._load_game_hotkeys()
            print(f"[hud] hotkey_reloaded={self._reg_status}", flush=True)

    def _apply_game_theme(self, game_id: str) -> None:
        info = self._games_catalog.get(game_id) or {}
        manifest = info.get("manifest") or {}
        ui_theme = info.get("ui_theme")
        display_name = str(manifest.get("display_name") or game_id)
        label = "任务/收集" if self._hud_options(game_id).get("briefing_extension") else "收集"
        self.hud.apply_theme(
            game_id,
            ui_theme,
            display_name=display_name,
            secondary_action_label=label,
            tier_labels=self._hud_options(game_id).get("tier_labels"),
        )
        self.collectibles_hud.apply_theme(game_id, ui_theme)
        self.quick_ask.set_theme(game_id, self.hud._theme)
        if self._tray is not None:
            self._tray.setIcon(_build_tray_icon(self.hud._theme.accent))

    def _compute_collectibles_snapshot(self) -> CollectibleNavSnapshot | None:
        frame = self._latest_frame
        if frame is None:
            return None
        pack = self._knowledge_engine.load_pack(frame.game_id)
        radius = self._hud_options(frame.game_id).get("static_collectible_radius")
        position = frame.pose.position if frame.pose else None
        candidates = None
        if radius and position is not None and (frame.session is None or frame.session.mode != "mission"):
            from math import dist

            point = (position.x, position.y, position.z)
            chapter = frame.region.chapter if frame.region and frame.region.chapter is not None else pack.config.minimum_chapter_when_unknown
            cache_key = (frame.game_id, chapter)
            cached = self._collectible_scan
            if cached is None or cached[0] != cache_key or dist(cached[1], point) > 15:
                nearby = [poi for poi in pack.pois if poi.category in pack.config.collectible_kinds
                          and (poi.chapter is None or (chapter is not None and chapter >= poi.chapter))
                          and dist(point, (poi.position.x, poi.position.y, poi.position.z)) <= radius + 15]
                cached = self._collectible_scan = (cache_key, point, nearby)
            candidates = [poi for poi in cached[2] if dist(point, (poi.position.x, poi.position.y, poi.position.z)) <= radius]
        return build_collectible_navigation(
            frame,
            collectible_kinds=pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
            static_pois=candidates,
        )

    def _compute_supplies_snapshot(self) -> CollectibleNavSnapshot | None:
        frame = self._latest_frame
        if frame is None:
            return None
        pack = self._knowledge_engine.load_pack(frame.game_id)
        self._valuable_kinds_for_active(pack.config.valuable_kinds)
        self._priority_kinds_for_active(pack.config.priority_supply_kinds)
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

    def _valuable_kinds_for_active(self, kinds: list[str] | None) -> None:
        cleaned = {str(k).strip().lower() for k in (kinds or []) if str(k).strip()}
        if cleaned:
            self.hud._valuable_kinds = cleaned

    def _priority_kinds_for_active(self, kinds: list[str] | None) -> None:
        cleaned = {str(k).strip().lower() for k in (kinds or []) if str(k).strip()}
        self.hud._priority_supply_kinds = cleaned

    def _active_zone_divisor(self) -> int | None:
        gid = self._latest_frame.game_id if self._latest_frame is not None else self._active_game_id
        if not gid:
            return None
        try:
            return self._knowledge_engine.load_pack(gid).config.zone_group_divisor
        except Exception:
            return None

    def _refresh_collectibles_hud(self) -> None:
        options = self._hud_options(self._active_game_id)
        frame = self._latest_frame
        key = options.get("briefing_extension")
        if key and frame and (frame.objective or (frame.session and frame.session.mode == "mission")):
            badge = (
                frame.objective.current_text
                if frame.objective and frame.objective.current_text
                else self._last_zone_label
            )
            self.collectibles_hud.render_briefing(
                (frame.extensions or {}).get(key) or str(options.get("briefing_empty_text") or "当前任务暂无可用的简报条目。"),
                badge_label=badge,
                title=str(options.get("briefing_title") or "任务简报"),
                footer_label=str(options.get("briefing_footer") or "关闭 · 当前任务简报"),
                tag_styles=options.get("briefing_tag_tones"),
            )
            return
        snap = self._compute_collectibles_snapshot()
        status_key = options.get("collection_status_extension")
        verified = bool(frame and status_key and (frame.extensions or {}).get(status_key) == "complete")
        self.collectibles_hud.render_snapshot(
            snap, map_points=bool(options.get("static_collectible_radius")), progress_verified=verified,
        )

    def _on_hud_hidden(self) -> None:
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._active_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        self._progressive.reset()
        self._apply_objective_nav_with_gate(self._latest_nav_payload)
        print("[hud] hidden -> cache_cleared (next Alt+G starts fresh from L1)", flush=True)

    def _hud_options(self, game_id: str | None) -> dict[str, Any]:
        record = self._games_catalog.get(game_id or "", {})
        return record.get("manifest", {}).get("hud") or {}

    def _request_is_current(self) -> bool:
        return not self._hud_suppressed and (
            self._request_scope is None
            or self._request_scope == (self._last_context_key, self._suppression_generation)
        )

    def _build_instant_local_bundle(self, game_id: str) -> dict[str, Any] | None:
        frame = self._latest_frame
        if frame is None or frame.game_id != game_id:
            return None
        advisory = LocalAdvisory.from_frame(frame)
        if advisory is not None:
            spec = self._hud_options(game_id).get("local_hints") or {}
            ext = frame.extensions or {}
            dir_ov_key = spec.get("direction_override")
            dir_ov = ext.get(dir_ov_key) if isinstance(dir_ov_key, str) and dir_ov_key else None
            title_dir_key = spec.get("title_direction")
            title_dir = ext.get(title_dir_key) if isinstance(title_dir_key, str) and title_dir_key else None
            tiers_out: dict[str, Any] = {}
            for tier in ("direction", "approach", "walkthrough"):
                h = advisory.hint(game_id, tier)
                if tier == "direction":
                    updates: dict[str, Any] = {}
                    if isinstance(dir_ov, str) and dir_ov.strip():
                        updates["body"] = dir_ov.strip()
                    if isinstance(title_dir, str) and title_dir.strip():
                        updates["title"] = title_dir.strip()
                    if updates:
                        h = h.model_copy(update=updates)
                tiers_out[tier] = {"hud_hint": h.model_dump(mode="json")}
            return {
                "game_id": game_id,
                "lock_local": True,
                "tiers": tiers_out,
                "used_screen": False,
            }
        spec = self._hud_options(game_id).get("local_hints") or {}
        ext = frame.extensions or {}
        fields = {tier: ext.get(spec.get(tier, "")) for tier in ("direction", "approach", "walkthrough")}
        if spec.get("requires") and not ext.get(spec["requires"]):
            fields = {}
        if fields and all(isinstance(body, str) and body for body in fields.values()):
            dir_ov_key = spec.get("direction_override")
            dir_ov = ext.get(dir_ov_key) if isinstance(dir_ov_key, str) and dir_ov_key else None
            if isinstance(dir_ov, str) and dir_ov.strip():
                fields["direction"] = dir_ov.strip()
            title = ext.get(spec.get("title", "")) or frame.game_id
            title_dir = (
                ext.get(spec.get("title_direction", ""))
                if isinstance(spec.get("title_direction"), str) and spec.get("title_direction")
                else None
            ) or title
            bearing = ext.get(spec.get("bearing", ""))
            return {
                "game_id": game_id,
                "lock_local": True,
                "tiers": {tier: {"hud_hint": HudHint(
                    game_id=game_id,
                    hint_level=tier,
                    title=(title_dir if tier == "direction" else title),
                    body=body,
                    direction_deg=bearing,
                ).model_dump(mode="json")} for tier, body in fields.items()},
                "used_screen": False,
            }
        try:
            ctx_l1 = self._knowledge_engine.build_context(frame, hint_level="direction")
        except Exception:
            return None
        if not (ctx_l1.get("active_story_node") or ctx_l1.get("matched_cards") or ctx_l1.get("matched_enemies")):
            return None
        sug_l1 = ctx_l1.get("suggested_hud_hint")
        if not isinstance(sug_l1, dict) or not sug_l1.get("title") or not sug_l1.get("body"):
            return None

        from core.guide_agent import LlmGuideAgent

        follow_ups: dict[HintLevel, str | None] = {
            "direction": f"再按 {self._bindings.progressive_guide} 查看战术思路 (L2)",
            "approach": f"再按 {self._bindings.progressive_guide} 查看分步解法 (L3)",
            "walkthrough": None,
        }
        tiers: dict[str, Any] = {}
        for lvl in ("direction", "approach", "walkthrough"):
            lvl_typed: HintLevel = lvl  # type: ignore[assignment]
            ctx = ctx_l1 if lvl_typed == "direction" else self._knowledge_engine.build_context(frame, hint_level=lvl_typed)
            sug = ctx.get("suggested_hud_hint") if isinstance(ctx.get("suggested_hud_hint"), dict) else sug_l1
            if not isinstance(sug, dict) or not sug.get("title") or not sug.get("body"):
                sug = sug_l1
            hint_dict = {
                "game_id": game_id,
                "hint_level": lvl_typed,
                "title": str(sug["title"]),
                "body": str(sug["body"]),
                "direction_deg": sug.get("direction_deg"),
                "source_ref": sug.get("source_ref") if lvl_typed == "walkthrough" else None,
            }
            enemy_tactics = [
                c.model_dump(mode="json")
                for c in LlmGuideAgent._build_enemy_tactic_cards(ctx.get("matched_enemies"), lvl_typed)
            ]
            active_node = ctx.get("active_story_node")
            missables = (
                []
                if enemy_tactics
                else (
                    [str(m) for m in (active_node.get("missables") or [])[:3]]
                    if isinstance(active_node, dict)
                    else []
                )
            )
            tiers[lvl_typed] = {
                "hud_hint": hint_dict,
                "body_template": None,
                "missables": missables,
                "enemy_tactics": enemy_tactics,
                "follow_up_prompt": follow_ups[lvl_typed],
            }

        return {
            "game_id": game_id,
            "session_id": game_id,
            "tiers": tiers,
            "target_poi_id": None,
            "spatial_anchors": {},
            "used_screen": False,
            "capture_info": None,
            "llm_metrics": {"latency_ms": 0, "total_tokens": 0},
            "context_summary": {
                "zone_display_name": ctx_l1.get("zone_display_name"),
            },
        }

    def _emit_hotkey_action(self, action: str) -> None:
        self.hotkey_action_signal.emit(action)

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
        picker = WaypointPicker(snapshot, pack.pois, ext.get("waypoint_note", ""), self.hud._theme.accent.name())
        self._waypoint_picker = picker
        area = _resolve_game_logical_rect(frame.game_id, self.games_dir, None)
        picker.resize(min(450, area.width()), min(550, area.height() - 32))
        picker.move(area.center() - picker.rect().center())

        def finished(_result: int) -> None:
            print(f"[hud] {time.strftime('%H:%M:%S')} picker_closed selected={bool(picker.choice)} passive={picker.passive}", flush=True)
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
            if current:
                live = current.extensions or {}
                if live.get("waypoint_session") != session or point.poi_id in (live.get("collected_item_ids") or []):
                    self._waypoint_message("点位状态已变化，请重新选择。")
                    return
            try:
                token = request_waypoint(session, point)
            except (OSError, ValueError):
                self._waypoint_message("导航请求写入失败，请检查本机临时目录。")
                return
            self._pending_waypoint = (token, point)
            QTimer.singleShot(15500, lambda: self._waypoint_timeout(token))

        picker.finished.connect(finished)
        print(f"[hud] {time.strftime('%H:%M:%S')} picker_open", flush=True)
        picker.show()
        picker.raise_()
        picker.activateWindow()
        return True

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

    def _apply_objective_nav_with_gate(self, nav: dict[str, Any] | None, *, user_initiated: bool = False) -> None:
        self._latest_nav_payload = nav if isinstance(nav, dict) else None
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
                and (
                    self._guide_scope is None
                    or self._nav_unlocked_scope in (self._guide_scope, "__unlocked__")
                )
            )
            self.hud.set_objective_nav(nav if unlocked else None)
            return
        self.hud.set_objective_nav(nav if isinstance(nav, dict) else None)

    def _unlock_gated_nav(self) -> None:
        self._nav_unlocked_scope = self._guide_scope or "__unlocked__"
        self._apply_objective_nav_with_gate(self._latest_nav_payload)

    def _waypoint_message(self, body: str) -> None:
        if not self._hud_suppressed:
            self.hud.render_hint(HudHint(game_id=self._active_game_id, title="地图导航", body=body, ttl_sec=6))

    def _waypoint_timeout(self, token: str) -> None:
        if self._pending_waypoint and self._pending_waypoint[0] == token:
            self._pending_waypoint = None
            self._waypoint_message("游戏尚未确认。回到自由探索后请重新选择。")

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
            print(f"[hud] {time.strftime('%H:%M:%S')} tier_waypoint={receipt.split(':')[0]}", flush=True)
            return
        if not self._pending_waypoint:
            return
        token, point = self._pending_waypoint
        if receipt not in (f"sent:{token}", f"rejected:{token}"):
            return
        self._pending_waypoint = None
        print(f"[hud] {time.strftime('%H:%M:%S')} waypoint={receipt.split(':')[0]}", flush=True)
        if receipt.startswith("sent:"):
            self._waypoint_message(f"已向游戏发送「{point.name}」路点。{point.summary or '请沿地图路线前往附近。'}")
        else:
            self._waypoint_message("当前无法导航，请在自由探索、角色可操作时重试。")

    def _handle_hotkey_action(self, action: str) -> None:
        print(f"[hud] hotkey_triggered={action}", flush=True)
        if self._hud_suppressed:
            if action == "toggle_hud":
                self._resume_hud = not self._resume_hud
                self._auto_hidden = not self._resume_hud
            return
        if self._waypoint_picker is not None:
            if action == "toggle_collectibles":
                self._waypoint_picker.reject()
            return
        if action == "toggle_hud":
            self._auto_hidden = self.hud.isVisible()
            self.hud.toggle_visibility()
            return
        if action == "fade_hud":
            self.hud.fade_out_hint()
            return
        if action == "voice_ask":
            self._unlock_gated_nav()
            if self._voice_release is not None and not self._voice_release.is_set():
                self._stop_voice_capture()
                return
            if self._voice_active or self._voice_audio.is_playing:
                self._voice_audio.cancel()
                self._voice_active = False
                self._voice_clear_timer.stop()
                self.hud.set_voice_banner("语音已打断", recording=False)
                self._voice_clear_timer.start(1800)
                return
            if self.quick_ask.isVisible():
                self.quick_ask.close_and_return_focus()
            self._start_voice_capture()
            return
        if action == "toggle_collectibles":
            self._resume_collectibles = False
            options = self._hud_options(self._active_game_id)
            briefing_key = options.get("briefing_extension")
            in_mission_briefing = bool(
                briefing_key
                and self._latest_frame
                and (
                    self._latest_frame.objective
                    or (self._latest_frame.session and self._latest_frame.session.mode == "mission")
                )
            )
            cur_scope = self._guide_scope or "__active__"
            if self.collectibles_hud.isVisible():
                self.collectibles_hud.hide()
                self._briefing_was_auto_shown = False
                if in_mission_briefing:
                    self._briefing_dismissed_scope = cur_scope
                print("[hud] collectibles_nav=hidden", flush=True)
            elif self._open_waypoint_picker():
                return
            else:
                self._briefing_dismissed_scope = None
                self._briefing_was_auto_shown = False
                self._refresh_collectibles_hud()
                self.collectibles_hud.show_nav()
                print("[hud] collectibles_nav=shown", flush=True)
            if self.hud.isVisible() and self._latest_frame is not None:
                self.hud.refresh_dynamic_state(
                    self._latest_frame,
                    supplies_nav=self._compute_supplies_snapshot(),
                    collectibles_nav=self._compute_collectibles_snapshot(),
                    hide_collectible_missables=self.collectibles_hud.isVisible(),
                    zone_group_divisor=self._active_zone_divisor(),
                )
            elif self.hud.isVisible() and self.collectibles_hud.isVisible():
                self.hud.set_missables_suppressed(True)
            return
        if action == "quick_ask":
            if self.quick_ask.isVisible():
                self.quick_ask.close_and_return_focus()
            else:
                if self._voice_release is not None and not self._voice_release.is_set():
                    self._voice_release.set()
                self._voice_audio.cancel()
                self._voice_hold_timer.stop()
                self._voice_active = False
                self._voice_clear_timer.stop()
                self.hud.set_voice_banner(None)
                self._quick_ask_origin_scope = self._current_live_scope()
                self._quick_ask_origin_session = self._current_source_session()
                self.quick_ask.open_centered()
            return
        if action == "progressive_guide" and self._request_in_flight:
            self._unlock_gated_nav()
            if self._preview_bundle is not None and self.hud.isVisible():
                tiers_order: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
                self._desired_tier_idx = (self._desired_tier_idx + 1) % 3
                lvl = tiers_order[self._desired_tier_idx]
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
            self._unlock_gated_nav()
            tiers_order: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
            # A pinned HUD can outlive the goal visible in its last screenshot.
            ext = (self._latest_frame.extensions or {}) if self._latest_frame else {}
            stale = (ext.get("guide_objective_pending") is True
                     and time.monotonic() - self._bundle_received_at >= 15)
            if self.hud.isVisible() and self._cached_bundle is not None and not stale:
                next_idx = (self._cached_tier_idx + 1) % 3
                lvl = tiers_order[next_idx]
                self._render_bundle_tier(self._cached_bundle, lvl, next_idx, cached=True)
                return

            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0
            if ext.get("guide_tier_sticky") is True and self._active_tier_idx >= 0:
                preview = self._build_instant_local_bundle(gid)
                if preview is not None and preview.get("lock_local"):
                    next_idx = (self._active_tier_idx + 1) % 3
                    lvl = tiers_order[next_idx]
                    self._cached_bundle = preview
                    self._bundle_received_at = time.monotonic()
                    self._render_bundle_tier(preview, lvl, next_idx, cached=True)
                    return
            self._dispatch_progressive_bundle(game_id=gid)
            return

        if action == "screen_analyze":
            self._unlock_gated_nav()
            self._dispatch_ask(
                game_id=gid,
                question="请重点分析当前游戏画面中的门锁、机关、物品或敌人状况，并结合遥测给出指引。",
                hint_level="approach",
                screen_mode="always",
                player_correction=None,
                source="hud_screen",
            )

    def _active_process_names(self, game_id: str | None) -> list[str]:
        if not game_id:
            return []
        wc = (self._games_catalog.get(game_id) or {}).get("manifest", {}).get("window_capture") or {}
        return [str(p) for p in (wc.get("process_names") or []) if p]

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
        live_dict = live_frame.model_dump(mode="json")
        resp = self._auto.command(
            text,
            expected_session=eff_session,
            expected_scope=eff_scope,
            current_frame=live_dict,
            require_binding=True,
        )
        if resp is not None:
            hint_dict = resp.model_dump(mode="json")
            speak = f"{resp.title}。{resp.body}".replace("\n", " ")
            return {"hint": hint_dict, "speak": speak[:70]}
        return None

    def _start_voice_capture(self) -> None:
        gid = self._active_game_id
        if not gid:
            self.hud.set_voice_banner("语音：尚未检测到活跃游戏", error=True)
            self._voice_clear_timer.start(3000)
            return
        has_start_frame = self._latest_frame is not None
        bound_scope = self._current_live_scope()
        bound_session = self._current_source_session()
        has_valid_start_binding = bool(has_start_frame and bound_scope and bound_session)

        def _scope_matches() -> bool:
            if self._active_game_id != gid:
                return False
            cur_has_frame = self._latest_frame is not None
            cur_scope = self._current_live_scope()
            cur_session = self._current_source_session()
            if has_valid_start_binding:
                return cur_has_frame and cur_scope == bound_scope and cur_session == bound_session
            if cur_session != bound_session or cur_scope != bound_scope:
                return False
            return True

        self._voice_clear_timer.stop()
        self._voice_release = threading.Event()
        self._voice_saw_key_down = hotkey_held(self._bindings.voice_ask)
        self._voice_active = True
        self._voice_issue_shown = False
        self._voice_stream_buf = ""
        self._voice_question = ""
        self.hud.set_voice_banner(f"正在听…（松开 {self._bindings.voice_ask} 发送）", recording=True)
        self._voice_hold_timer.start()
        if self._loop is None or not self._loop.is_running():
            return
        coro = self._voice_audio.run_voice_turn(
            game_id=gid,
            release_event=self._voice_release,
            process_names=self._active_process_names(gid),
            duck_percent=self._voice_settings.duck_percent,
            voice_id=self._voice_settings.voice_id,
            auto_screen=self._voice_settings.auto_screen,
            recent_hud_hint=self._last_altg_hint,
            guide_scope_str=bound_scope if has_valid_start_binding else None,
            on_event=lambda ev: self.voice_event.emit(ev),
            command_handler=lambda txt: self._voice_command_hook(
                txt,
                expected_scope=bound_scope,
                expected_session=bound_session,
                start_binding_valid=has_valid_start_binding,
            ),
            scope_validator=_scope_matches,
        )
        asyncio.run_coroutine_threadsafe(coro, self._loop)

    def _poll_voice_release(self) -> None:
        if self._voice_release is None or self._voice_release.is_set():
            self._voice_hold_timer.stop()
            return
        if self._voice_saw_key_down and not hotkey_held(self._bindings.voice_ask):
            self._stop_voice_capture()

    def _stop_voice_capture(self) -> None:
        self._voice_hold_timer.stop()
        if self._voice_release is not None and not self._voice_release.is_set():
            self._voice_release.set()
            self.hud.set_voice_banner("语音：正在思考并合成播报…", recording=False)

    def _on_voice_event(self, ev: dict[str, Any]) -> None:
        kind = ev.get("kind")
        if kind == "asr_partial":
            txt = str(ev.get("text") or "").strip()
            if txt:
                self.hud.set_voice_banner(f"正在听：「{txt}」", recording=True)
        elif kind == "question_final":
            q = str(ev.get("text") or "").strip()
            self._voice_question = q
            self._voice_stream_buf = ""
            self._voice_issue_shown = False
            self.hud.set_voice_banner(f"语音提问：「{q}」", recording=False)
        elif kind == "command_handled":
            self._auto_hidden = False
            hint_raw = ev.get("hint", {}).get("hint") if isinstance(ev.get("hint"), dict) else None
            if isinstance(hint_raw, dict):
                self.hud.render_hint(HudHint.model_validate(hint_raw))
            self.hud.set_voice_banner(f"已执行语音指令：「{ev.get('text', '')}」", recording=False)
        elif kind == "text_delta":
            self._voice_stream_buf += str(ev.get("text") or "")
            title = f"语音 · {self._voice_question[:12]}" if self._voice_question else "语音参谋"
            self.hud.set_voice_stream_text(title, self._voice_stream_buf)
        elif kind == "answer":
            ans = ev.get("answer")
            if isinstance(ans, dict):
                self._on_ask_finished(ans)
        elif kind == "metrics":
            metrics = ev.get("metrics") if isinstance(ev.get("metrics"), dict) else {}
            if metrics.get("skipped") is True or str(metrics.get("tts_diagnosis") or "") == "skipped":
                return
            code = str(metrics.get("code") or "")
            diagnosis = str(metrics.get("tts_diagnosis") or "")
            first_pcm = metrics.get("first_pcm_ms")
            if code in ("tts_failed", "tts_no_audio", "playback_failed") or (
                first_pcm is None and diagnosis != "ok" and metrics.get("client_received_pcm") is not True
            ):
                is_known = diagnosis == "known" or code in ("tts_failed", "playback_failed")
                tag = "已查明原因" if is_known else "原因未知"
                detail = str(
                    metrics.get("error")
                    or ("语音合成失败，已保留文字提示" if is_known else "未收到首包语音音频，已保留文字提示")
                )
                self._voice_issue_shown = True
                self.hud.set_voice_banner(f"语音未出声（{tag}）：{detail}", error=True)
                safe_print(
                    f"[hud][voice_diag] source=metrics code={code or 'tts_no_audio'} "
                    f"diagnosis={'known' if is_known else 'unknown'} first_pcm_ms={first_pcm} detail={detail}",
                    flush=True,
                )
        elif kind == "tts_warning":
            code = str(ev.get("code") or "tts_no_audio")
            diagnosis = str(ev.get("diagnosis") or ("known" if code in ("tts_failed", "playback_failed") else "unknown"))
            is_known = diagnosis == "known"
            tag = "已查明原因" if is_known else "原因未知"
            detail = str(ev.get("error") or "未收到首包语音音频，已保留文字提示")
            if not self._voice_issue_shown or code == "playback_failed":
                self._voice_issue_shown = True
                self.hud.set_voice_banner(f"语音未出声（{tag}）：{detail}", error=True)
                safe_print(
                    f"[hud][voice_diag] source=tts_warning code={code} "
                    f"diagnosis={'known' if is_known else 'unknown'} detail={detail}",
                    flush=True,
                )
        elif kind == "action":
            act = ev.get("action")
            if isinstance(act, dict) and act.get("type"):
                self._handle_hotkey_action(str(act["type"]))
        elif kind == "error":
            err = str(ev.get("error") or "语音交互失败")
            self._voice_issue_shown = True
            self.hud.set_voice_banner(f"语音（已查明原因）：{err}", error=True)
            self._voice_clear_timer.start(6000)
        elif kind == "done":
            self._voice_active = False
            self._voice_hold_timer.stop()
            self._voice_clear_timer.start(6500 if self._voice_issue_shown else 3500)

    def _trigger_voice_reminder(
        self,
        key: str,
        *,
        reminder_type: str | None = None,
        reminder_text: str | None = None,
        cooldown_sec: float = 60.0,
    ) -> None:
        if not self._voice_settings.reminders or self._hud_suppressed or self._voice_active or self._voice_audio.is_playing:
            return
        gid = self._active_game_id
        if not gid or self._loop is None or not self._loop.is_running():
            return
        frame = self._latest_frame
        if frame and frame.session and (frame.session.in_cutscene or frame.session.in_menu or frame.session.paused):
            return
        now = time.monotonic()
        if now - self._voice_reminder_cooldowns.get(key, -math.inf) < cooldown_sec:
            return
        self._voice_reminder_cooldowns[key] = now
        coro = self._voice_audio.play_reminder(
            game_id=gid,
            voice_id=self._voice_settings.voice_id,
            process_names=self._active_process_names(gid),
            duck_percent=self._voice_settings.duck_percent,
            reminder_type=reminder_type,
            reminder_text=reminder_text,
            on_event=lambda ev: self.voice_event.emit(ev),
        )
        asyncio.run_coroutine_threadsafe(coro, self._loop)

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
        self._unlock_gated_nav()
        origin_scope = self._quick_ask_origin_scope
        origin_session = self._quick_ask_origin_session
        live_scope = self._current_live_scope()
        live_session = self._current_source_session()
        effective_scope = live_scope or origin_scope or self._guide_scope
        self._quick_ask_origin_scope = None
        self._quick_ask_origin_session = None
        if effective_scope:
            self._preserve_ask_scope = (effective_scope, time.monotonic() + 30.0)
        if self._auto and gid == self._initial_auto_game:
            live_dict = self._latest_frame.model_dump(mode="json") if self._latest_frame is not None else None
            exp_scope = origin_scope if origin_scope is not None else live_scope
            exp_session = origin_session if origin_session is not None else live_session
            response = self._auto.command(
                question,
                expected_session=exp_session,
                expected_scope=exp_scope,
                current_frame=live_dict,
                require_binding=True,
            )
            if response:
                self._auto_hidden = False
                self.hud.render_hint(response)
                return
        self._dispatch_ask(
            game_id=gid,
            question=question,
            hint_level=hint_level,  # type: ignore[arg-type]
            screen_mode="always" if include_screen else "never",
            player_correction=correction or None,
            source="hud_quick_ask",
            scope_override=effective_scope,
        )

    def _dispatch_progressive_bundle(self, *, game_id: str) -> None:
        self._request_in_flight = True
        self._request_scope = (self._last_context_key, self._suppression_generation)
        self._desired_tier_idx = 0
        ext = (self._latest_frame.extensions or {}) if self._latest_frame else {}
        objective_pending = ext.get("guide_objective_pending") is True
        preview = self._build_instant_local_bundle(game_id)
        if preview is not None and preview.get("lock_local") and not objective_pending:
            # Lock local L1->L2->L3 at 0ms when local evidence is present (no mid-read AI rewrite)
            self._request_in_flight = False
            self._preview_bundle = None
            self._cached_bundle = preview
            self._bundle_received_at = time.monotonic()
            self._render_bundle_tier(preview, "direction", 0, cached=True)
            return
        if preview is not None:
            self._preview_bundle = preview
            self._render_bundle_tier(preview, "direction", 0, cached=True, log_switch=False)
        else:
            self._preview_bundle = None
            self.hud.show_loading(
                "direction",
                "正在融合实时遥测与按需画面生成 L1/L2/L3 渐进指引...",
                used_screen=False,
            )
        if self._loop is None:
            self._request_in_flight = False
            if preview is None:
                self.hud.render_hint(
                    HudHint(game_id=game_id, hint_level="direction", title="未连接服务", body="后台网络线程尚未就绪。")
                )
            return
        payload = {
            "game_id": game_id,
            "question": "结合当前实时遥测与进度上下文，给出当前阶段由浅入深的 L1 方向、L2 思路与 L3 分步指引。",
            "screen_mode": self._guide_screen_mode,
            "source": "hud_hotkey",
        }
        self._send_guide("progressive", payload)

    def _dispatch_ask(
        self,
        *,
        game_id: str,
        question: str,
        hint_level: HintLevel,
        screen_mode: str,
        player_correction: str | None,
        source: str = "hud_hotkey",
        scope_override: str | None = None,
    ) -> None:
        self._request_in_flight = True
        self._request_scope = (self._last_context_key, self._suppression_generation)
        self.hud.show_loading(
            hint_level,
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
        self._send_guide("ask", payload, scope_override=scope_override)

    def _send_guide(self, operation: str, payload: dict[str, Any], *, scope_override: str | None = None) -> None:
        payload["guide_scope"] = scope_override or guide_scope(self._latest_frame)
        self._guide_generation += 1
        asyncio.run_coroutine_threadsafe(self._post_guide(self._guide_generation, operation, payload), self._loop)

    async def _post_guide(self, generation: int, operation: str, payload: dict[str, Any]) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=45.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(f"{self.server_url}/api/v1/guide/{operation}", json=payload) as resp:
                    data = await resp.json()
                    if resp.status >= 400:
                        data = {"error": str(data.get("error") or f"HTTP {resp.status}")}
                    self.guide_response.emit(generation, operation, data)
        except Exception as exc:
            self.guide_response.emit(generation, operation, {"error": str(exc)})

    def _deliver_guide(self, generation: int, operation: str, data: dict[str, Any]) -> None:
        if generation != self._guide_generation:
            return
        if "error" in data:
            self._on_ask_failed(data["error"])
        elif operation == "progressive":
            self._on_bundle_finished(data)
        else:
            self._on_ask_finished(data)

    async def _post_guide_log(self, payload: dict[str, Any]) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=5.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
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
        used_screen = bool(bundle_data.get("used_screen"))
        enemy_tactics = tier_raw.get("enemy_tactics") or []
        self._cached_tier_idx = idx
        self._active_tier_idx = idx
        self._apply_objective_nav_with_gate(self._latest_nav_payload, user_initiated=log_switch)
        self._last_altg_hint = f"[{hint.hint_level.upper()} · {hint.title}] {hint.body}"[:300]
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
            supplies_nav=self._compute_supplies_snapshot(),
            collectibles_nav=self._compute_collectibles_snapshot(),
            hide_collectible_missables=self.collectibles_hud.isVisible(),
            zone_group_divisor=self._active_zone_divisor(),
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
        was_previewing = self._preview_bundle is not None
        self._request_in_flight = False
        if not self._request_is_current():
            return
        self._preview_bundle = None
        self._cached_bundle = data
        self._bundle_received_at = time.monotonic()
        tiers_order: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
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
                supplies_nav=self._compute_supplies_snapshot(),
                collectibles_nav=self._compute_collectibles_snapshot(),
                hide_collectible_missables=self.collectibles_hud.isVisible(),
                zone_group_divisor=self._active_zone_divisor(),
            )
            safe_print(
                f"[hud] bundle_ready level=direction (cached silently; keeping visible L1 to prevent jump) "
                f"used_screen={bool(data.get('used_screen'))} latency={metrics.get('latency_ms')}ms "
                f"tokens={metrics.get('total_tokens')} capture={cap_path}",
                flush=True,
            )
            return
        self._render_bundle_tier(data, tiers_order[idx], idx, cached=False)

    def _on_ask_finished(self, data: dict[str, Any]) -> None:
        self._request_in_flight = False
        if not self._request_is_current():
            return
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        hint_raw = data.get("hud_hint")
        if not isinstance(hint_raw, dict):
            return
        hint = HudHint.model_validate(hint_raw)
        ctx_sum = data.get("context_summary") or {}
        zone_label = ctx_sum.get("zone_display_name") or self._last_zone_label
        metrics = data.get("llm_metrics") or {}
        safe_print(
            f"[hud] ask_finished level={hint.hint_level} used_screen={bool(data.get('used_screen'))} "
            f"latency={metrics.get('latency_ms')}ms tokens={metrics.get('total_tokens')} title={hint.title!r}",
            flush=True,
        )
        self._last_altg_hint = f"[{hint.hint_level.upper()} · {hint.title}] {hint.body}"[:300]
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
            supplies_nav=self._compute_supplies_snapshot(),
            collectibles_nav=self._compute_collectibles_snapshot(),
            hide_collectible_missables=self.collectibles_hud.isVisible(),
            zone_group_divisor=self._active_zone_divisor(),
        )

    def _on_ask_failed(self, err: str) -> None:
        self._request_in_flight = False
        if not self._request_is_current():
            return
        self._preview_bundle = None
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

    def _set_hud_suppressed(self, suppressed: bool) -> None:
        if suppressed != self._hud_suppressed:
            print(f"[hud] {time.strftime('%H:%M:%S')} suppressed={suppressed}", flush=True)
            self._hud_suppressed = suppressed
            self._suppression_generation += 1
            if suppressed:
                if self._voice_release is not None and not self._voice_release.is_set():
                    self._voice_release.set()
                self._voice_audio.cancel()
                self._voice_hold_timer.stop()
                self._voice_active = False
                self._voice_clear_timer.stop()
                self.hud.set_voice_banner(None)
                self._resume_hud = self.hud.isVisible()
                self._resume_collectibles |= self.collectibles_hud.isVisible()
                self.hud.hide()
                self.collectibles_hud.hide()
                if self._waypoint_picker:
                    self._waypoint_picker.reject()
                if self.quick_ask.isVisible():
                    self.quick_ask.close_and_return_focus()
            elif self._resume_hud:
                self._resume_hud = False
                if not self.hud.isVisible():
                    self.hud.toggle_visibility()

    def _expire_frame(self) -> None:
        print(f"[hud] {time.strftime('%H:%M:%S')} telemetry_timeout suppressed={self._hud_suppressed}", flush=True)
        self._latest_frame = None
        self._latest_nav_payload = None
        asking_active = (
            self.quick_ask.isVisible()
            or self.quick_ask.has_pending_submit
            or (self._preserve_ask_scope is not None and time.monotonic() <= self._preserve_ask_scope[1])
        )
        if self._guide_scope is not None and not asking_active:
            self._discard_guide()
        if self._auto:
            self._auto.cancel()
            clear_fn = getattr(self._auto, "clear_frame", None)
            if callable(clear_fn):
                clear_fn()
            else:
                self._auto._latest_frame = None
        # A stale cinematic flag must never lock out the player's shortcuts.
        if self._hud_suppressed:
            self._set_hud_suppressed(False)
        else:
            self._suppression_generation += 1
        self._resume_collectibles |= self.collectibles_hud.isVisible()
        self.collectibles_hud.hide()
        if self._pinned:
            options = self._hud_options(self._active_game_id)
            if options.get("status_line_extension"):
                self.hud.set_live_status(
                    "遥测暂停 · 返回游戏后自动恢复" if asking_active else "遥测已离线 · 等待重连",
                    accent_key=None,
                )
            self.hud.set_objective_nav(None)
            self.collectibles_hud.set_dynamic_accent(None)
            return
        self.hud.set_objective_nav(None)
        if asking_active:
            return
        was_visible = self.hud.isVisible()
        self.hud.hide()
        if not was_visible:
            self._on_hud_hidden()

    def _discard_guide(self) -> None:
        self._guide_generation += 1
        self._request_in_flight = False
        self._request_scope = None
        self._cached_bundle = self._preview_bundle = None
        self._cached_tier_idx = -1
        self._active_tier_idx = -1
        self._last_tier_wp = None
        self._tier_wp_session = None
        self._tier_wp_token = None
        self._tier_wp_status = "idle"
        self._tier_wp_tier_idx = None
        self._desired_tier_idx = 0
        self._progressive.reset()
        self.hud.render_hint(
            HudHint(game_id=self._active_game_id or "guide", title="引路人",
                    body=f"按 {self._bindings.progressive_guide} 获取当前指引，按 {self._bindings.quick_ask} 提问。"),
            show=self.hud.isVisible(),
        )

    def _on_telemetry(self, frame: dict[str, Any]) -> None:
        gid = frame.get("game_id")
        if not gid:
            return
        if gid != self._active_game_id:
            self._pending_waypoint = None
            self._resume_collectibles = False
            self._consumed_tier_receipts.clear()
            self._tier_wp_session = None
            self._tier_wp_token = None
            self._tier_wp_status = "idle"
            self._tier_wp_tier_idx = None
            self._active_game_id = gid
            if self._waypoint_picker:
                self._waypoint_picker.reject()
            self._load_game_hotkeys()
            self._apply_game_theme(gid)
            self._progressive.reset()

        options = self._hud_options(gid)
        timeout_ms = options.get("telemetry_timeout_ms")
        if timeout_ms:
            self._frame_timeout.start(timeout_ms)
        else:
            self._frame_timeout.stop()
        ext = frame.get("extensions") or {}
        status_key = options.get("status_line_extension")
        accent_key_ext = options.get("accent_extension")
        if status_key or accent_key_ext:
            status_val = ext.get(status_key) if status_key else None
            accent_val = ext.get(accent_key_ext) if accent_key_ext else None
            self.hud.set_live_status(
                str(status_val) if isinstance(status_val, str) else None,
                accent_key=str(accent_val) if isinstance(accent_val, str) else None,
            )
            self.collectibles_hud.set_dynamic_accent(str(accent_val) if isinstance(accent_val, str) else None)
        suppressed = ext.get(options.get("suppress_extension")) is True
        control_key = options.get("control_extension")
        self._set_hud_suppressed(suppressed and not (control_key and ext.get(control_key) is True))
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
        was_offline = self._latest_frame is None
        try:
            self._latest_frame = TelemetryFrame.model_validate(frame)
        except Exception:
            return
        scope = guide_scope(self._latest_frame)
        if scope != self._guide_scope:
            self._preserve_ask_scope = None
            self._quick_ask_origin_scope = None
            self._quick_ask_origin_session = None
            self._nav_unlocked_scope = None
            self._active_tier_idx = -1
            self._last_tier_wp = None
            self._tier_wp_session = None
            self._tier_wp_token = None
            self._tier_wp_status = "idle"
            self._tier_wp_tier_idx = None
            self._consumed_tier_receipts.clear()
            self._last_altg_hint = None
            self._briefing_auto_shown_scope = None
            self._briefing_dismissed_scope = None
            self.quick_ask.reset_context()
            if self._guide_scope is not None or self._guide_generation or self._cached_bundle:
                self._discard_guide()
            self._guide_scope = scope
        elif scope and was_offline:
            preserve_until = self._preserve_ask_scope[1] if self._preserve_ask_scope else 0.0
            if self._preserve_ask_scope and scope == self._preserve_ask_scope[0] and time.monotonic() <= preserve_until:
                self._preserve_ask_scope = None
            else:
                self._preserve_ask_scope = None
                # A question answered while disconnected belongs to the offline session.
                self._discard_guide()
        if self._nav_unlocked_scope == "__unlocked__" and scope:
            self._nav_unlocked_scope = scope
        nav_key = options.get("objective_nav_extension")
        if nav_key:
            nav_val = ext.get(nav_key)
            self._apply_objective_nav_with_gate(nav_val if isinstance(nav_val, dict) else None)
        if self._resume_collectibles and not suppressed and self._latest_frame is not None:
            self._resume_collectibles = False
            self.collectibles_hud.show_nav()
        briefing_key = options.get("briefing_extension")
        if options.get("auto_show_briefing_panel") and briefing_key and self._latest_frame is not None:
            in_mission_briefing = bool(
                (self._latest_frame.objective or (self._latest_frame.session and self._latest_frame.session.mode == "mission"))
                and ext.get(briefing_key)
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
        if (
            self._pinned
            and self.hud.isVisible()
            and self.hud._title_label.text() == "引路人已就绪"
            and options.get("auto_show_briefing_panel")
            and not self._hud_suppressed
        ):
            if ext.get("guide_tier_sticky") is True:
                tier_labels = options.get("tier_labels") or {}
                l1_lbl = str(tier_labels.get("direction") or "L1 方向")
                l2_lbl = str(tier_labels.get("approach") or "L2 思路")
                l3_lbl = str(tier_labels.get("walkthrough") or "L3 详步")
                self.hud.render_hint(
                    HudHint(
                        game_id=gid,
                        hint_level="direction",
                        title="任务已就绪 · 渐进引导待命",
                        body=(
                            f"按 {self._bindings.progressive_guide} 依次展开："
                            f"{l1_lbl} → {l2_lbl} → {l3_lbl}。"
                        ),
                    ),
                    zone_label=self._last_zone_label,
                    live_frame=self._latest_frame,
                )
            else:
                preview = self._build_instant_local_bundle(gid)
                if preview is not None and preview.get("lock_local"):
                    self._cached_bundle = preview
                    self._bundle_received_at = time.monotonic()
                    self._render_bundle_tier(preview, "walkthrough", 2, cached=True, log_switch=False)
        self._waypoint_reply(
            ext.get("waypoint_receipt"),
            session=ext.get("waypoint_session") or ext.get("source_session"),
        )
        if self._auto is not None:
            self._auto._latest_frame = frame
        if not self._hud_suppressed and self.collectibles_hud.isVisible():
            self._refresh_collectibles_hud()
        if not self._hud_suppressed and self.hud.isVisible() and self._latest_frame is not None:
            self.hud.refresh_dynamic_state(
                self._latest_frame,
                supplies_nav=self._compute_supplies_snapshot(),
                collectibles_nav=self._compute_collectibles_snapshot(),
                hide_collectible_missables=self.collectibles_hud.isVisible(),
                zone_group_divisor=self._active_zone_divisor(),
            )
            if self.hud._active_raw_body and self.hud._title_label.text():
                self._last_altg_hint = f"[{self.hud._title_label.text()}] {self.hud._active_raw_body}"[:300]

        voice_rem = ext.get("voice_reminder")
        if isinstance(voice_rem, dict) and voice_rem.get("key") and voice_rem.get("text"):
            self._trigger_voice_reminder(
                str(voice_rem["key"]),
                reminder_text=str(voice_rem["text"]),
                cooldown_sec=float(voice_rem.get("cooldown_sec") or 18.0),
            )

        ext = frame.get("extensions") or {}
        scope = tuple(ext.get(key) for key in options.get("context_extensions", ()))
        new_key = (gid, region.get("chapter"), region.get("zone_id"), obj.get("current_id"), *scope)
        if new_key != self._last_context_key:
            self._last_context_key = new_key
            self._last_altg_hint = None
            self._progressive.reset()
            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0
            reset_hint = ext.get("guide_context_reset_hint")
            if isinstance(reset_hint, dict) and reset_hint.get("title") and reset_hint.get("body"):
                self._active_tier_idx = -1
                self.hud.render_hint(
                    HudHint(game_id=gid, title=reset_hint["title"], body=reset_hint["body"]),
                    zone_label=self._last_zone_label,
                    live_frame=self._latest_frame,
                    show=self.hud.isVisible() and not self._hud_suppressed,
                )
            elif ext.get("guide_tier_sticky") is True and self._active_tier_idx >= 0:
                preview = self._build_instant_local_bundle(gid)
                if preview is not None and preview.get("lock_local"):
                    tiers_order: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
                    keep_idx = min(2, self._active_tier_idx)
                    self._cached_bundle = preview
                    self._bundle_received_at = time.monotonic()
                    if self.hud.isVisible() and not self._hud_suppressed:
                        self._render_bundle_tier(preview, tiers_order[keep_idx], keep_idx, cached=True, log_switch=False)
                    else:
                        self._cached_tier_idx = keep_idx

        if self._auto and self._loop:
            busy = (self._hud_suppressed or self._auto_hidden or self._request_in_flight
                    or self._voice_active or self._voice_audio.is_playing
                    or self.quick_ask.isVisible() or self._waypoint_picker is not None)
            try:
                hint = self._auto.tick(frame, self._loop, busy=busy,
                                       reading=self.hud.isVisible() and time.monotonic() < self.hud._ttl_end_mono)
                if hint:
                    self._on_ws_hud_hint(hint.model_dump(), used_screen=True)
            except Exception as exc:
                self._auto.set_enabled(False)
                if hasattr(self, "_auto_action"):
                    self._auto_action.setChecked(False)
                print(f"[auto] paused after {type(exc).__name__}", flush=True)

    def _on_event(self, event: dict[str, Any]) -> None:
        ev_type = event.get("type")
        if ev_type in ("REGION_CHANGED", "OBJECTIVE_CHANGED", "GAME_CONNECTED"):
            self._last_altg_hint = None
            self._progressive.reset()
            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0
        elif ev_type == "LOW_HEALTH":
            self._trigger_voice_reminder("low_health", reminder_type="low_health", cooldown_sec=60.0)

    def _on_ws_hud_hint(self, payload: dict[str, Any], *, used_screen: bool = False) -> None:
        if self._hud_suppressed:
            return
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        hint = HudHint.model_validate(payload)
        if hint.game_id != self._active_game_id:
            self._active_game_id = hint.game_id
            self._load_game_hotkeys()
            self._apply_game_theme(hint.game_id)
        options = self._hud_options(hint.game_id)
        if options.get("auto_show_briefing_panel") and hint.kind == "briefing":
            cur_scope = self._guide_scope or "__active__"
            briefing_key = options.get("briefing_extension")
            frame = self._latest_frame
            has_frame_briefing = bool(
                briefing_key and frame and (frame.extensions or {}).get(briefing_key)
            )
            if has_frame_briefing:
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
                            body=(
                                f"左侧已展示任务简报。按 {self._bindings.progressive_guide} 开启 {l1_lbl}，"
                                f"再按依次切换 {l2_lbl} 与 {l3_lbl}。"
                            ),
                        ),
                        zone_label=self._last_zone_label,
                        live_frame=self._latest_frame,
                    )
                return
            preview = self._build_instant_local_bundle(hint.game_id)
            if preview is not None and preview.get("lock_local"):
                self._cached_bundle = preview
                self._bundle_received_at = time.monotonic()
                self._render_bundle_tier(preview, "walkthrough", 2, cached=True, log_switch=False)
                return
        self._last_altg_hint = f"[{hint.hint_level.upper()} · {hint.title}] {hint.body}"[:300]
        self.hud.render_hint(
            hint,
            used_screen=used_screen,
            zone_label=self._last_zone_label,
            live_frame=self._latest_frame,
            supplies_nav=self._compute_supplies_snapshot(),
            collectibles_nav=self._compute_collectibles_snapshot(),
            hide_collectible_missables=self.collectibles_hud.isVisible(),
            zone_group_divisor=self._active_zone_divisor(),
        )

    def start_background_ws(self) -> None:
        if self._ws_thread is not None:
            return
        self._voice_audio.prewarm_async()
        self._ws_thread = threading.Thread(target=self._run_ws_loop, daemon=True)
        self._ws_thread.start()

    def _run_ws_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        self._ws_task = loop.create_task(self._ws_worker())
        try:
            loop.run_until_complete(self._ws_task)
        except asyncio.CancelledError:
            pass
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            self._ws_task = None
            self._loop = None
            loop.close()

    async def _ws_worker(self) -> None:
        ws_url = self.server_url.replace("http://", "ws://").replace("https://", "wss://") + "/ws/stream"
        while not self._stop_event.is_set():
            try:
                async with aiohttp.ClientSession() as session:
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
                                    self.telemetry_received.emit(payload)
                                elif mtype == "event":
                                    self.event_received.emit(payload)
                                elif mtype == "hud_hint":
                                    self.hud_hint_received.emit(payload)
                            elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                break
            except Exception:
                pass
            await asyncio.sleep(1.5)

    def shutdown(self) -> None:
        if self._stop_event.is_set():
            return
        self._stop_event.set()
        if self._waypoint_picker:
            self._waypoint_picker.reject()
        if self._voice_release is not None and not self._voice_release.is_set():
            self._voice_release.set()
        self._voice_audio.shutdown()
        self._voice_hold_timer.stop()
        self._voice_active = False
        self._voice_clear_timer.stop()
        self.hud.set_voice_banner(None)
        self._fallback_timer.stop()
        self._frame_timeout.stop()
        if self._native_windows:
            self.app.removeNativeEventFilter(self.hotkey_mgr)
        self.hotkey_mgr.unregister_all()
        self.quick_ask.hide()
        self.collectibles_hud.hide()
        self.hud.hide()
        loop, task = self._loop, self._ws_task
        if loop and task and loop.is_running():
            loop.call_soon_threadsafe(task.cancel)
        if self._ws_thread is not None:
            self._ws_thread.join(timeout=2.0)
        if self._tray is not None:
            self._tray.hide()
        self.app.quit()


def _run_self_test() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication([])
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
    hud.hide()
    col_hud.hide()
    print(f"HUD self-test passed across {len(catalog)} game themes.")
    return 0


def main() -> int:
    global _INCLUDE_HUD_IN_CAPTURE
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Theme-adaptive transparent click-through HUD overlay")
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="Unified server base URL")
    parser.add_argument("--game", default=None, help="Optional initial game_id")
    parser.add_argument("--self-test", action="store_true", help="Run headless HUD theme/layout self-test")
    parser.add_argument("--auto-analysis", action="store_true", help="Enable game-specific foreground analysis")
    parser.add_argument("--guide-screen-mode", choices=("auto", "always", "never"), default="auto",
                        help="Screen capture policy for progressive guide requests")
    parser.add_argument("--include-in-capture", action="store_true", help="Include the HUD in OBS/screen capture (disabled by default to avoid VLM self-capture)")
    parser.add_argument("--exclude-from-capture", action="store_true", help="Hide the HUD from system screenshots and recordings (default)")
    parser.add_argument("--pinned", action="store_true", help="Keep HUD visible without auto-fading after TTL")
    args = parser.parse_args()
    _INCLUDE_HUD_IN_CAPTURE = bool(args.include_in_capture) and not bool(args.exclude_from_capture)

    if args.self_test:
        return _run_self_test()

    lock_dir = Path(__file__).resolve().parent.parent / "data" / "runtime"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = QLockFile(str(lock_dir / "hud_overlay.lock"))
    lock_file.setStaleLockTime(0)
    if not lock_file.tryLock(100):
        print("[hud] duplicate instance detected (hud_overlay.lock held); exiting.", flush=True)
        return 0

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    controller = HudAppController(app=app, server_url=args.server, initial_game_id=args.game, pinned=args.pinned,
                                  auto_analysis=args.auto_analysis, guide_screen_mode=args.guide_screen_mode)
    controller.start_background_ws()

    def _sigint(_signum: int, _frame: Any) -> None:
        controller.shutdown()

    signal.signal(signal.SIGINT, _sigint)
    signal.signal(signal.SIGTERM, _sigint)
    # Periodic no-op timer lets Python process SIGINT inside Qt event loop
    sig_pump = QTimer()
    sig_pump.start(250)
    sig_pump.timeout.connect(lambda: None)

    try:
        result = app.exec()
        print(f"[hud] {time.strftime('%H:%M:%S')} event_loop_exit pid={os.getpid()} code={result}", flush=True)
        return result
    finally:
        lock_file.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
