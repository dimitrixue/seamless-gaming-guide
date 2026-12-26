"""Explicit, one-shot navigation to a static point selected in the HUD."""

from __future__ import annotations

import json
import math
import re
import tempfile
import time
from typing import Any
from uuid import uuid4

from PyQt6.QtCore import QEvent, QRect, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PyQt6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from core.file_bridge import bridge_temp_dir
from core.poi_matcher import CollectibleNavSnapshot, PoiEntry

_ROLE_KIND = Qt.ItemDataRole.UserRole + 1
_ROLE_KIND_LABEL = Qt.ItemDataRole.UserRole + 2
_ROLE_NAME = Qt.ItemDataRole.UserRole + 3
_ROLE_SUMMARY = Qt.ItemDataRole.UserRole + 4
_ROLE_POI_ID = Qt.ItemDataRole.UserRole + 5
_ROLE_META = Qt.ItemDataRole.UserRole + 6

_RGBA_RE = re.compile(
    r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})(?:\s*,\s*([0-9]*\.?[0-9]+))?\s*\)",
    re.IGNORECASE,
)


def _parse_color(value: Any, fallback: str) -> QColor:
    if isinstance(value, QColor) and value.isValid():
        return QColor(value)
    if isinstance(value, str) and value.strip():
        text = value.strip()
        m = _RGBA_RE.fullmatch(text)
        if m:
            r, g, b = (max(0, min(255, int(m.group(i)))) for i in (1, 2, 3))
            alpha_raw = m.group(4)
            if alpha_raw is None:
                a = 255
            else:
                af = float(alpha_raw)
                a = int(round(af * 255)) if af <= 1.0 else max(0, min(255, int(round(af))))
            return QColor(r, g, b, a)
        c = QColor(text)
        if c.isValid():
            return c
    return QColor(fallback)


def _format_distance_m(distance_m: Any) -> str:
    if isinstance(distance_m, bool) or not isinstance(distance_m, (int, float)):
        return "—"
    val = float(distance_m)
    if not math.isfinite(val) or val < 0.0:
        return "—"
    if val >= 1000.0:
        return f"{val / 1000.0:.1f} km"
    return f"{val:.1f} m"


def _css_rgba(color: QColor) -> str:
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {color.alpha()})"


def write_waypoint_coords(
    session: str,
    x: float,
    y: float,
    *,
    allow_mission: bool = False,
) -> str:
    if not re.fullmatch(r"[a-f0-9]{32}", session):
        raise ValueError("Invalid waypoint session")
    token = uuid4().hex
    destination = bridge_temp_dir(tempfile.gettempdir()) / f"sgg-waypoint-{session}.json"
    temp = destination.with_suffix(f".{token}.tmp")
    payload: dict[str, object] = {
        "id": token,
        "session": session,
        "created_ms": time.time_ns() // 1_000_000,
        "x": round(float(x), 3),
        "y": round(float(y), 3),
        "explicit_request": True,
    }
    if allow_mission:
        payload["allow_mission"] = True
    try:
        temp.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
    return token


def request_waypoint(session: str, point: PoiEntry) -> str:
    return write_waypoint_coords(session, point.position.x, point.position.y)


