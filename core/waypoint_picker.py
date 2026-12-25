"""Explicit, one-shot navigation to a static point selected in the HUD."""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import time
from uuid import uuid4

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QPushButton, QVBoxLayout

from core.poi_matcher import CollectibleNavSnapshot, PoiEntry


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
    destination = Path(tempfile.gettempdir()) / f"sgg-waypoint-{session}.json"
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


class WaypointPicker(QDialog):
    """Freeze row order while the player is choosing a destination."""

    def __init__(self, snapshot: CollectibleNavSnapshot, points: list[PoiEntry], note: str, accent: str):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("引路人 · 选择导航点")
        self.setStyleSheet(f"""
            QDialog {{ background:#14191f; }}
            QWidget {{ color:#f1f5f9; font:10pt 'Microsoft YaHei UI'; }}
            QLineEdit, QListWidget, QPushButton {{ background:#202830; border:1px solid #38434e; padding:6px; }}
            QListWidget::item {{ padding:8px; border-bottom:1px solid #303b46; }}
            QListWidget::item:hover, QListWidget::item:selected {{ background:#344554; border-left:3px solid {accent}; }}
            QPushButton:hover {{ border-color:{accent}; }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        title = QLabel("点击点位，替换游戏地图上的导航终点")
        title.setStyleSheet("font-size:12pt; font-weight:600")
        layout.addWidget(title)
        if note:
            info = QLabel(note)
            info.setWordWrap(True)
            info.setTextFormat(Qt.TextFormat.PlainText)
            info.setStyleSheet("color:#eec784")
            layout.addWidget(info)
        search = QLineEdit()
        search.setPlaceholderText("搜索名称或编号，如 08")
        layout.addWidget(search)
        self.rows = QListWidget()
        self.rows.setWordWrap(True)
        self.rows.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.rows.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.rows)
        self.points = {p.poi_id: p for p in points}
        self.choice: PoiEntry | None = None
        self.passive = False
        for item in snapshot.items:
            point = self.points.get(item.item_id)
            if not point:
                continue
            label = f"{item.name}     {item.arrow}  {item.distance_m:.1f} m   {item.vertical_label or ''}"
            if point.summary:
                label += "\n" + point.summary
            row = QListWidgetItem(label)
            row.setToolTip(label)
            row.setData(Qt.ItemDataRole.UserRole, point.poi_id)
            self.rows.addItem(row)
        self.rows.itemClicked.connect(self._choose)
        self.rows.itemActivated.connect(self._choose)
        search.textChanged.connect(self._filter)
        buttons = QHBoxLayout()
        for label, callback in (("仅显示实时距离", self._show_passive), ("取消  Esc", self.reject)):
            button = QPushButton(label)
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            buttons.addWidget(button)
        layout.addLayout(buttons)

    def _filter(self, text: str) -> None:
        for n in range(self.rows.count()):
            row = self.rows.item(n)
            row.setHidden(text.strip().casefold() not in row.text().casefold())

    def _choose(self, row: QListWidgetItem) -> None:
        if row.isHidden() or self.choice:
            return
        self.choice = self.points[row.data(Qt.ItemDataRole.UserRole)]
        self.accept()

    def _show_passive(self) -> None:
        self.passive = True
        self.accept()
