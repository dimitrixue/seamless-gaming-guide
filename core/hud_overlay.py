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
    QLockFile, QEasingCurve, QSize, QPointF, QRectF, QEvent,
    QObject,
    QPoint,
    QRect,
    Qt,
    QTimer,
    QPropertyAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import QBrush, QFontDatabase, QFontMetrics, QLinearGradient, QPainterPath, QRadialGradient
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QKeySequence, QPainter, QPen, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLayout,
    QLineEdit,
    QPlainTextEdit,
    QToolButton,
    QMenu,
    QPushButton,
    QRadioButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from core.adapter_base import discover_manifests
from core.advisory import build_local_advisory
from core.freshness import frame_age_sec, telemetry_timeout
from core.hotkeys import (
    HotkeyBindings,
    ProgressiveTriggerState,
    Win32HotkeyManager,
    hotkey_held,
    load_hotkey_bindings,
    parse_hotkey,
    save_hotkey_bindings,
)
from core.interfaces import HintLevel
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint, TelemetryFrame, validate_telemetry_dict
from core.poi_matcher import (
    CollectibleNavSnapshot,
    SpatialAnchor,
    bearing_to_direction_label,
    build_collectible_navigation,
    build_supply_navigation,
    format_compact_nav_tag,
    render_inline_spatial_text,
    resolve_anchor_state,
    resolve_zone_display_name,
)
from core.screen_capture import find_game_window_rect
from core.window_focus import activate_window, foreground_window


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

        self.background_bottom = self.background.darker(115)
        self.background_bottom.setAlpha(min(255, self.background.alpha() + 18))
        if pal.get("background_bottom"):
            self.background_bottom = parse_css_color(pal["background_bottom"])
        stops = pal.get("border_gradient")
        if isinstance(stops, list) and len(stops) >= 2 and all(isinstance(s, str) for s in stops):
            self.light_gradient = [parse_css_color(s, self.border.name()) for s in stops]
            self.border_gradient = [_alpha(c, round(c.alpha() * .66)) for c in self.light_gradient]
        else:
            self.border_gradient = [self.border, self.border]
            self.light_gradient = [self.accent, self.safe]

        self.font_family = _pick_primary_font(typo.get("font_family"), "Microsoft YaHei UI")
        self.mono_font = _pick_primary_font(typo.get("mono_font"), "Cascadia Mono")
        self.corner_radius_px = max(0, int(ov.get("corner_radius_px") or 0))
        self.border_width_px = max(1, int(ov.get("border_width_px") or 1))
        self.scanline_opacity = max(0.0, min(0.35, float(ov.get("scanline_opacity") or 0.0)))
        anchor = str(ov.get("preferred_anchor") or "top_right")
        self.preferred_anchor = anchor if anchor in ("top_left", "top_right", "bottom_left", "bottom_right") else "top_right"


def _set_win32_clickthrough(hwnd: int) -> None:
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
            if not QApplication.instance().property("includeInCapture"):
                WDA_EXCLUDEFROMCAPTURE = 0x00000011
                user32.SetWindowDisplayAffinity(ctypes.c_void_p(hwnd), ctypes.c_uint(WDA_EXCLUDEFROMCAPTURE))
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
            activate_window(win.hwnd)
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


def _alpha(color, alpha):
    result = QColor(color)
    result.setAlpha(alpha)
    return result


def _gradient(width, colors):
    brush = QLinearGradient(0, 0, width, 0)
    for i, color in enumerate(colors):
        brush.setColorAt(i / (len(colors) - 1), color)
    return brush


class _OverlayWindow(QWidget):
    """Shared glass, clipping and entrance animation for both click-through panels."""

    def __init__(self, parent=None):
        super().__init__(parent)
        # On Windows the offscreen backend can start with an empty font database.
        if sys.platform == "win32" and QApplication.platformName() == "offscreen" and not QFontDatabase.families():
            fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
            for file in ("msyh.ttc", "msyhbd.ttc", "consola.ttf", "consolab.ttf", "seguisym.ttf"):
                QFontDatabase.addApplicationFont(str(fonts / file))
        self._entrance = QPropertyAnimation(self, b"windowOpacity", self)
        self._entrance.setDuration(180)
        self._entrance.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._entrance.setStartValue(0.0)
        self._entrance.setEndValue(.98)
        self._divider = QWidget(self)
        self._divider.setFixedHeight(1)

    def showEvent(self, event):
        super().showEvent(event)
        _set_win32_clickthrough(int(self.winId()))
        self._track_timer.start()
        self._entrance.start()

    def hideEvent(self, event):
        self._entrance.stop()
        self._track_timer.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        t = self._theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        bw = t.border_width_px
        r = QRectF(self.rect()).adjusted(bw / 2, bw / 2, -bw / 2, -bw / 2)
        path = QPainterPath()
        path.addRoundedRect(r, t.corner_radius_px, t.corner_radius_px)
        p.save()
        p.setClipPath(path)
        fill = QLinearGradient(0, 0, 0, r.height())
        fill.setColorAt(0, t.background)
        fill.setColorAt(1, t.background_bottom)
        p.fillRect(r, fill)
        if t.scanline_opacity:
            p.setPen(QColor(255, 255, 255, round(t.scanline_opacity * 120)))
            for y in range(4, self.height() - 8, 4):
                p.drawLine(0, y, self.width(), y)
        p.fillRect(0, bw, self.width(), 1, QColor(255, 255, 255, 28))
        line = self._divider.geometry()
        clear = QColor(255, 255, 255, 0)
        p.fillRect(line, _gradient(self.width(), [clear, QColor(255, 255, 255, 64), clear]))
        if getattr(self, "_show_ttl_bar", False):
            inset = max(18, t.corner_radius_px)
            track = QRectF(inset, self.height() - 8, self.width() - inset * 2, 2.5)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 28))
            p.drawRoundedRect(track, 1.25, 1.25)
            track.setWidth(track.width() * min(1, max(0, self._ttl_ratio)))
            if track.width() > 0:
                colors = ([t.warning, t.accent] if self._ttl_ratio * self._ttl_total_ms <= self._fade_window_ms
                          else t.light_gradient)
                p.setBrush(_gradient(track.right(), colors))
                p.drawRoundedRect(track, 1.25, 1.25)
        p.restore()
        p.setPen(QPen(QBrush(_gradient(self.width(), t.border_gradient)), bw))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


def _badge(label, theme, color, solid=False):
    label.setFont(QFont(theme.font_family, 9, QFont.Weight.DemiBold))
    label.setFixedHeight(max(22, label.fontMetrics().height() + 4))
    fg = "#11162B" if solid else color.name()
    bg = color.name() if solid else "rgba(255,255,255,20)"
    label.setStyleSheet(f"color:{fg};background:{bg};padding:2px 9px;border-radius:9px;")


class _DetailCard(QLabel):
    def style_card(self, theme, accent):
        self._stripe = accent
        self.setFont(QFont(theme.font_family, 9))
        self.setStyleSheet(f"color:{theme.text_primary.name()};background:rgba{theme.surface.getRgb()};"
                           "border-radius:8px;padding:8px 10px;")

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._stripe)
        p.drawRoundedRect(QRectF(0, 6, 3, self.height() - 12), 1.5, 1.5)
        p.end()


class _KeyBar(QWidget):
    """Wrap whole shortcut/action pairs when a narrow window or long binding needs it."""

    def set_keys(self, theme, pairs):
        self.theme = theme
        self.key_font = QFont(theme.mono_font, 9, QFont.Weight.DemiBold)
        self.setFont(QFont(theme.font_family, 9))
        fm = QFontMetrics(self.key_font)
        self.row_height = max(fm.height(), self.fontMetrics().height()) + 8
        self.keys = [(key, text, fm.horizontalAdvance(key) + 12, self.fontMetrics().horizontalAdvance(text))
                     for key, text in pairs]
        policy = self.sizePolicy()
        policy.setHeightForWidth(True)
        policy.setVerticalPolicy(policy.Policy.Preferred)
        self.setSizePolicy(policy)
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
                p.setBrush(QColor(255, 255, 255, 22))
                p.setPen(QPen(QColor(255, 255, 255, 52), 1))
                p.drawRoundedRect(rect, 5, 5)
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


class CompassArrowWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(58, 58)
        self._bearing_deg = None
        self._angle = 0.
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._step)
        self.set_theme(ThemeSpec())

    def set_theme(self, theme):
        self._theme = theme
        self.update()

    def set_bearing(self, bearing_deg):
        previous = self._bearing_deg
        self._bearing_deg = bearing_deg
        self.setVisible(bearing_deg is not None)
        if bearing_deg is None:
            self._timer.stop()
        elif previous is None or not self.isVisible():
            self._angle = bearing_deg
        else:
            self._timer.start()
        self.update()

    def _step(self):
        # Wrap the delta to take the short way across north.
        delta = (self._bearing_deg - self._angle + 180) % 360 - 180
        if abs(delta) < .25 or not self.isVisible():
            self._angle = self._bearing_deg
            self._timer.stop()
        else:
            self._angle += delta * .25
        self.update()

    def paintEvent(self, event):
        if self._bearing_deg is None:
            return
        t = self._theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.translate(29, 29)
        glow = QRadialGradient(0, 0, 27)
        glow.setColorAt(0, _alpha(t.accent, 85))
        glow.setColorAt(1, _alpha(t.accent, 0))
        p.setBrush(glow)
        p.setPen(QPen(_alpha(t.border, 126), 1))
        p.drawEllipse(QPointF(), 24, 24)
        for i in range(4):
            p.setPen(QPen(_alpha(t.text_primary, 210 if i == 0 else 110), 1.5))
            p.drawLine(0, -26, 0, -21)
            p.rotate(90)
        p.rotate(self._angle)
        arrow = QPainterPath(QPointF(0, -17))
        arrow.quadTo(6, -5, 10, 13)
        arrow.lineTo(0, 7)
        arrow.lineTo(-10, 13)
        arrow.quadTo(-6, -5, 0, -17)
        fill = QLinearGradient(0, -17, 0, 13)
        fill.setColorAt(0, t.text_primary)
        fill.setColorAt(.6, t.accent)
        fill.setColorAt(1, t.light_gradient[1])
        p.fillPath(arrow, fill)
        p.end()


class _VoiceWave(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(44, 24)
        self.phase = None
        self.peak = 0.
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._tick)
        self.hide()

    def set_phase(self, phase):
        if phase != self.phase:
            self.phase = phase
            self.peak = 0.
            self.setVisible(bool(phase))
            self.update()

    def showEvent(self, event):
        self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()

    def _tick(self):
        self.peak *= .86
        self.update()

    def paintEvent(self, event):
        t = self.parentWidget()._theme
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_gradient(self.width(), t.light_gradient))
        now = time.monotonic()
        for i in range(5):
            if self.phase == "listening":
                level = min(1., math.sqrt(self.peak) * 1.65) * (.78 + .22 * math.sin(now * 12 + i * 2))
            elif self.phase == "thinking":
                level = .34 + .24 * math.sin(now * 3)
            else:
                level = .55 + .43 * math.sin(now * 8 - i * 1.1)
            height = 4 + 18 * level * (1 - abs(i - 2) * .16)
            p.drawRoundedRect(QRectF(4 + 8 * i, 12 - height / 2, 4, height), 2, 2)
        p.end()


class HudOverlayWindow(_OverlayWindow):
    """Game-theme-adaptive, transparent, click-through overlay window."""

    became_hidden = pyqtSignal()

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(None)
        self.games_dir = games_dir
        self._theme = ThemeSpec()
        self._current_game_id: str | None = None
        self._current_display_name: str = ""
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
        self._active_story_missables: list[str] = []
        self._active_has_enemies: bool = False
        self._valuable_kinds: set[str] = {"valuable"}
        self._priority_supply_kinds: set[str] = {"weapon"}
        self._last_body_html: str = ""
        self._last_missables_html: str = ""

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
        root.setContentsMargins(18, 16, 18, 18)
        root.setSpacing(10)

        # Header badges
        header = QHBoxLayout()
        header.setSpacing(6)
        self._game_badge = QLabel("引路人")
        self._zone_badge = QLabel("")
        self._zone_badge.setVisible(False)
        self._tier_badge = QLabel("L1")
        self._vlm_badge = QLabel("VLM")
        self._vlm_badge.setVisible(False)
        header.addWidget(self._game_badge)
        header.addWidget(self._zone_badge)
        header.addStretch(1)
        self._wave = _VoiceWave(self)
        header.addWidget(self._wave)
        header.addWidget(self._vlm_badge)
        header.addWidget(self._tier_badge)
        root.addLayout(header)
        root.addWidget(self._divider)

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
        self._title_label.setTextFormat(Qt.TextFormat.PlainText)
        self._body_label = QLabel("")
        self._body_label.setWordWrap(True)
        self._body_label.setTextFormat(Qt.TextFormat.RichText)
        text_col.addWidget(self._title_label)
        text_col.addWidget(self._body_label)
        body_row.addLayout(text_col, 1)
        root.addLayout(body_row)

        # Dedicated Elite / Boss tactics block (hidden when no high-threat match)
        self._enemy_label = _DetailCard()
        self._enemy_label.setWordWrap(True)
        self._enemy_label.setTextFormat(Qt.TextFormat.RichText)
        self._enemy_label.setVisible(False)
        root.addWidget(self._enemy_label)

        # Missables strip
        self._missables_label = _DetailCard()
        self._missables_label.setWordWrap(True)
        self._missables_label.setTextFormat(Qt.TextFormat.RichText)
        self._missables_label.setVisible(False)
        root.addWidget(self._missables_label)

        self._source_label = _DetailCard()
        self._source_label.setTextFormat(Qt.TextFormat.PlainText)
        self._source_label.setWordWrap(True)
        self._source_label.hide()
        root.addWidget(self._source_label)

        # Footer hotkey bar
        self._footer_label = _KeyBar()
        root.addWidget(self._footer_label)

        self._refresh_footer_text()

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        self._bindings = bindings
        self._refresh_footer_text()

    def _refresh_footer_text(self) -> None:
        b = self._bindings
        self._footer_label.set_keys(self._theme, [
            (b.progressive_guide, "指路"), (b.voice_assistant, "按住说话"),
            (b.fade_hint, "收起"), (b.toggle_collectibles, "收集"), (b.quick_ask, "搜索"),
        ])

    def apply_theme(
        self,
        game_id: str,
        ui_theme: dict[str, Any] | None,
        display_name: str | None = None,
    ) -> None:
        self._current_game_id = game_id
        self._current_display_name = display_name or game_id
        self._theme = ThemeSpec(ui_theme)
        self._game_badge.setText(self._current_display_name.split("(")[0].strip() or game_id)
        self._apply_theme_styles()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        self._compass.set_theme(t)

        _badge(self._game_badge, t, t.text_primary)
        _badge(self._zone_badge, t, t.safe)
        _badge(self._tier_badge, t, t.accent, solid=True)
        _badge(self._vlm_badge, t, t.safe, solid=True)
        self._title_label.setFont(QFont(t.font_family, 13, QFont.Weight.Bold))
        self._body_label.setFont(QFont(t.font_family, 10))
        for label in (self._title_label, self._body_label):
            label.setStyleSheet(f"color:{t.text_primary.name()};background:transparent;")
        self._enemy_label.style_card(t, t.danger)
        self._missables_label.style_card(t, t.warning)
        self._source_label.style_card(t, t.safe)
        self._refresh_footer_text()

    def set_voice_phase(self, phase):
        self._wave.set_phase(phase)
        if phase and not self._show_ttl_bar:
            self._title_label.setText({"listening": "正在听", "thinking": "正在思考", "speaking": "正在播报"}[phase])
        if self.isVisible():
            self.reposition_to_target()

    def show_status(self, message: str) -> None:
        """Display an empty state without assigning an artificial game identity."""
        self.show_loading("direction", message)
        self._title_label.setText("引路人")
        self._zone_badge.hide()
        self._tier_badge.hide()
        self.reposition_to_target()

    def show_loading(self, level: HintLevel, message: str, *, used_screen: bool = False) -> None:
        tier_labels = {"direction": "L1 · 方向", "approach": "L2 · 思路", "walkthrough": "L3 · 步骤"}
        self._tier_badge.show()
        self._tier_badge.setText(tier_labels.get(level, level.upper()))
        self._vlm_badge.setVisible(used_screen)
        self._compass.set_bearing(None)
        self._source_label.hide()
        self._zone_badge.hide()
        self._title_label.setText("正在分析当前局势…")
        body = html.escape(message).replace("\n", "<br/>")
        self._body_label.setText(f'<div style="line-height:150%">{body}</div>')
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
            body_html = html.escape(self._active_raw_body).replace("\n", "<br/>")
        if self._active_follow_up and self._active_hint_level != "walkthrough":
            body_html = f"{body_html}<br/><span style='color:{t.text_muted.name()};'>[提示] {html.escape(self._active_follow_up)}</span>"
        return f'<div style="line-height:150%">{body_html}</div>'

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
    ) -> None:
        tier_labels = {"direction": "L1 · 方向", "approach": "L2 · 思路", "walkthrough": "L3 · 步骤"}
        self._tier_badge.show()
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
        self._active_story_missables = [m.strip() for m in (missables or []) if m and m.strip()]

        live_bearing = hint.direction_deg
        if target_poi_id and target_poi_id in parsed_anchors and live_frame is not None:
            st = resolve_anchor_state(
                parsed_anchors[target_poi_id],
                live_frame,
                zone_group_divisor=zone_group_divisor,
            )
            if st["status"] in {"collected", "unknown"}:
                live_bearing = None
            elif st["bearing_deg"] is not None:
                live_bearing = st["bearing_deg"]
        self._compass.set_bearing(live_bearing)
        self._title_label.setText(hint.title)
        source = (hint.source_ref or "").strip()
        if source.startswith(("http://", "https://")):
            from urllib.parse import urlsplit
            try:
                source = urlsplit(source).hostname or ""
            except ValueError:
                source = ""
        self._source_label.setText("来源  ·  " + source[:90])
        self._source_label.setVisible(bool(source))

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
        self._show_ttl_bar = True
        if not self._pinned:
            self._ttl_timer.start()
        self._show_animated()
        self.update()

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
        if not self.isVisible() or not self._show_ttl_bar:
            return
        changed = False
        if self._active_target_poi_id and self._active_target_poi_id in self._active_anchors:
            st = resolve_anchor_state(
                self._active_anchors[self._active_target_poi_id],
                frame,
                zone_group_divisor=zone_group_divisor,
            )
            new_bearing = None if st["status"] in {"collected", "unknown"} else st["bearing_deg"]
            if new_bearing != self._compass._bearing_deg:
                self._compass.set_bearing(new_bearing)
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
        if self.isVisible() and self._entrance.state() != QPropertyAnimation.State.Running:
            self.setWindowOpacity(.98)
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
        elif (now_mono is not None or self._entrance.state() != QPropertyAnimation.State.Running) and abs(self.windowOpacity() - 0.98) > 0.01:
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
    elif game_id:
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
    if QApplication.instance().property("includeInCapture"):
        # Keep overlay content in the 16:9 recording area on taller monitors.
        excess = max(0, target_logical.height() - round(target_logical.width() * 9 / 16))
        target_logical.adjust(0, round(excess * .8), 0, -round(excess * .2))
    return target_logical