class _WaypointItemDelegate(QStyledItemDelegate):
    """Aligned-column delegate with full wrapped summary and optional inverted selection."""

    def __init__(self, palette_cfg: dict[str, Any], parent=None) -> None:
        super().__init__(parent)
        self._surface: QColor = palette_cfg["surface"]
        self._border: QColor = palette_cfg["border"]
        self._text: QColor = palette_cfg["text"]
        self._muted: QColor = palette_cfg["muted"]
        self._accent: QColor = palette_cfg["accent"]
        self._warning: QColor = palette_cfg["warning"]
        self._sel_bg: QColor | None = palette_cfg["selection_bg"]
        self._sel_fg: QColor | None = palette_cfg["selection_fg"]
        self._sel_tint: QColor = palette_cfg["selection_tint"]
        self._hover_bg: QColor = palette_cfg["hover_bg"]
        self._title_font: QFont = palette_cfg["title_font"]
        self._summary_font: QFont = palette_cfg["summary_font"]
        self._mono_font: QFont = palette_cfg["mono_font"]

    def _avail_width(self, option) -> int:
        view = option.widget
        base_w = 0
        if view is not None and hasattr(view, "viewport"):
            base_w = view.viewport().width()
        if base_w <= 0:
            base_w = option.rect.width()
        if base_w <= 0:
            base_w = 360
        return max(120, base_w - 22)

    def sizeHint(self, option, index) -> QSize:
        meta = index.data(_ROLE_META)
        fm_title = QFontMetrics(self._title_font)
        fm_mono = QFontMetrics(self._mono_font)
        top_h = max(fm_title.height(), fm_mono.height())
        summary = str(meta.get("summary") or "") if isinstance(meta, dict) else ""
        pad_t = 8
        pad_b = 8
        if summary:
            fm_sum = QFontMetrics(self._summary_font)
            avail_w = self._avail_width(option)
            sum_rect = fm_sum.boundingRect(
                0,
                0,
                avail_w,
                1000,
                int(Qt.TextFlag.TextWordWrap),
                summary,
            )
            total_h = pad_t + top_h + 4 + max(fm_sum.height(), sum_rect.height()) + pad_b
        else:
            total_h = pad_t + top_h + pad_b
        width = option.rect.width() if option.rect.width() > 0 else 360
        return QSize(width, total_h)

    def paint(self, painter: QPainter, option, index) -> None:
        meta = index.data(_ROLE_META)
        if not isinstance(meta, dict):
            super().paint(painter, option, index)
            return

        rect: QRect = option.rect
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setClipRect(rect)

        use_inverted = selected and self._sel_bg is not None and self._sel_fg is not None
        if use_inverted:
            bg = self._sel_bg
            fg_primary = self._sel_fg
            fg_muted = QColor(self._sel_fg)
            fg_muted.setAlpha(210)
            fg_accent = self._sel_fg
            fg_vert = self._sel_fg
        elif selected:
            bg = self._sel_tint
            fg_primary = self._text
            fg_muted = self._muted
            fg_accent = self._accent
            fg_vert = self._warning
        elif hovered:
            bg = self._hover_bg
            fg_primary = self._text
            fg_muted = self._muted
            fg_accent = self._accent
            fg_vert = self._warning
        else:
            bg = self._surface
            fg_primary = self._text
            fg_muted = self._muted
            fg_accent = self._accent
            fg_vert = self._warning

        painter.fillRect(rect, bg)
        if selected or hovered:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), self._accent)

        divider = QColor(self._border)
        divider.setAlpha(min(divider.alpha(), 140))
        painter.setPen(QPen(divider, 1))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())

        pad_l = 11
        pad_r = 10
        pad_t = 8
        gap = 8
        inner_l = rect.left() + pad_l
        inner_r = rect.right() - pad_r
        avail_w = max(40, inner_r - inner_l)

        fm_title = QFontMetrics(self._title_font)
        fm_mono = QFontMetrics(self._mono_font)
        top_h = max(fm_title.height(), fm_mono.height())

        name = str(meta.get("name") or "")
        arrow = str(meta.get("arrow") or "")
        dist_txt = str(meta.get("distance_txt") or "—")
        vertical = str(meta.get("vertical") or "")
        summary = str(meta.get("summary") or "")

        vert_w = fm_title.horizontalAdvance(vertical) if vertical else 0
        dist_w = max(fm_mono.horizontalAdvance("999.9 m"), fm_mono.horizontalAdvance(dist_txt))
        arrow_w = fm_title.horizontalAdvance(arrow) if arrow else 0

        cursor_r = inner_r
        if vertical:
            vert_rect = QRect(cursor_r - vert_w, rect.top() + pad_t, vert_w, top_h)
            painter.setFont(self._title_font)
            painter.setPen(fg_vert)
            painter.drawText(
                vert_rect,
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                vertical,
            )
            cursor_r = vert_rect.left() - gap

        dist_rect = QRect(cursor_r - dist_w, rect.top() + pad_t, dist_w, top_h)
        painter.setFont(self._mono_font)
        painter.setPen(fg_accent)
        painter.drawText(
            dist_rect,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            dist_txt,
        )
        cursor_r = dist_rect.left() - gap

        if arrow:
            arrow_rect = QRect(cursor_r - arrow_w, rect.top() + pad_t, arrow_w, top_h)
            painter.setFont(self._title_font)
            painter.setPen(fg_accent)
            painter.drawText(arrow_rect, Qt.AlignmentFlag.AlignCenter, arrow)
            cursor_r = arrow_rect.left() - gap

        name_w = max(24, cursor_r - inner_l)
        name_rect = QRect(inner_l, rect.top() + pad_t, name_w, top_h)
        elided_name = fm_title.elidedText(name, Qt.TextElideMode.ElideRight, name_w)
        painter.setFont(self._title_font)
        painter.setPen(fg_primary)
        painter.drawText(
            name_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided_name,
        )

        if summary:
            sum_y = rect.top() + pad_t + top_h + 4
            sum_h = max(0, rect.bottom() - sum_y - 4)
            sum_rect = QRect(inner_l, sum_y, avail_w, sum_h)
            painter.setFont(self._summary_font)
            painter.setPen(fg_muted)
            painter.drawText(
                sum_rect,
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap),
                summary,
            )

        painter.restore()


