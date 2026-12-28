"""Always-on-top live GTA V evasion route point recorder & annotator.

Features:
- Connects to unified telemetry server (default: http://127.0.0.1:17890/api/v1/state/gta5)
- Global hotkeys that work without Alt-Tabbing out of GTA V:
    F6  capture current player position & play a confirmation beep
    F7  undo last captured point in the current route
- Live distance & relative bearing display to the selected route's reference entry
- Inline-editable label/annotation & quick preset buttons for every captured point
- Auto-saves raw captures to data/runtime/recorded_evasion_points.json on every change
- Export the selected route as a draft pending review (导出待审核草稿)

Usage:
    python games/gta5/tools/record_evasion_points.py
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

if sys.platform == "win32":
    import winsound

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.waypoint_picker import write_waypoint_coords
from games.gta5.evasion_copilot import (
    bearing_to_direction_label,
    compute_relative_bearing_deg_z_up,
)

DEFAULT_ROUTES_PATH = REPO_ROOT / "games" / "gta5" / "knowledge" / "curated_evasion_routes.json"
RUNTIME_ROUTES_PATH = REPO_ROOT / "data" / "runtime" / "curated_evasion_routes.json"
RAW_CAPTURES_PATH = REPO_ROOT / "data" / "runtime" / "recorded_evasion_points.json"
PASSIVE_TRAIL_PATH = REPO_ROOT / "data" / "runtime" / "recorded_evasion_trail.jsonl"

VK_F6 = 0x75
VK_F7 = 0x76

QUICK_LABELS = (
    "主路起点",
    "别上天桥·往下走",
    "下坡通道",
    "进入施工洞口",
    "洞内往深处走",
    "深处安全消星点",
)


def _beep(freq: int = 880, duration_ms: int = 110) -> None:
    if sys.platform != "win32":
        return

    def _play() -> None:
        try:
            winsound.Beep(freq, duration_ms)
        except RuntimeError:
            pass

    threading.Thread(target=_play, daemon=True).start()


def _compass_label(deg: float) -> str:
    dirs = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
    return dirs[int((deg + 22.5) // 45) % 8]


def _load_routes_doc() -> dict[str, Any]:
    path = RUNTIME_ROUTES_PATH if RUNTIME_ROUTES_PATH.is_file() else DEFAULT_ROUTES_PATH
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _load_raw_captures() -> dict[str, list[dict[str, Any]]]:
    if not RAW_CAPTURES_PATH.is_file():
        return {}
    try:
        raw = json.loads(RAW_CAPTURES_PATH.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict) and isinstance(raw.get("routes"), dict):
            return raw["routes"]
    except (OSError, ValueError):
        pass
    return {}


def _save_raw_captures(captures: dict[str, list[dict[str, Any]]]) -> None:
    RAW_CAPTURES_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "routes": captures,
    }
    tmp = RAW_CAPTURES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(RAW_CAPTURES_PATH)


def _fetch_state(server_url: str) -> dict[str, Any] | None:
    url = f"{server_url.rstrip('/')}/api/v1/state/gta5"
    try:
        with urllib.request.urlopen(url, timeout=0.8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _key_down(vk: int) -> bool:
    if sys.platform != "win32":
        return False
    return bool(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000)


class EvasionPointRecorderWindow(QMainWindow):
    def __init__(self, server_url: str) -> None:
        super().__init__()
        self._server_url = server_url
        self._routes_doc = _load_routes_doc()
        self._routes: list[dict[str, Any]] = list(self._routes_doc.get("routes") or [])
        self._captures: dict[str, list[dict[str, Any]]] = _load_raw_captures()
        self._last_state: dict[str, Any] | None = None
        self._prev_f6 = False
        self._prev_f7 = False
        self._updating_table = False
        self._pending_label_hint = ""
        self._last_trail_xyz: tuple[float, float, float] | None = None

        self.setWindowTitle("引路人 · 消星路线实走采集器 (F6 采点 / F7 撤销)")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.resize(620, 560)
        self._apply_style()
        self._build_ui()
        self._populate_route_combo(sort_by_distance=False)
        self._refresh_table()

        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._tick_telemetry)
        self._poll_timer.start(250)

        self._hk_timer = QTimer(self)
        self._hk_timer.timeout.connect(self._tick_hotkeys)
        self._hk_timer.start(40)

        self._tick_telemetry()

    def _apply_style(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget {
                background-color: #11161d;
                color: #e8eef5;
                font-family: 'Microsoft YaHei UI';
                font-size: 9.5pt;
            }
            QComboBox, QLineEdit, QTableWidget {
                background-color: #1a222c;
                border: 1px solid #303d4d;
                border-radius: 4px;
                padding: 4px 8px;
                color: #e8eef5;
            }
            QComboBox:focus, QLineEdit:focus {
                border-color: #5eb85c;
            }
            QHeaderView::section {
                background-color: #202a36;
                color: #b7c6d8;
                border: none;
                border-bottom: 1px solid #303d4d;
                padding: 4px 6px;
                font-weight: 600;
            }
            QPushButton {
                background-color: #222d3a;
                border: 1px solid #364557;
                border-radius: 4px;
                padding: 6px 10px;
                color: #e8eef5;
            }
            QPushButton:hover {
                border-color: #5eb85c;
                background-color: #273545;
            }
            QPushButton#captureBtn {
                background-color: #2d6a36;
                border: 1px solid #5eb85c;
                font-weight: 700;
                font-size: 10.5pt;
                padding: 9px 14px;
            }
            QPushButton#captureBtn:hover {
                background-color: #368041;
            }
            QPushButton#applyBtn {
                background-color: #1f4f7a;
                border: 1px solid #4c9be0;
                font-weight: 600;
                padding: 7px 14px;
            }
            QPushButton#applyBtn:hover {
                background-color: #286399;
            }
            QPushButton[role="preset"] {
                padding: 3px 8px;
                font-size: 8.5pt;
                background-color: #1c2530;
            }
            QLabel#telemetryBox {
                background-color: #161e27;
                border: 1px solid #2b3746;
                border-radius: 4px;
                padding: 8px 10px;
                font-family: 'Cascadia Mono', 'Consolas', monospace;
                font-size: 9pt;
            }
            QLabel#navBox {
                background-color: #19241b;
                border: 1px solid #355939;
                border-radius: 4px;
                padding: 7px 10px;
                color: #b7f0b5;
                font-weight: 600;
            }
            QLabel#statusBarLbl {
                color: #f0cf7b;
                font-size: 9pt;
            }
        """)

    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Route selector row
        top = QHBoxLayout()
        top.addWidget(QLabel("目标点位："))
        self._route_combo = QComboBox()
        self._route_combo.currentIndexChanged.connect(self._on_route_changed)
        top.addWidget(self._route_combo, 1)

        sort_btn = QPushButton("↻ 按距离重排")
        sort_btn.clicked.connect(lambda: self._populate_route_combo(sort_by_distance=True))
        top.addWidget(sort_btn)

        wp_btn = QPushButton("打紫点")
        wp_btn.clicked.connect(self._send_waypoint)
        top.addWidget(wp_btn)
        root.addLayout(top)

        # Telemetry & live guidance
        self._telemetry_lbl = QLabel("正在连接遥测服务 http://127.0.0.1:17890 …")
        self._telemetry_lbl.setObjectName("telemetryBox")
        root.addWidget(self._telemetry_lbl)

        self._nav_lbl = QLabel("参考入口方位：等待遥测数据…")
        self._nav_lbl.setObjectName("navBox")
        root.addWidget(self._nav_lbl)

        # Annotation input & preset buttons
        label_row = QHBoxLayout()
        label_row.addWidget(QLabel("下一个点标注："))
        self._label_edit = QLineEdit()
        self._label_edit.setPlaceholderText("可留空直接按 F6 边开边采，停下后再双击表格改名")
        label_row.addWidget(self._label_edit, 1)
        root.addLayout(label_row)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(4)
        for text in QUICK_LABELS:
            btn = QPushButton(text)
            btn.setProperty("role", "preset")
            btn.clicked.connect(lambda _c=False, t=text: self._label_edit.setText(t))
            preset_row.addWidget(btn)
        preset_row.addStretch(1)
        root.addLayout(preset_row)

        # Main capture button row
        cap_row = QHBoxLayout()
        cap_btn = QPushButton("📍 采集当前位置 (全局热键 F6，无需切出游戏)")
        cap_btn.setObjectName("captureBtn")
        cap_btn.clicked.connect(self.capture_point)
        cap_row.addWidget(cap_btn, 1)

        undo_btn = QPushButton("撤销 (F7)")
        undo_btn.clicked.connect(self.undo_point)
        cap_row.addWidget(undo_btn)
        root.addLayout(cap_row)

        # Captured points table
        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(["#", "标注（双击可改）", "X, Y, Z", "室内ID", "区域", "距上一点"])
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self._table.itemChanged.connect(self._on_table_item_changed)
        root.addWidget(self._table, 1)

        # Bottom actions
        bottom = QHBoxLayout()
        del_btn = QPushButton("删除选中行")
        del_btn.clicked.connect(self.delete_selected)
        bottom.addWidget(del_btn)

        clear_btn = QPushButton("清空本路线")
        clear_btn.clicked.connect(self.clear_current_route)
        bottom.addWidget(clear_btn)

        bottom.addStretch(1)

        apply_btn = QPushButton("导出待审核草稿")
        apply_btn.setObjectName("applyBtn")
        apply_btn.clicked.connect(self.apply_to_curated_routes)
        bottom.addWidget(apply_btn)
        root.addLayout(bottom)

        self._status_lbl = QLabel(f"原始记录自动保存至：{RAW_CAPTURES_PATH}")
        self._status_lbl.setObjectName("statusBarLbl")
        self._status_lbl.setWordWrap(True)
        root.addWidget(self._status_lbl)

    def _current_route(self) -> dict[str, Any] | None:
        rid = self._route_combo.currentData()
        if not rid:
            return None
        return next((r for r in self._routes if r.get("route_id") == rid), None)

    def _populate_route_combo(self, *, sort_by_distance: bool) -> None:
        prev_id = self._route_combo.currentData()
        px = py = None
        if self._last_state:
            pos = (self._last_state.get("pose") or {}).get("position") or {}
            px, py = pos.get("x"), pos.get("y")

        items = list(self._routes)
        if sort_by_distance and isinstance(px, (int, float)) and isinstance(py, (int, float)):
            items.sort(
                key=lambda r: math.hypot(r["stages"][0]["x"] - px, r["stages"][0]["y"] - py)
            )
            self._routes = items

        self._route_combo.blockSignals(True)
        self._route_combo.clear()
        for r in self._routes:
            rid = r["route_id"]
            cnt = len(self._captures.get(rid) or [])
            suffix = f" [已采 {cnt} 点]" if cnt else f" (现有 {len(r['stages'])} 段)"
            if isinstance(px, (int, float)) and isinstance(py, (int, float)):
                s0 = r["stages"][0]
                dist = math.hypot(s0["x"] - px, s0["y"] - py)
                text = f"{dist:6.0f}m | {r['display_name']}{suffix}"
            else:
                text = f"{r['display_name']}{suffix}"
            self._route_combo.addItem(text, rid)
        if prev_id:
            idx = self._route_combo.findData(prev_id)
            if idx >= 0:
                self._route_combo.setCurrentIndex(idx)
        self._route_combo.blockSignals(False)

    def _on_route_changed(self) -> None:
        self._refresh_table()
        self._update_nav_label()

    def _tick_hotkeys(self) -> None:
        f6 = _key_down(VK_F6)
        f7 = _key_down(VK_F7)
        if f6 and not self._prev_f6:
            self.capture_point()
        if f7 and not self._prev_f7:
            self.undo_point()
        self._prev_f6 = f6
        self._prev_f7 = f7

    def _tick_telemetry(self) -> None:
        st = _fetch_state(self._server_url)
        if not st:
            self._telemetry_lbl.setText("⚠ 遥测未连接（等待 http://127.0.0.1:17890）")
            return
        self._last_state = st
        pos = (st.get("pose") or {}).get("position") or {}
        hdg = (st.get("pose") or {}).get("heading_yaw_deg") or 0.0
        reg = st.get("region") or {}
        ext = st.get("extensions") or {}
        ses = st.get("session") or {}
        px, py, pz = pos.get("x"), pos.get("y"), pos.get("z")
        if not all(isinstance(v, (int, float)) for v in (px, py, pz)):
            self._telemetry_lbl.setText("⚠ 当前帧无坐标")
            return
        mode_txt = f"任务({ext.get('mission_script')})" if ses.get("mode") == "mission" else "自由探索"
        self._telemetry_lbl.setText(
            f"X={px:8.2f}  Y={py:8.2f}  Z={pz:6.2f}  朝向={hdg:5.1f}°({_compass_label(hdg)})\n"
            f"区域={reg.get('zone_name') or '-'}/{reg.get('sub_zone') or '-'}  "
            f"室内ID={ext.get('interior_id')}  载具={ext.get('vehicle_model') or '步行'}  状态={mode_txt}"
        )
        self._append_passive_trail(px, py, pz, float(hdg), reg, ext)
        self._update_nav_label()

    def _append_passive_trail(
        self,
        px: float,
        py: float,
        pz: float,
        hdg: float,
        reg: dict[str, Any],
        ext: dict[str, Any],
    ) -> None:
        if self._last_trail_xyz is not None:
            lx, ly, lz = self._last_trail_xyz
            if math.hypot(px - lx, py - ly) < 8.0 and abs(pz - lz) < 2.0:
                return
        self._last_trail_xyz = (px, py, pz)
        r = self._current_route()
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "route_id": r["route_id"] if r else "",
            "x": round(px, 2),
            "y": round(py, 2),
            "z": round(pz, 2),
            "heading": round(hdg, 1),
            "interior_id": int(ext.get("interior_id") or 0),
            "zone_name": str(reg.get("zone_name") or ""),
            "sub_zone": str(reg.get("sub_zone") or ""),
            "vehicle": str(ext.get("vehicle_model") or ""),
        }
        try:
            PASSIVE_TRAIL_PATH.parent.mkdir(parents=True, exist_ok=True)
            with PASSIVE_TRAIL_PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _update_nav_label(self) -> None:
        r = self._current_route()
        st = self._last_state
        if not r or not st:
            return
        pos = (st.get("pose") or {}).get("position") or {}
        hdg = (st.get("pose") or {}).get("heading_yaw_deg") or 0.0
        px, py, pz = pos.get("x"), pos.get("y"), pos.get("z")
        if not all(isinstance(v, (int, float)) for v in (px, py, pz)):
            return
        s0 = r["stages"][0]
        dx, dy, dz = s0["x"] - px, s0["y"] - py, s0["z"] - pz
        dist = math.hypot(dx, dy)
        compass = (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0
        rel = compute_relative_bearing_deg_z_up(px, py, hdg, s0["x"], s0["y"])
        rel_lbl = bearing_to_direction_label(rel)
        self._nav_lbl.setText(
            f"参考入口：{s0['label']} → {rel_lbl}（{_compass_label(compass)}）  "
            f"距离 {dist:.1f} m  高度差 {dz:+.1f} m"
        )

    def _set_status(self, msg: str) -> None:
        self._status_lbl.setText(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")

    def _refresh_table(self) -> None:
        r = self._current_route()
        rid = r["route_id"] if r else ""
        pts = self._captures.get(rid) or []
        self._updating_table = True
        self._table.setRowCount(len(pts))
        prev_xy: tuple[float, float] | None = None
        for idx, pt in enumerate(pts):
            step_dist = "-"
            if prev_xy is not None:
                step_dist = f"{math.hypot(pt['x'] - prev_xy[0], pt['y'] - prev_xy[1]):.1f} m"
            prev_xy = (pt["x"], pt["y"])

            vals = [
                str(idx + 1),
                pt.get("label") or f"点 {idx + 1}",
                f"{pt['x']:.2f}, {pt['y']:.2f}, {pt['z']:.2f}",
                str(pt.get("interior_id", 0)),
                f"{pt.get('zone_name', '')}/{pt.get('sub_zone', '')}",
                step_dist,
            ]
            for col, val in enumerate(vals):
                item = QTableWidgetItem(val)
                if col != 1:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if col == 0:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if col == 3 and pt.get("interior_id", 0) != 0:
                    item.setForeground(QColor("#7ee787"))
                self._table.setItem(idx, col, item)
        self._updating_table = False
        if pts:
            self._table.scrollToBottom()

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_table or item.column() != 1:
            return
        r = self._current_route()
        if not r:
            return
        pts = self._captures.get(r["route_id"]) or []
        row = item.row()
        if 0 <= row < len(pts):
            pts[row]["label"] = item.text().strip() or f"点 {row + 1}"
            _save_raw_captures(self._captures)
            self._set_status(f"已更新第 {row + 1} 个点标注：{pts[row]['label']}")

    def capture_point(self) -> None:
        r = self._current_route()
        if not r:
            return
        st = _fetch_state(self._server_url) or self._last_state
        if not st:
            _beep(320, 200)
            self._set_status("采点失败：无法读取遥测！")
            return
        pos = (st.get("pose") or {}).get("position") or {}
        if not all(isinstance(pos.get(k), (int, float)) for k in ("x", "y", "z")):
            _beep(320, 200)
            self._set_status("采点失败：当前帧没有坐标！")
            return

        rid = r["route_id"]
        pts = self._captures.setdefault(rid, [])
        custom = self._label_edit.text().strip()
        label = custom if custom else f"点 {len(pts) + 1}"
        reg = st.get("region") or {}
        ext = st.get("extensions") or {}

        entry = {
            "label": label,
            "x": round(float(pos["x"]), 2),
            "y": round(float(pos["y"]), 2),
            "z": round(float(pos["z"]), 2),
            "heading": round(float((st.get("pose") or {}).get("heading_yaw_deg") or 0.0), 1),
            "interior_id": int(ext.get("interior_id") or 0),
            "zone_name": str(reg.get("zone_name") or ""),
            "sub_zone": str(reg.get("sub_zone") or ""),
            "vehicle": str(ext.get("vehicle_model") or ""),
            "captured_at": datetime.now().strftime("%H:%M:%S"),
        }
        pts.append(entry)
        _save_raw_captures(self._captures)
        self._label_edit.clear()
        self._populate_route_combo(sort_by_distance=False)
        self._refresh_table()
        _beep(1046, 95)
        self._set_status(
            f"已采集 #{len(pts)}「{label}」@ ({entry['x']:.2f}, {entry['y']:.2f}, {entry['z']:.2f})  室内ID={entry['interior_id']}"
        )

    def undo_point(self) -> None:
        r = self._current_route()
        if not r:
            return
        pts = self._captures.get(r["route_id"]) or []
        if not pts:
            self._set_status("当前路线还没有可撤销的点。")
            return
        removed = pts.pop()
        _save_raw_captures(self._captures)
        self._populate_route_combo(sort_by_distance=False)
        self._refresh_table()
        _beep(520, 90)
        self._set_status(f"已撤销：{removed['label']} ({removed['x']:.2f}, {removed['y']:.2f}, {removed['z']:.2f})")

    def delete_selected(self) -> None:
        r = self._current_route()
        if not r:
            return
        row = self._table.currentRow()
        pts = self._captures.get(r["route_id"]) or []
        if 0 <= row < len(pts):
            removed = pts.pop(row)
            _save_raw_captures(self._captures)
            self._populate_route_combo(sort_by_distance=False)
            self._refresh_table()
            self._set_status(f"已删除第 {row + 1} 行：{removed['label']}")

    def clear_current_route(self) -> None:
        r = self._current_route()
        if not r:
            return
        pts = self._captures.get(r["route_id"]) or []
        if not pts:
            return
        ans = QMessageBox.question(
            self,
            "确认清空",
            f"确定清空「{r['display_name']}」已采集的 {len(pts)} 个点吗？",
        )
        if ans == QMessageBox.StandardButton.Yes:
            self._captures[r["route_id"]] = []
            _save_raw_captures(self._captures)
            self._populate_route_combo(sort_by_distance=False)
            self._refresh_table()
            self._set_status(f"已清空「{r['display_name']}」的采集记录。")

    def _send_waypoint(self) -> None:
        r = self._current_route()
        st = self._last_state
        if not r or not st:
            return
        ext = st.get("extensions") or {}
        ses = st.get("session") or {}
        session = ext.get("waypoint_session")
        if not session:
            self._set_status("无法打紫点：没有 waypoint_session。")
            return
        s0 = r["stages"][0]
        allow_mission = ses.get("mode") == "mission"
        tok = write_waypoint_coords(session, s0["x"], s0["y"], allow_mission=allow_mission)
        time.sleep(0.5)
        st2 = _fetch_state(self._server_url) or {}
        receipt = ((st2.get("extensions") or {}).get("waypoint_receipt")) or ""
        if receipt == f"sent:{tok}":
            self._set_status(f"已在游戏地图打紫点：{s0['label']}")
        elif receipt == f"rejected:{tok}":
            self._set_status("紫点被 Mod 拒绝（可能当前仍在任务中；退出任务回到自由探索即可打点）。")
        else:
            self._set_status(f"已发送紫点请求，当前回执：{receipt or '等待中'}")

    def apply_to_curated_routes(self) -> None:
        r = self._current_route()
        if not r:
            return
        rid = r["route_id"]
        pts = self._captures.get(rid) or []
        if not pts:
            self._set_status("当前路线还没有采集点，请先按 F6 采点！")
            return

        doc = _load_routes_doc()
        target_route = next((it for it in doc.get("routes", []) if it.get("route_id") == rid), None)
        if not target_route:
            self._set_status(f"未在配置中找到 route_id={rid}")
            return

        draft = {"schema_version": "1.0", "status": "capture_draft_requires_review", "route_id": rid,
                 "points": pts, "canonical_stage_ids": [st["id"] for st in target_route["stages"]]}
        draft_path = RUNTIME_ROUTES_PATH.parent / "evasion_drafts" / f"{rid}.json"
        draft_path.parent.mkdir(parents=True, exist_ok=True)
        draft_path.write_text(json.dumps(draft, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self._set_status(f"已导出采集草稿 -> {draft_path}；正式阶段、门控、GPS、语音元数据保持不变。")


def merge_stage_coordinates(route: dict[str, Any], points: list[dict[str, Any]]) -> dict[str, Any]:
    """Return a reviewed stable-ID coordinate merge; never infer stage IDs by order."""
    import copy
    result = copy.deepcopy(route)
    stages = {stage["id"]: stage for stage in result["stages"]}
    seen = set()
    for point in points:
        key = point.get("stage_id")
        if key not in stages or key in seen:
            raise ValueError("Every captured coordinate must name one existing, unique stage_id")
        seen.add(key)
        for axis in ("x", "y", "z"):
            value = point.get(axis)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError("Coordinates must be finite numbers")
            stages[key][axis] = value
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="GTA V 消星路线实走采集器")
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="统一遥测服务地址")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    win = EvasionPointRecorderWindow(args.server)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