def _fit_overlay_to_target(
    widget: QWidget,
    target_logical: QRect,
    *,
    width_ratio: float,
    min_w: int,
    max_w: int,
    anchor: str,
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
        footer = getattr(widget, "_footer_label", None)
        if isinstance(footer, _KeyBar):
            margins = layout.contentsMargins()
            footer.setFixedHeight(footer.heightForWidth(hud_w - margins.left() - margins.right()))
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

    margin = 16
    if "left" in anchor:
        x = target_logical.left() + margin
    else:
        x = target_logical.right() - hud_w - margin + 1

    if "bottom" in anchor:
        y = target_logical.bottom() - hud_h - margin + 1
    else:
        y = target_logical.top() + margin

    x = max(target_logical.left() + 6, min(x, target_logical.right() - hud_w - 6))
    y = max(target_logical.top() + 6, min(y, target_logical.bottom() - hud_h - 6))
    target_rect = QRect(x, y, hud_w, hud_h)
    if widget.geometry() != target_rect:
        widget.setGeometry(target_rect)
    return target_rect


class CollectiblesOverlayWindow(_OverlayWindow):
    """Always-on, left-anchored live dynamic collectible navigator toggled by Alt+H."""

    def __init__(self, games_dir: Path | None = None) -> None:
        super().__init__(None)
        self.games_dir = games_dir
        self._theme = ThemeSpec()
        self._current_game_id: str | None = None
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

        self._build_ui()
        self._apply_theme_styles()

        self._track_timer = QTimer(self)
        self._track_timer.setInterval(250)
        self._track_timer.timeout.connect(self._track_game_window)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(6)
        self._title_badge = QLabel("全收集导航")
        self._zone_badge = QLabel("")
        self._zone_badge.setVisible(False)
        self._count_badge = QLabel("0 项")
        header.addWidget(self._title_badge)
        header.addWidget(self._zone_badge)
        header.addStretch(1)
        header.addWidget(self._count_badge)
        root.addLayout(header)
        root.addWidget(self._divider)

        self._list_label = _DetailCard()
        self._list_label.setWordWrap(True)
        self._list_label.setTextFormat(Qt.TextFormat.RichText)
        root.addWidget(self._list_label)

        self._footer_label = _KeyBar()
        root.addWidget(self._footer_label)
        self._refresh_footer_text()

    def set_bindings(self, bindings: HotkeyBindings) -> None:
        self._bindings = bindings
        self._refresh_footer_text()

    def _refresh_footer_text(self) -> None:
        self._footer_label.set_keys(self._theme, [(self._bindings.toggle_collectibles, "收起导航")])

    def apply_theme(self, game_id: str, ui_theme: dict[str, Any] | None) -> None:
        self._current_game_id = game_id
        self._theme = ThemeSpec(ui_theme)
        self._apply_theme_styles()
        self.update()
        if self.isVisible():
            self.reposition_to_target()

    def _apply_theme_styles(self) -> None:
        t = self._theme
        _badge(self._title_badge, t, t.text_primary)
        _badge(self._zone_badge, t, t.safe)
        _badge(self._count_badge, t, t.accent, solid=True)
        self._list_label.style_card(t, t.safe)
        self._refresh_footer_text()

    def _track_game_window(self) -> None:
        if self.isVisible():
            self.reposition_to_target()

    def render_snapshot(self, snapshot: CollectibleNavSnapshot | None) -> None:
        t = self._theme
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
                self._count_badge.setText("暂无目标")
                self._list_label.setText("当前未检测到可导航的收集点")
            self.reposition_to_target()
            return

        rows: list[str] = []
        max_rows = 8 if QApplication.instance().property("includeInCapture") else 14
        for item in snapshot.items[:max_rows]:
            kind_txt = html.escape(item.kind_label)
            name_txt = html.escape(item.name)
            kind_prefix = ("" if kind_txt in name_txt else
                           f"<span style='color:{t.text_muted.name()};'>[{kind_txt}]</span> ")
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
                f"{kind_prefix}<b style='color:{t.text_primary.name()};'>{name_txt}</b> · {nav_html}"
            )
            if len(rows) == 1 and item.horizontal_m is not None and item.height_delta_m is not None:
                rows.append(f"<b style='color:{t.safe.name()};'>水平 {item.horizontal_m:.1f} m　高差 {item.height_delta_m:+.1f} m</b>")
        overflow = len(snapshot.items) - max_rows
        if overflow > 0:
            rows.append(f"<span style='color:{t.text_muted.name()};'>… 另有 {overflow} 项较远未拾取点位</span>")

        for ctr in snapshot.counters:
            rows.append(
                f"<span style='color:{t.warning.name()};'>[{html.escape(ctr.kind_label)}]</span> "
                f"<b style='color:{t.text_primary.name()};'>{html.escape(ctr.name)}</b> "
                f"<span style='color:{t.warning.name()};'>×{ctr.remaining_count} 本区未收集</span>"
            )

        self._list_label.setText('<div style="line-height:160%">' + "<br/>".join(rows) + "</div>")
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
    search_requested = pyqtSignal(str, str)

    def __init__(self) -> None:
        super().__init__(None)
        self._theme = ThemeSpec()
        self._game_id: str | None = None
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowTitle("引路人 · 提问模式")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, False)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._focus_origin = None
        self._focus_attempts = 0
        self._interaction_open = False
        self._focus_timer = QTimer(self)
        self._focus_timer.setInterval(80)
        self._focus_timer.timeout.connect(self._acquire_input)
        self.setFixedWidth(560)
        self._build_ui()
        self._apply_styles()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        self._header = QLabel("引路人 · 提问模式")
        layout.addWidget(self._header)
        self._input_status = QLabel("正在输入 · Enter 发送 · Esc 返回游戏")
        self._input_status.setWordWrap(True)
        layout.addWidget(self._input_status)
        self._pause_status = QLabel("游戏暂停状态未知，请留意周围环境。")
        self._pause_status.setWordWrap(True)
        layout.addWidget(self._pause_status)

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
        self._screen_chk = QCheckBox("参考当前画面")
        self._screen_chk.setChecked(True)
        tier_row.addWidget(self._screen_chk)
        layout.addLayout(tier_row)

        self._question_input = QLineEdit()
        self._question_input.setPlaceholderText("直接输入问题，如需要哪种原料、想制作什么")
        self._question_input.setAccessibleName("攻略问题")
        self._question_input.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._question_input.setMaxLength(500)
        self._question_input.returnPressed.connect(self._on_submit)
        layout.addWidget(self._question_input)

        self._correction_toggle = QToolButton()
        self._correction_toggle.setText("补充或纠正当前位置")
        self._correction_toggle.setCheckable(True)
        layout.addWidget(self._correction_toggle)
        self._correction_input = QLineEdit()
        self._correction_input.setPlaceholderText("可选玩家纠偏（如：我已经到农场风车了，遥测滞后）")
        self._correction_input.returnPressed.connect(self._on_submit)
        layout.addWidget(self._correction_input)
        self._correction_input.hide()
        self._correction_toggle.toggled.connect(self._correction_input.setVisible)
        self._correction_toggle.toggled.connect(lambda _: self.adjustSize())
        self._answer_toggle = QToolButton()
        self._answer_toggle.setText("查看最近回答")
        self._answer_toggle.setCheckable(True)
        self._answer_toggle.hide()
        self._answer_view = QPlainTextEdit()
        self._answer_view.setReadOnly(True)
        self._answer_view.setMaximumHeight(130)
        self._answer_view.setAccessibleName("最近攻略回答")
        self._answer_view.hide()
        self._answer_toggle.toggled.connect(self._answer_view.setVisible)
        self._answer_toggle.toggled.connect(lambda _: self.adjustSize())
        layout.addWidget(self._answer_toggle)
        layout.addWidget(self._answer_view)
        self._question_input.installEventFilter(self)
        self._correction_input.installEventFilter(self)
        self._escape_shortcut = QShortcut(QKeySequence("Escape"), self)
        self._escape_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._escape_shortcut.activated.connect(self.close_and_return_focus)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self._cancel_btn = QPushButton("返回游戏")
        self._cancel_btn.clicked.connect(self.close_and_return_focus)
        self._search_btn = QPushButton("联网查攻略")
        self._search_btn.hide()
        self._search_btn.clicked.connect(self._on_search)
        self._source_btn = QPushButton("复制最近来源")
        self._source_btn.hide()
        self._source_btn.clicked.connect(self._copy_source)
        self._source_url = ""
        self._send_btn = QPushButton("发送")
        self._send_btn.clicked.connect(self._on_submit)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._source_btn)
        btn_row.addWidget(self._search_btn)
        btn_row.addWidget(self._send_btn)
        layout.addLayout(btn_row)

    def set_search_enabled(self, enabled: bool) -> None:
        self._search_btn.setVisible(enabled)
        if enabled:
            self._r2.setChecked(True)

    def set_source_url(self, url: str | None) -> None:
        self._source_btn.setText("复制最近来源")
        self._source_url = url if isinstance(url, str) and url.startswith(("https://", "http://")) else ""
        self._source_btn.setVisible(bool(self._source_url))

    def _copy_source(self) -> None:
        if self._source_url:
            QApplication.clipboard().setText(self._source_url)
            self._source_btn.setText("来源已复制")

    def _on_search(self) -> None:
        question = self._question_input.text().strip()
        if not question:
            self._question_input.setFocus()
            return
        level = "walkthrough" if self._r3.isChecked() else ("direction" if self._r1.isChecked() else "approach")
        self.close_and_return_focus()
        self.search_requested.emit(question, level)

    def set_include_screen(self, enabled: bool) -> None:
        self._screen_chk.setChecked(enabled)

    def set_theme(self, game_id: str | None, theme: ThemeSpec) -> None:
        if game_id != self._game_id and self._interaction_open:
            self.close_and_return_focus()
        if game_id != self._game_id:
            self.clear_context()
        self._game_id = game_id
        self._theme = theme
        self._apply_styles()
        self.update()

    def _apply_styles(self) -> None:
        t = self._theme
        self.setFont(QFont(t.font_family, 10))
        self._header.setFont(QFont(t.font_family, 13, QFont.Weight.Bold))
        for label in (self._input_status, self._pause_status):
            label.setStyleSheet(f"color:{t.text_muted.name()};background:transparent;")
        self._answer_view.setStyleSheet(
            f"color:{t.text_primary.name()};background:rgba(0,0,0,50);border-radius:8px;padding:8px;")
        for button in (self._correction_toggle, self._answer_toggle, self._search_btn, self._source_btn):
            button.setStyleSheet(f"color:{t.text_primary.name()};background:rgba(255,255,255,24);"
                                "padding:6px 10px;border-radius:6px;")
        self._header.setStyleSheet(f"color: {t.accent.name()};")
        input_css = (
            f"QLineEdit {{ background: rgba(10,12,16,220); color: {t.text_primary.name()}; "
            f"border: 1px solid {t.border.name()}; padding: 6px 8px; border-radius: 3px; }}"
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

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        t = self._theme
        rect = self.rect().adjusted(1, 1, -1, -1)
        fill = QLinearGradient(0, 0, 0, self.height())
        fill.setColorAt(0, t.background)
        fill.setColorAt(1, t.background_bottom)
        painter.setBrush(fill)
        painter.setPen(QPen(QBrush(_gradient(self.width(), t.border_gradient)), 1))
        painter.drawRoundedRect(rect, max(4, t.corner_radius_px), max(4, t.corner_radius_px))
        painter.end()

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close_and_return_focus()
            return
        super().keyPressEvent(event)

    def set_pause_state(self, frame: TelemetryFrame | None) -> None:
        session = frame.session if frame else None
        if session and session.paused is True:
            text = "游戏已暂停"
        elif session and session.paused is False:
            text = "游戏仍在运行，请留意周围环境。"
        else:
            text = "游戏暂停状态未知，请留意周围环境。"
        self._pause_status.setText(text)

    def set_last_answer(self, hint: HudHint) -> None:
        if hint.game_id != self._game_id:
            return
        self._answer_view.setPlainText(hint.title + "\n" + hint.body)
        self._answer_toggle.show()
        if self.isVisible():
            self.adjustSize()

    def clear_context(self) -> None:
        self._question_input.clear()
        self._correction_input.clear()
        self._answer_view.clear()
        self._answer_toggle.setChecked(False)
        self._answer_toggle.hide()
        self.set_source_url(None)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.InputMethod:
            self._preedit = bool(event.preeditString())
        return super().eventFilter(watched, event)

    def _acquire_input(self) -> None:
        if not self._interaction_open or not self.isVisible():
            self._focus_timer.stop()
            return
        hwnd = int(self.winId())
        self._focus_attempts += 1
        allowed = {self._focus_origin, hwnd}
        focused = (activate_window(hwnd, allowed, release_cursor=True)
                   if sys.platform == "win32" else self.isActiveWindow())
        print(f"[hud] input_focus={'acquired' if focused else 'pending'} attempt={self._focus_attempts}", flush=True)
        if focused:
            self.activateWindow()
            self._question_input.setFocus(Qt.FocusReason.ShortcutFocusReason)
            self._input_status.setText("正在输入 · Enter 发送 · Esc 返回游戏")
            self._focus_timer.stop()
        elif (self._focus_attempts >= 4 or
              (sys.platform == "win32" and foreground_window() not in allowed)):
            self._input_status.setText("点击输入框开始输入 · Esc 返回游戏")
            self._focus_timer.stop()

    def open_centered(self) -> None:
        self._focus_origin = foreground_window()
        self._focus_attempts = 0
        self._interaction_open = True
        self._preedit = False
        # These flags apply only to the editor, never to the click-through HUD.
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        target = _resolve_game_logical_rect(self._game_id, None, None)
        self.setFixedWidth(max(300, min(560, target.width() - 32)))
        self.adjustSize()
        self.move(target.center() - self.rect().center())
        self.show()
        self.raise_()
        self.activateWindow()
        self._question_input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._focus_timer.start()
        self._acquire_input()

    def hideEvent(self, event):
        self._focus_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.close_and_return_focus()
        event.accept()

    def close_and_return_focus(self) -> None:
        if not self._interaction_open:
            self.hide()
            return
        self._interaction_open = False
        self._focus_timer.stop()
        self._preedit = False
        self.hide()
        _restore_game_focus(self._game_id)

    def _on_submit(self) -> None:
        if getattr(self, "_preedit", False):
            return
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
        self.submitted.emit(q, level, corr, self._screen_chk.isChecked())


def _normalize_key_sequence(seq: QKeySequence) -> str:
    text = seq.toString(QKeySequence.SequenceFormat.PortableText).strip()
    if not text:
        return ""
    first = text.split(",")[0].strip()
    first = first.replace("Meta+", "Win+")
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
            "screen_analyze": "单独单帧截屏分析 (VLM)",
            "quick_ask": "唤出悬浮提问 / 玩家纠偏框",
            "toggle_hud": "显示 / 隐藏 HUD 悬浮窗",
            "voice_assistant": "按住语音提问",
            "fade_hint": "收起主提示文字",
        }
        for key, label in labels.items():
            edit = QKeySequenceEdit(QKeySequence(getattr(bindings, key)))
            self._edits[key] = edit
            err = reg_status.get(key)
            if err is None:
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