class WaypointPicker(QDialog):
    """Freeze row order while the player is choosing a destination."""

    def __init__(
        self,
        snapshot: CollectibleNavSnapshot,
        points: list[PoiEntry],
        note: str,
        accent: str,
        *,
        theme: dict[str, Any] | None = None,
    ):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("引路人 · 选择导航点")

        cfg = theme if isinstance(theme, dict) else {}
        bg = _parse_color(cfg.get("background"), "#0D1219")
        if bg.alpha() < 235:
            bg.setAlpha(242)
        surface = _parse_color(cfg.get("surface"), "#151D28")
        if surface.alpha() < 230:
            surface.setAlpha(245)
        border = _parse_color(cfg.get("border"), "#2C3847")
        text_primary = _parse_color(cfg.get("text_primary"), "#F5F7FA")
        text_muted = _parse_color(cfg.get("text_muted"), "#AEBACA")
        accent_color = _parse_color(cfg.get("accent") or accent, accent or "#5EB85C")
        warning_color = _parse_color(cfg.get("warning"), "#EEC784")
        accent_hex = accent_color.name()

        raw_sel_bg = cfg.get("selection_bg")
        raw_sel_fg = cfg.get("selection_fg")
        sel_bg: QColor | None = None
        sel_fg: QColor | None = None
        if raw_sel_bg and raw_sel_fg:
            cand_bg = _parse_color(raw_sel_bg, "")
            cand_fg = _parse_color(raw_sel_fg, "")
            if cand_bg.isValid() and cand_fg.isValid():
                sel_bg = cand_bg
                sel_fg = cand_fg

        flat_panel = bool(cfg.get("flat_panel", False))
        badge_radius = cfg.get("badge_radius_px")
        if type(badge_radius) is not int or badge_radius < 0:
            badge_radius = 0 if flat_panel else 3
        elif flat_panel:
            badge_radius = 0

        font_family = str(cfg.get("font_family") or "Microsoft YaHei UI").strip() or "Microsoft YaHei UI"
        mono_font_name = str(cfg.get("mono_font") or "Cascadia Mono").strip() or "Cascadia Mono"

        title_font = QFont(font_family, 10, QFont.Weight.DemiBold)
        summary_font = QFont(font_family, 9)
        mono_font = QFont(mono_font_name, 10, QFont.Weight.DemiBold)

        sel_tint = QColor(accent_color)
        sel_tint.setAlpha(42)
        sel_tint_css = _css_rgba(sel_tint)
        hover_bg = QColor(text_primary)
        hover_bg.setAlpha(26)

        cat_checked_css = (
            f"background:{sel_bg.name()}; border:1px solid {sel_bg.name()}; color:{sel_fg.name()}; font-weight:600;"
            if sel_bg and sel_fg
            else f"background:{sel_tint_css}; border:1px solid {accent_hex}; color:{text_primary.name()}; font-weight:600;"
        )
        btn_hover_css = (
            f"background:{sel_bg.name()}; border-color:{sel_bg.name()}; color:{sel_fg.name()};"
            if sel_bg and sel_fg
            else f"border-color:{accent_hex};"
        )

        self.setStyleSheet(f"""
            QDialog {{ background:{_css_rgba(bg)}; border:1px solid {_css_rgba(border)}; }}
            QWidget {{ color:{text_primary.name()}; font:10pt '{font_family}'; }}
            QLabel#wpTitle {{ font-size:12pt; font-weight:600; color:{text_primary.name()}; background:transparent; }}
            QLabel#wpCount {{ font-size:9pt; color:{text_muted.name()}; background:transparent; }}
            QLabel#wpNote {{ font-size:9pt; color:{warning_color.name()}; background:transparent; }}
            QLabel#wpHint {{ font-size:9pt; color:{text_muted.name()}; background:transparent; }}
            QLineEdit {{
                background:{_css_rgba(surface)};
                border:1px solid {_css_rgba(border)};
                border-radius:{badge_radius}px;
                padding:6px 8px;
                font-size:10pt;
                color:{text_primary.name()};
            }}
            QLineEdit:focus {{ border:1.5px solid {accent_hex}; }}
            QListWidget {{
                background:{_css_rgba(surface)};
                border:1px solid {_css_rgba(border)};
                border-radius:{badge_radius}px;
                padding:0px;
                outline:none;
            }}
            QListWidget:focus {{ border:1.5px solid {accent_hex}; }}
            QListWidget::item {{ border:none; padding:0px; }}
            QPushButton {{
                background:{_css_rgba(surface)};
                border:1px solid {_css_rgba(border)};
                border-radius:{badge_radius}px;
                padding:5px 10px;
                font-size:9pt;
                color:{text_primary.name()};
            }}
            QPushButton:hover {{ {btn_hover_css} }}
            QPushButton:focus {{ border:1.5px solid {accent_hex}; }}
            QPushButton[role="cat"] {{
                height:28px;
                padding:0px 10px;
                font-size:9pt;
                color:{text_muted.name()};
            }}
            QPushButton[role="cat"]:checked {{
                {cat_checked_css}
            }}
            QPushButton#wpEmptyBtn {{
                background:{_css_rgba(surface)};
                border:1px dashed {accent_hex};
                color:{accent_hex};
                padding:14px 12px;
                font-size:10pt;
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title = QLabel("点击点位，替换游戏地图上的导航终点")
        title.setObjectName("wpTitle")
        title_row.addWidget(title, 1)
        self._count_label = QLabel("")
        self._count_label.setObjectName("wpCount")
        title_row.addWidget(self._count_label, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(title_row)

        if note:
            info = QLabel(note)
            info.setObjectName("wpNote")
            info.setWordWrap(True)
            info.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(info)

        self._search = QLineEdit()
        self._search.setPlaceholderText("搜索名称、分类或编号，如 08")
        self._search.installEventFilter(self)
        layout.addWidget(self._search)

        self.points = {p.poi_id: p for p in points}
        self.choice: PoiEntry | None = None
        self.passive = False
        self._active_kind: str = ""
        self._cat_buttons: dict[str, QPushButton] = {}

        # Collect only categories actually present in matched snapshot rows.
        present_kinds: list[tuple[str, str]] = []
        seen_kinds: set[str] = set()
        matched_items: list[tuple[object, PoiEntry]] = []
        for item in snapshot.items:
            point = self.points.get(item.item_id)
            if not point:
                continue
            matched_items.append((item, point))
            kind_key = str(getattr(item, "kind", "") or point.category or "").strip()
            kind_label = str(getattr(item, "kind_label", "") or kind_key).strip()
            if kind_key and kind_key not in seen_kinds:
                seen_kinds.add(kind_key)
                present_kinds.append((kind_key, kind_label))

        if len(present_kinds) >= 2:
            cat_wrap = QWidget()
            cat_grid = QGridLayout(cat_wrap)
            cat_grid.setContentsMargins(0, 0, 0, 0)
            cat_grid.setHorizontalSpacing(4)
            cat_grid.setVerticalSpacing(4)
            cat_entries = [("", "全部"), *present_kinds]
            cols = 4
            for idx, (k_val, k_lbl) in enumerate(cat_entries):
                btn = QPushButton(k_lbl)
                btn.setProperty("role", "cat")
                btn.setCheckable(True)
                btn.setChecked(k_val == "")
                btn.setAutoDefault(False)
                btn.setDefault(False)
                btn.setFixedHeight(28)
                btn.clicked.connect(lambda _checked=False, k=k_val: self._set_category(k))
                self._cat_buttons[k_val] = btn
                cat_grid.addWidget(btn, idx // cols, idx % cols)
            layout.addWidget(cat_wrap)

        self._list_slot = QWidget()
        slot_layout = QVBoxLayout(self._list_slot)
        slot_layout.setContentsMargins(0, 0, 0, 0)
        slot_layout.setSpacing(0)

        self.rows = QListWidget()
        self.rows.setWordWrap(True)
        self.rows.setMouseTracking(True)
        self.rows.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.rows.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.rows.setUniformItemSizes(False)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._delegate = _WaypointItemDelegate(
            {
                "surface": surface,
                "border": border,
                "text": text_primary,
                "muted": text_muted,
                "accent": accent_color,
                "warning": warning_color,
                "selection_bg": sel_bg,
                "selection_fg": sel_fg,
                "selection_tint": sel_tint,
                "hover_bg": hover_bg,
                "title_font": title_font,
                "summary_font": summary_font,
                "mono_font": mono_font,
            },
            self.rows,
        )
        self.rows.setItemDelegate(self._delegate)
        self.rows.installEventFilter(self)
        slot_layout.addWidget(self.rows, 1)

        self._empty_btn = QPushButton("附近无匹配点 · 清空筛选")
        self._empty_btn.setObjectName("wpEmptyBtn")
        self._empty_btn.setAutoDefault(False)
        self._empty_btn.setDefault(False)
        self._empty_btn.clicked.connect(self._reset_filters)
        self._empty_btn.setVisible(False)
        slot_layout.addWidget(self._empty_btn, 1, Qt.AlignmentFlag.AlignTop)

        layout.addWidget(self._list_slot, 1)

        for item, point in matched_items:
            kind_key = str(getattr(item, "kind", "") or point.category or "").strip()
            kind_label = str(getattr(item, "kind_label", "") or kind_key).strip()
            dist_txt = _format_distance_m(item.distance_m)
            vertical = str(item.vertical_label or "")
            vert_part = f"   {vertical}" if vertical else ""
            label = f"{item.name}     {item.arrow}  {dist_txt}{vert_part}"
            if point.summary:
                label += "\n" + point.summary
            row = QListWidgetItem(label)
            row.setToolTip(label)
            row.setData(Qt.ItemDataRole.UserRole, point.poi_id)
            row.setData(_ROLE_KIND, kind_key)
            row.setData(_ROLE_KIND_LABEL, kind_label)
            row.setData(_ROLE_NAME, item.name)
            row.setData(_ROLE_SUMMARY, point.summary or "")
            row.setData(_ROLE_POI_ID, point.poi_id)
            row.setData(
                _ROLE_META,
                {
                    "name": item.name,
                    "arrow": item.arrow,
                    "distance_txt": dist_txt,
                    "vertical": vertical,
                    "summary": point.summary or "",
                },
            )
            self.rows.addItem(row)

        self.rows.itemClicked.connect(self._choose)
        self.rows.itemActivated.connect(self._choose)
        self._search.textChanged.connect(self._filter)

        hint_strip = QLabel("↓ 选择　Enter 导航　Esc 取消")
        hint_strip.setObjectName("wpHint")
        layout.addWidget(hint_strip)

        buttons = QHBoxLayout()
        buttons.setSpacing(6)
        for label, callback in (("仅显示实时距离", self._show_passive), ("取消  Esc", self.reject)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.clicked.connect(callback)
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self._update_count_and_empty(self.rows.count())
        self._sync_row_heights()
        self._search.setFocus()

    def _sync_row_heights(self) -> None:
        self.rows.doItemsLayout()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "rows"):
            self._sync_row_heights()

    def _set_category(self, kind_key: str) -> None:
        self._active_kind = kind_key
        for k, btn in self._cat_buttons.items():
            btn.setChecked(k == kind_key)
        self._filter(self._search.text())

    def _reset_filters(self) -> None:
        self._active_kind = ""
        for k, btn in self._cat_buttons.items():
            btn.setChecked(k == "")
        if self._search.text():
            self._search.clear()
        else:
            self._filter("")
        self._search.setFocus()

    def _row_matches_query(self, row: QListWidgetItem, query: str) -> bool:
        if not query:
            return True
        name = str(row.data(_ROLE_NAME) or "")
        poi_id = str(row.data(_ROLE_POI_ID) or "")
        kind_label = str(row.data(_ROLE_KIND_LABEL) or "")
        summary = str(row.data(_ROLE_SUMMARY) or "")
        if query.isascii() and query.isdigit():
            # Numeric queries match only name/ID number tokens, never rendered distances.
            q_num = int(query)
            tokens = re.findall(r"\d+", f"{name} {poi_id}")
            return any(tok == query or int(tok) == q_num for tok in tokens)
        haystack = f"{name} {poi_id} {kind_label} {summary}".casefold()
        return query.casefold() in haystack

    def _update_count_and_empty(self, visible_count: int) -> None:
        total = self.rows.count()
        filtered = bool(self._active_kind or self._search.text().strip())
        if filtered:
            self._count_label.setText(f"匹配 {visible_count} / {total} 项")
        else:
            self._count_label.setText(f"附近可选 {total} 项")
        is_empty = visible_count == 0
        self._empty_btn.setVisible(is_empty)
        self.rows.setVisible(not is_empty)

    def _filter(self, text: str) -> None:
        query = text.strip()
        visible_count = 0
        current = self.rows.currentItem()
        for n in range(self.rows.count()):
            row = self.rows.item(n)
            row_kind = str(row.data(_ROLE_KIND) or "")
            kind_ok = (not self._active_kind) or (row_kind == self._active_kind)
            match = kind_ok and self._row_matches_query(row, query)
            row.setHidden(not match)
            if match:
                visible_count += 1
            else:
                if row.isSelected():
                    row.setSelected(False)
                if row is current:
                    self.rows.setCurrentItem(None)
        self._update_count_and_empty(visible_count)

    def _first_visible_row(self) -> QListWidgetItem | None:
        for n in range(self.rows.count()):
            row = self.rows.item(n)
            if not row.isHidden():
                return row
        return None

    def eventFilter(self, obj: object, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress:
            key = event.key()
            if obj is self._search and key == Qt.Key.Key_Down:
                first = self._first_visible_row()
                if first is not None:
                    self.rows.setFocus()
                    self.rows.setCurrentItem(first)
                    first.setSelected(True)
                    self.rows.scrollToItem(first)
                    return True
            elif obj is self.rows and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                cur = self.rows.currentItem()
                if cur is not None and not cur.isHidden():
                    self._choose(cur)
                    return True
            elif obj is self.rows and key == Qt.Key.Key_Up:
                cur = self.rows.currentItem()
                first = self._first_visible_row()
                if cur is not None and cur is first:
                    self._search.setFocus()
                    return True
        return super().eventFilter(obj, event)

    def _choose(self, row: QListWidgetItem) -> None:
        if row.isHidden() or self.choice:
            return
        self.choice = self.points[row.data(Qt.ItemDataRole.UserRole)]
        self.accept()

    def _show_passive(self) -> None:
        self.passive = True
        self.accept()