class HudAppController(QObject):
    """Bridges WS telemetry stream, global hotkeys, and themed transparent HUD."""

    games_loaded = pyqtSignal(dict)
    telemetry_received = pyqtSignal(dict)
    event_received = pyqtSignal(dict)
    hud_hint_received = pyqtSignal(dict)
    ask_finished = pyqtSignal(dict, int)
    bundle_finished = pyqtSignal(dict, int)
    ask_failed = pyqtSignal(str, int)
    hotkey_action_signal = pyqtSignal(str)
    voice_event = pyqtSignal(dict, int)

    def __init__(
        self,
        app: QApplication,
        server_url: str,
        initial_game_id: str | None = None,
        games_dir: Path | None = None,
        hotkeys_path: Path | None = None,
    ) -> None:
        super().__init__()
        self.app = app
        self.server_url = server_url.rstrip("/")
        self.games_dir = games_dir
        self.hotkeys_path = hotkeys_path
        self._games_catalog: dict[str, dict[str, Any]] = discover_manifests(games_dir)
        self._active_game_id: str | None = initial_game_id
        self._last_zone_label: str | None = None
        self._last_context_key: tuple[Any, ...] = (initial_game_id, None, None, None, None)
        self._request_in_flight = False
        self._search_pending = False
        self._progressive = ProgressiveTriggerState(reset_timeout_sec=45.0)
        self._cached_bundle: dict[str, Any] | None = None
        self._cached_tier_idx: int = -1
        self._preview_bundle: dict[str, Any] | None = None
        self._desired_tier_idx: int = 0
        self._bindings = load_hotkey_bindings(hotkeys_path)

        self._stop_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws_thread: threading.Thread | None = None
        self._tray: QSystemTrayIcon | None = None
        self._knowledge_engine = FileKnowledgeEngine(games_dir=games_dir)
        self._latest_frame: TelemetryFrame | None = None
        self._request_seq = 0
        from core.voice import load_settings
        from core.voice_audio import VoiceAudio
        self._voice_settings = load_settings()
        self._voice_audio = VoiceAudio()
        self._voice_seq = 0
        self._voice_release = threading.Event()
        self._voice_interrupt = threading.Event()
        self._voice_active = False
        self._voice_ui_hidden = False
        self._voice_text = ""
        self._voice_answer = None
        self._last_voice_reminder = -60.0
        self._last_altg_hint = None
        self._voice_timer = QTimer(self)
        self._voice_timer.setInterval(15)
        self._voice_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._voice_timer.timeout.connect(self._poll_voice_release)
        self.voice_event.connect(self._on_turn_event)
        self._fade_animation = None
        self._context_changed = False
        self._expiry_timer = QTimer(self)
        self._expiry_timer.setSingleShot(True)
        self._expiry_timer.timeout.connect(self._expire_frame)

        self.hud = HudOverlayWindow(games_dir=games_dir)
        self.hud.set_bindings(self._bindings)
        self.hud.became_hidden.connect(self._on_hud_hidden)
        self.collectibles_hud = CollectiblesOverlayWindow(games_dir=games_dir)
        self.collectibles_hud.set_bindings(self._bindings)
        self.quick_ask = QuickAskPopup()
        self.quick_ask.submitted.connect(self._on_quick_ask_submitted)
        self.quick_ask.search_requested.connect(self._on_search_requested)

        self.hotkey_mgr = Win32HotkeyManager(self._emit_hotkey_action)
        self._reg_status = self.hotkey_mgr.reload(self._bindings)
        app.installNativeEventFilter(self.hotkey_mgr)
        self.hotkey_action_signal.connect(self._handle_hotkey_action)

        self._fallback_timer = QTimer(self)
        self._fallback_timer.setInterval(15)
        self._fallback_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._fallback_timer.timeout.connect(self.hotkey_mgr.poll_fallback_hotkeys)
        if self.hotkey_mgr.has_fallback_bindings:
            self._fallback_timer.start()

        self.games_loaded.connect(self._on_games_loaded)
        self.telemetry_received.connect(self._on_telemetry)
        self.event_received.connect(self._on_event)
        self.hud_hint_received.connect(self._on_ws_hud_hint)
        self.ask_finished.connect(self._on_ask_finished)
        self.bundle_finished.connect(self._on_bundle_finished)
        self.ask_failed.connect(self._on_ask_failed)

        if self._active_game_id:
            self._apply_game_theme(self._active_game_id)

        self._setup_tray()
        print(f"[hud] ready server={self.server_url} game={self._active_game_id}", flush=True)
        print(f"[hud] hotkey_status={self._reg_status}", flush=True)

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

        act_prog = QAction(f"渐进引导 + VLM ({self._bindings.progressive_guide})", menu)
        act_prog.triggered.connect(lambda: self._handle_hotkey_action("progressive_guide"))
        act_col = QAction(f"全收集导航浮窗 ({self._bindings.toggle_collectibles})", menu)
        act_col.triggered.connect(lambda: self._handle_hotkey_action("toggle_collectibles"))
        act_scr = QAction(f"单帧画面分析 ({self._bindings.screen_analyze})", menu)
        act_scr.triggered.connect(lambda: self._handle_hotkey_action("screen_analyze"))
        act_ask = QAction(f"快捷提问 / 纠偏 ({self._bindings.quick_ask})", menu)
        act_ask.triggered.connect(lambda: self._handle_hotkey_action("quick_ask"))
        act_tog = QAction(f"显示 / 隐藏 HUD ({self._bindings.toggle_hud})", menu)
        act_tog.triggered.connect(lambda: self._handle_hotkey_action("toggle_hud"))
        voice_menu = QMenu("语音设置", menu)
        for field, label in (("auto_screen", "允许按需查看前台游戏画面"), ("reminders", "低生命值提醒")):
            action = QAction(label, voice_menu)
            action.setCheckable(True)
            action.setChecked(getattr(self._voice_settings, field))
            action.toggled.connect(lambda checked, key=field: self._set_voice_setting(key, checked))
            voice_menu.addAction(action)
        volume_menu = QMenu("播报时降低游戏音量", voice_menu)
        for percent in (0, 30, 60, 100):
            action = QAction(f"降低 {percent}%", volume_menu)
            action.triggered.connect(lambda checked=False, value=percent: self._set_voice_setting("duck_percent", value))
            volume_menu.addAction(action)
        voice_menu.addMenu(volume_menu)
        voice_action = QAction(f"按住 {self._bindings.voice_assistant} 提问", voice_menu)
        voice_action.setEnabled(False)
        voice_menu.addAction(voice_action)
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
        menu.addAction(act_scr)
        menu.addAction(act_ask)
        menu.addAction(act_tog)
        menu.addSeparator()
        menu.addAction(act_hk)
        menu.addMenu(voice_menu)
        menu.addMenu(theme_menu)
        menu.addSeparator()
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.show()
        self._tray = tray

    def _set_voice_setting(self, key, value):
        from core.voice import VoiceSettings, save_settings
        self._voice_settings = VoiceSettings.model_validate({**self._voice_settings.model_dump(), key: value})
        save_settings(self._voice_settings)

    def _cancel_voice(self):
        self._voice_seq += 1
        self._voice_release.set()
        self._voice_interrupt.set()
        self._voice_timer.stop()
        self.hud.set_voice_phase(None)
        self._voice_active = False
        self._voice_answer = None
        self._voice_text = ""

    def _poll_voice_release(self):
        if not hotkey_held(self._bindings.voice_assistant):
            self._voice_release.set()
            self._voice_timer.stop()
            self.hud.set_voice_phase("thinking")

    def _start_voice(self):
        if not self._active_game_id or self._loop is None:
            self.hud.show_status("请先启动采集服务并进入游戏。")
            return
        self._cancel_voice()
        if self._fade_animation is not None:
            self._fade_animation.stop()
        self._invalidate_request()
        self._voice_release = threading.Event()
        self._voice_interrupt = threading.Event()
        self._voice_active = True
        self._voice_ui_hidden = False
        seq = self._voice_seq
        manifest = (self._games_catalog.get(self._active_game_id) or {}).get("manifest") or {}
        names = (manifest.get("window_capture") or {}).get("process_names", [])
        turn = {"game_id": self._active_game_id, "question": "语音提问",
                "recent_hud_hint": self._last_altg_hint}
        self._voice_timer.start()
        self.hud.show_status(f"请按住 {self._bindings.voice_assistant}，麦克风准备中…")
        future = asyncio.run_coroutine_threadsafe(self._voice_audio.run(
            self.server_url, turn, self._voice_settings, self._voice_release, self._voice_interrupt,
            lambda event: self.voice_event.emit(event, seq), names,
        ), self._loop)
        future.add_done_callback(lambda result: self.voice_event.emit({"kind": "done"}, seq))

    def _on_turn_event(self, event, seq):
        if seq != self._voice_seq:
            return
        kind = event.get("kind")
        if kind == "peak":
            wave = self.hud._wave
            if wave.phase == "listening":
                wave.peak = max(wave.peak, event["value"])
            return
        if kind == "speaking":
            self.hud.set_voice_phase("speaking")
            return
        if kind == "latency":
            print("[voice] " + str({k: v for k, v in event.items() if k.endswith("_ms")}), flush=True)
            return
        if kind == "done":
            self.hud.set_voice_phase(None)
            self._voice_active = False
            self._voice_timer.stop()
            return
        if kind == "empty":
            if not self._voice_ui_hidden:
                self.hud.show_status(f"没有识别到语音。按住 {self._bindings.voice_assistant} 说完再松开，或按 {self._bindings.quick_ask} 打字。")
            return
        if kind == "cancelled":
            if not self._voice_ui_hidden:
                self.hud.show_status("已取消语音提问。")
            return
        if kind in {"listening", "partial", "recognized", "error"}:
            text = event.get("text") or "正在听…"
            if kind == "recognized":
                text = f"你说：{text}"
            if not self._voice_ui_hidden:
                self.hud.show_status(text)
                if kind != "error":
                    self.hud.set_voice_phase("thinking" if self._voice_release.is_set() or kind == "recognized" else "listening")
            return
        if kind == "reply":
            if event.get("text_delta"):
                self._voice_text += event["text_delta"]
                if not self._voice_ui_hidden:
                    self.hud.show_status(self._voice_text)
                    self.hud.set_voice_phase(self.hud._wave.phase)
            if event.get("answer"):
                self._voice_answer = event["answer"]
                hint = HudHint.model_validate(self._voice_answer["hud_hint"])
                self.quick_ask.set_last_answer(hint)
                self.quick_ask.set_source_url(hint.source_ref)
                if not self._voice_ui_hidden:
                    self.hud.render_hint(hint)
            if event.get("error") and not self._voice_ui_hidden:
                # Keep the answer visible when only speech synthesis failed.
                self.hud.show_status(self._voice_text or event["error"])
            if (event.get("metrics") or {}).get("code") == "tts_failed":
                print("[voice] speech unavailable, text retained", flush=True)

    def _fade_main_hint(self):
        self._voice_ui_hidden = True
        if not self.hud.isVisible():
            return
        self.hud._ttl_timer.stop()
        self.hud._entrance.stop()
        self._fade_animation = QPropertyAnimation(self.hud, b"windowOpacity", self)
        self._fade_animation.setDuration(320)
        self._fade_animation.setStartValue(self.hud.windowOpacity())
        self._fade_animation.setEndValue(0.0)
        def hidden():
            self.hud.hide_with_fade()
            self.hud.setWindowOpacity(.98)
        self._fade_animation.finished.connect(hidden)
        self._fade_animation.start()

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

    def _open_hotkey_settings(self) -> None:
        dlg = HotkeySettingsDialog(self._bindings, self._reg_status)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new_bindings = dlg.result_bindings()
            self._bindings = new_bindings
            save_hotkey_bindings(new_bindings, self.hotkeys_path)
            self._reg_status = self.hotkey_mgr.reload(new_bindings)
            if self.hotkey_mgr.has_fallback_bindings:
                self._fallback_timer.start()
            else:
                self._fallback_timer.stop()
            self.hud.set_bindings(new_bindings)
            self.collectibles_hud.set_bindings(new_bindings)
            self._setup_tray()
            print(f"[hud] hotkey_reloaded={self._reg_status}", flush=True)

    def _apply_game_theme(self, game_id: str) -> None:
        info = self._games_catalog.get(game_id) or {}
        manifest = info.get("manifest") or {}
        if game_id == self._active_game_id:
            self._voice_audio.worker.submit(
                self._voice_audio.configure_vocabulary, manifest.get("voice_vocabulary"))
        ui_theme = info.get("ui_theme")
        display_name = str(manifest.get("display_name") or game_id)
        self.hud.apply_theme(game_id, ui_theme, display_name=display_name)
        self.collectibles_hud.apply_theme(game_id, ui_theme)
        self.quick_ask.set_theme(game_id, self.hud._theme)
        self.quick_ask.set_include_screen(bool(manifest.get("quick_ask_include_screen", True)))
        self.quick_ask.set_search_enabled(bool(manifest.get("guide_search")))
        if self._tray is not None:
            self._tray.setIcon(_build_tray_icon(self.hud._theme.accent))

    def _expire_frame(self) -> None:
        self._last_altg_hint = None
        self._cancel_voice()
        self._latest_frame = None
        self.quick_ask.set_pause_state(None)
        self._last_zone_label = None
        self._expiry_timer.stop()
        self._context_changed = True
        if not self._search_pending:
            self._on_hud_hidden()
            self.hud.hide()
        self.hud._compass.set_bearing(None)
        if self.collectibles_hud.isVisible():
            self._refresh_collectibles_hud()

    def _compute_collectibles_snapshot(self) -> CollectibleNavSnapshot | None:
        frame = self._latest_frame
        if frame is None:
            return None
        if frame.entities is None or not frame.capabilities.entities:
            return CollectibleNavSnapshot(zone_display_name=self._last_zone_label)
        pack = self._knowledge_engine.load_pack(frame.game_id)
        return build_collectible_navigation(
            frame,
            collectible_kinds=pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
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
        snap = self._compute_collectibles_snapshot()
        self.collectibles_hud.render_snapshot(snap)

    def _invalidate_request(self) -> None:
        self._search_pending = False
        self._request_seq += 1
        self._request_in_flight = False

    def _begin_request(self) -> int:
        self._search_pending = False
        self._request_seq += 1
        self._context_changed = False
        self._request_in_flight = True
        return self._request_seq

    def _on_hud_hidden(self) -> None:
        self._voice_ui_hidden = True
        self._invalidate_request()
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        self._progressive.reset()
        print(f"[hud] hidden -> cache_cleared (next {self._bindings.progressive_guide} starts fresh from L1)", flush=True)

    def _build_instant_local_bundle(self, game_id: str) -> dict[str, Any] | None:
        frame = self._latest_frame
        if frame is None or frame.game_id != game_id:
            return None
        local = build_local_advisory(frame, games_dir=self._knowledge_engine.games_dir)
        if local is not None:
            return local.bundle(frame)
        manifest = (self._games_catalog.get(game_id) or {}).get("manifest") or {}
        if manifest.get("local_navigation_only"):
            return None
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
            "direction": f"再按 {self._bindings.progressive_guide} 查看战术思路 (L2 · 后台 AI 精修中)",
            "approach": f"再按 {self._bindings.progressive_guide} 查看分步解法 (L3 · 后台 AI 精修中)",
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

    def _handle_hotkey_action(self, action: str) -> None:
        print(f"[hud] hotkey_triggered={action}", flush=True)
        if self.quick_ask.isVisible() and action not in {"quick_ask", "toggle_hud"}:
            return
        if action == "toggle_hud" and self.quick_ask.isVisible():
            self.quick_ask.close_and_return_focus()
            return
        if action == "voice_assistant":
            self._start_voice()
            return
        if action == "fade_hint":
            self._fade_main_hint()
            return
        if action == "toggle_hud":
            if self._voice_answer is not None and not self.hud.isVisible():
                self._voice_ui_hidden = False
                self.hud.render_hint(HudHint.model_validate(self._voice_answer["hud_hint"]))
                return
            self._voice_ui_hidden = self.hud.isVisible()
            if self.hud.isVisible():
                self.hud.toggle_visibility()  # became_hidden invalidates pending requests
            elif self._latest_frame is None or not self._active_game_id:
                self._context_changed = False
                self.hud.show_status("等待游戏实时数据，请确认游戏和采集服务已连接。")
            elif self._context_changed:
                self._context_changed = False
                self.hud.show_status(f"当前状态已更新，按 {self._bindings.progressive_guide} 获取新指引。")
            else:
                self.hud.toggle_visibility()
            return
        if action == "toggle_collectibles":
            if self.collectibles_hud.isVisible():
                self.collectibles_hud.hide()
                print("[hud] collectibles_nav=hidden", flush=True)
            else:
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
                self._cancel_voice()
                self.quick_ask.set_pause_state(self._latest_frame)
                self.quick_ask.open_centered()
            return
        if action == "progressive_guide" and self._request_in_flight:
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
            tiers_order: tuple[HintLevel, ...] = ("direction", "approach", "walkthrough")
            if (self.hud.isVisible() and self._cached_bundle is not None
                    and (self._cached_bundle.get("llm_metrics") or {}).get("source") != "navigation_status"):
                next_idx = (self._cached_tier_idx + 1) % 3
                lvl = tiers_order[next_idx]
                self._render_bundle_tier(self._cached_bundle, lvl, next_idx, cached=True)
                return

            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0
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
        if not gid:
            self.hud.show_status("请先启动对应游戏的助手。")
            return
        self._dispatch_ask(
            game_id=gid,
            question=question,
            hint_level=hint_level,  # type: ignore[arg-type]
            screen_mode="always" if include_screen else "never",
            player_correction=correction or None,
            source="hud_quick_ask",
        )

    def _on_search_requested(self, question: str, hint_level: HintLevel) -> None:
        if not self._active_game_id:
            self.hud.show_status("请先启动对应游戏的助手。")
            return
        self._dispatch_ask(game_id=self._active_game_id, question=question, hint_level=hint_level,
                           screen_mode="never", player_correction=None, source="hud_search", web_search=True)

    def _dispatch_progressive_bundle(self, *, game_id: str) -> None:
        if self._fade_animation is not None:
            self._fade_animation.stop()
        seq = self._begin_request()
        self._desired_tier_idx = 0
        preview = self._build_instant_local_bundle(game_id)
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
        if preview is not None and (preview.get("llm_metrics") or {}).get("source") == "local_advisory":
            self._cached_bundle = preview
            self._cached_tier_idx = 0
            self._preview_bundle = None
            self._request_in_flight = False
            return
        if self._loop is None:
            self._request_in_flight = False
            if preview is None:
                self.hud.render_hint(
                    HudHint(game_id=game_id, hint_level="direction", title="未连接服务", body="后台网络线程尚未就绪。")
                )
            return
        payload = {
            "game_id": game_id,
            "question": "",  # Empty question selects default navigation at the gateway.
            "screen_mode": "auto",
            "source": "hud_hotkey",
        }
        asyncio.run_coroutine_threadsafe(self._post_guide_progressive(payload, seq), self._loop)

    def _dispatch_ask(
        self,
        *,
        game_id: str,
        question: str,
        hint_level: HintLevel,
        screen_mode: str,
        player_correction: str | None,
        source: str = "hud_hotkey",
        web_search: bool = False,
    ) -> None:
        self._cancel_voice()
        seq = self._begin_request()
        self._search_pending = web_search
        self.hud.show_loading(
            hint_level,
            "正在联网查攻略…" if web_search else ("正在查看游戏画面…" if screen_mode == "always" else "正在查找相关指引…"),
            used_screen=(screen_mode == "always"),
        )
        if self._loop is None:
            self._request_in_flight = False
            self._search_pending = False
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
            "web_search": web_search,
        }
        asyncio.run_coroutine_threadsafe(self._post_guide_ask(payload, seq), self._loop)

    async def _post_guide_progressive(self, payload: dict[str, Any], seq: int) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=45.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(f"{self.server_url}/api/v1/guide/progressive", json=payload) as resp:
                    data = await resp.json()
                    if resp.status >= 400:
                        self.ask_failed.emit(str(data.get("error") or f"HTTP {resp.status}"), seq)
                    else:
                        self.bundle_finished.emit(data, seq)
        except Exception as exc:
            self.ask_failed.emit(str(exc), seq)

    async def _post_guide_ask(self, payload: dict[str, Any], seq: int) -> None:
        try:
            timeout = aiohttp.ClientTimeout(total=45.0)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(f"{self.server_url}/api/v1/guide/ask", json=payload) as resp:
                    data = await resp.json()
                    if resp.status >= 400:
                        self.ask_failed.emit(str(data.get("error") or f"HTTP {resp.status}"), seq)
                    else:
                        self.ask_finished.emit(data, seq)
        except Exception as exc:
            self.ask_failed.emit(str(exc), seq)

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
        self.quick_ask.set_last_answer(hint)
        self.quick_ask.set_source_url(hint.source_ref)
        self._last_altg_hint = (f"[{lvl} · {hint.title}] {hint.body}")[:300]
        ctx_sum = bundle_data.get("context_summary") or {}
        zone_label = ctx_sum.get("zone_display_name") or self._last_zone_label
        used_screen = bool(bundle_data.get("used_screen"))
        enemy_tactics = tier_raw.get("enemy_tactics") or []
        self._cached_tier_idx = idx
        self.hud.render_hint(
            hint,
            used_screen=used_screen,
            missables=tier_raw.get("missables") or [],
            zone_label=zone_label,
            follow_up=tier_raw.get("follow_up_prompt"),
            enemy_tactics=enemy_tactics,
            body_template=tier_raw.get("body_template"),
            spatial_anchors={key: {**value, "bearing_step_deg": 0 if lvl == "walkthrough" else value.get("bearing_step_deg", 0)}
                             for key, value in (bundle_data.get("spatial_anchors") or {}).items()},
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
            print(f"[hud] cache_switch level={lvl} title={hint.title!r}", flush=True)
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
            print(
                f"[hud] bundle_ready level={lvl} used_screen={used_screen} "
                f"latency={metrics.get('latency_ms')}ms tokens={metrics.get('total_tokens')} "
                f"capture={cap_path}",
                flush=True,
            )

    def _on_bundle_finished(self, data: dict[str, Any], seq: int | None = None) -> None:
        if seq is not None and seq != self._request_seq:
            return
        was_previewing = self._preview_bundle is not None
        self._request_in_flight = False
        self._preview_bundle = None
        self._cached_bundle = data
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
            print(
                f"[hud] bundle_ready level=direction (cached silently; keeping visible L1 to prevent jump) "
                f"used_screen={bool(data.get('used_screen'))} latency={metrics.get('latency_ms')}ms "
                f"tokens={metrics.get('total_tokens')} capture={cap_path}",
                flush=True,
            )
            return
        self._render_bundle_tier(data, tiers_order[idx], idx, cached=False)

    def _on_ask_finished(self, data: dict[str, Any], seq: int | None = None) -> None:
        if seq is not None and seq != self._request_seq:
            return
        self._search_pending = False
        self._request_in_flight = False
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        hint_raw = data.get("hud_hint")
        if not isinstance(hint_raw, dict):
            return
        hint = HudHint.model_validate(hint_raw)
        self.quick_ask.set_last_answer(hint)
        self.quick_ask.set_source_url(hint.source_ref)
        ctx_sum = data.get("context_summary") or {}
        zone_label = ctx_sum.get("zone_display_name") or self._last_zone_label
        metrics = data.get("llm_metrics") or {}
        print(
            f"[hud] ask_finished level={hint.hint_level} used_screen={bool(data.get('used_screen'))} "
            f"latency={metrics.get('latency_ms')}ms tokens={metrics.get('total_tokens')} title={hint.title!r}",
            flush=True,
        )
        self.hud.render_hint(
            hint,
            used_screen=bool(data.get("used_screen")),
            missables=data.get("missables") or [],
            zone_label=zone_label,
            follow_up=data.get("follow_up_prompt") or (f"按 {self._bindings.quick_ask} 可复制最近来源" if hint.source_ref and metrics.get("source") == "guide_search" else None),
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

    def _on_ask_failed(self, err: str, seq: int | None = None) -> None:
        if seq is not None and seq != self._request_seq:
            return
        self._search_pending = False
        self._request_in_flight = False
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

    def _on_telemetry(self, frame: dict[str, Any]) -> None:
        gid = frame.get("game_id")
        if not gid:
            return
        try:
            validated = validate_telemetry_dict(frame)
        except Exception:
            return
        recovered = self._latest_frame is None
        if gid != self._active_game_id:
            self._active_game_id = gid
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
        self._latest_frame = validated
        self.quick_ask.set_pause_state(validated)
        manifest = (self._games_catalog.get(gid) or {}).get("manifest") or {}
        timeout = telemetry_timeout(manifest, default=None)
        self._expiry_timer.stop()
        if timeout is not None:
            age = frame_age_sec(self._latest_frame)
            if age is None or not -2 <= age <= timeout:
                self._expire_frame()
                return
            self._expiry_timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._expiry_timer.start(max(1, math.ceil((timeout - age) * 1000)))
        epoch = (frame.get("extensions") or {}).get("context_epoch")
        if ((recovered and timeout is not None) or self._last_context_key[-1] != epoch
                or (epoch is not None and self._last_context_key[2] != raw_zid)
                or self._last_context_key[0] != gid):
            self._last_altg_hint = None
            self.quick_ask.clear_context()
            self._cancel_voice()
            self._context_changed = True
            if not self._search_pending or self._last_context_key[0] != gid:
                self._invalidate_request()
                self.hud.hide()
            self.hud._compass.set_bearing(None)
        if self.collectibles_hud.isVisible():
            self._refresh_collectibles_hud()
        if self.hud.isVisible() and self._latest_frame is not None:
            self.hud.refresh_dynamic_state(
                self._latest_frame,
                supplies_nav=self._compute_supplies_snapshot(),
                collectibles_nav=self._compute_collectibles_snapshot(),
                hide_collectible_missables=self.collectibles_hud.isVisible(),
                zone_group_divisor=self._active_zone_divisor(),
            )

        new_key = (gid, region.get("chapter"), region.get("zone_id"), obj.get("current_id"),
                   (frame.get("extensions") or {}).get("context_epoch"))
        if new_key != self._last_context_key:
            self._last_context_key = new_key
            self._progressive.reset()
            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0

    def _on_event(self, event: dict[str, Any]) -> None:
        frame = self._latest_frame
        if (event.get("type") == "LOW_HEALTH" and self._voice_settings.reminders
                and not self._voice_active and self._loop is not None and frame
                and event.get("game_id", frame.game_id) == frame.game_id
                and time.monotonic() - self._last_voice_reminder >= 60):
            from core.freshness import is_frame_fresh
            if is_frame_fresh(frame, 3) and not (frame.session and (
                    frame.session.in_menu or frame.session.in_cutscene or frame.session.paused)):
                self._last_voice_reminder = time.monotonic()
                self._cancel_voice()
                self._voice_interrupt = threading.Event()
                self._voice_active = True
                seq = self._voice_seq
                manifest = (self._games_catalog.get(frame.game_id) or {}).get("manifest") or {}
                turn = {"game_id": frame.game_id, "question": "生命值偏低", "reminder": True,
                        "voice_id": self._voice_settings.voice_id, "auto_screen": False}
                future = asyncio.run_coroutine_threadsafe(self._voice_audio.reminder(
                    self.server_url, turn, self._voice_settings, self._voice_interrupt,
                    lambda event: self.voice_event.emit(event, seq),
                    (manifest.get("window_capture") or {}).get("process_names", [])), self._loop)
                future.add_done_callback(lambda result: self.voice_event.emit({"kind": "done"}, seq))
        if event.get("type") in ("REGION_CHANGED", "OBJECTIVE_CHANGED", "GAME_CONNECTED"):
            self._progressive.reset()
            self._cached_bundle = None
            self._cached_tier_idx = -1
            self._preview_bundle = None
            self._desired_tier_idx = 0

    def _on_ws_hud_hint(self, payload: dict[str, Any]) -> None:
        self._invalidate_request()
        self._context_changed = False
        self._cached_bundle = None
        self._cached_tier_idx = -1
        self._preview_bundle = None
        self._desired_tier_idx = 0
        hint = HudHint.model_validate(payload)
        if hint.game_id != self._active_game_id:
            self._active_game_id = hint.game_id
            self._apply_game_theme(hint.game_id)
        self.hud.render_hint(
            hint,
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
        def warm():
            try:
                self._voice_audio.warmup()
                print("[voice] local ASR ready", flush=True)
            except Exception:
                print("[voice] ASR unavailable; F9 text input remains available", flush=True)
        self._voice_audio.worker.submit(warm)
        self._ws_thread = threading.Thread(target=self._run_ws_loop, daemon=True)
        self._ws_thread.start()

    def _run_ws_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._ws_worker())
        except asyncio.CancelledError:
            pass
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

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
        self._stop_event.set()
        self._cancel_voice()
        self._voice_audio.shutdown()
        self._invalidate_request()
        self._fallback_timer.stop()
        self._expiry_timer.stop()
        self.hotkey_mgr.unregister_all()
        self.collectibles_hud.hide()
        self.hud.hide()
        self.quick_ask.close_and_return_focus()
        if self._loop and self._loop.is_running():
            loop = self._loop
            def cancel_background() -> None:
                for task in asyncio.all_tasks(loop):
                    task.cancel()
            loop.call_soon_threadsafe(cancel_background)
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
    parser = argparse.ArgumentParser(description="Theme-adaptive transparent click-through HUD overlay")
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="Unified server base URL")
    parser.add_argument("--game", default=None, help="Optional initial game_id")
    parser.add_argument("--include-in-capture", action="store_true", help="Allow display recording of both HUD panels")
    parser.add_argument("--hotkeys-file", type=Path, help="Use a separate hotkey profile for this session")
    parser.add_argument("--self-test", action="store_true", help="Run headless HUD theme/layout self-test")
    args = parser.parse_args()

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
    app.setProperty("includeInCapture", args.include_in_capture)
    controller = HudAppController(app=app, server_url=args.server, initial_game_id=args.game, hotkeys_path=args.hotkeys_file)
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
        return app.exec()
    finally:
        lock_file.unlock()


if __name__ == "__main__":
    raise SystemExit(main())
