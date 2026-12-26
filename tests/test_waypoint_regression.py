"""Desktop auto-switch -> physical keypad -> picker -> confirmed 3D navigation."""
import ctypes
from ctypes import wintypes as wt
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QLineEdit

from core.hotkeys import HotkeyBindings, Win32HotkeyManager, WM_INPUT, parse_hotkey
from core.hud_overlay import HudAppController
from core.models import Vec3
from core.poi_matcher import CollectibleNavItem, CollectibleNavSnapshot, PoiEntry
from core.waypoint_picker import WaypointPicker
from games.gta5.adapter import Gta5Adapter


@unittest.skipUnless(os.name == "nt", "Windows raw keyboard messages")
class PhysicalKeypadTests(unittest.TestCase):
    def test_short_numlock_off_taps_dispatch_once_without_polling(self):
        actions = []
        user32 = Mock()
        user32.RegisterRawInputDevices.return_value = True
        user32.RegisterHotKey.return_value = True
        user32.GetAsyncKeyState.return_value = 0
        with patch("core.hotkeys.ctypes.windll.user32", user32):
            manager = Win32HotkeyManager(actions.append, hwnd=123)
            status = manager.reload(HotkeyBindings(toggle_collectibles="Num 2"),
                                    {"toggle_collectibles": "Alt+H"})
            self.assertEqual(status["toggle_collectibles"], "raw_input")
            self.assertTrue(manager.has_fallback_bindings)
            self.assertIn("toggle_collectibles", manager._registered_ids.values())
            # WM_INPUT arrives while another app has focus; both edges occur before a poll.
            message = wt.MSG()
            message.message = WM_INPUT
            message.lParam = 42

            def raw(scan, flags, vk):
                keyboard = Mock(scan_code=scan, flags=flags, vk=vk)
                with patch("core.hotkeys._read_raw_keyboard", return_value=keyboard):
                    manager.nativeEventFilter(b"windows_generic_MSG", ctypes.addressof(message))

            for vk in (parse_hotkey("Down")[1], parse_hotkey("Num 2")[1]):
                raw(0x50, 0, vk)  # same physical key, NumLock off / on
                raw(0x50, 0, vk)  # autorepeat must not toggle the picker closed
                raw(0x50, 1, vk)
            self.assertEqual(actions, ["toggle_collectibles"] * 2)
            raw(0x50, 2, parse_hotkey("Down")[1])  # dedicated arrow uses E0
            raw(0x03, 0, ord("2"))  # number row is a different key
            self.assertEqual(len(actions), 2)
            manager.unregister_all()
            self.assertFalse(manager._raw_registered)
            self.assertFalse(manager.has_fallback_bindings)

    def test_raw_failure_keeps_register_hotkey_conflict_fallback(self):
        user32 = Mock()
        user32.RegisterRawInputDevices.return_value = False
        user32.RegisterHotKey.return_value = False
        with patch("core.hotkeys.ctypes.windll.user32", user32):
            manager = Win32HotkeyManager(Mock(), hwnd=123)
            manager.disabled_actions.add("voice_assistant")
            status = manager.reload(HotkeyBindings(toggle_collectibles="Num 2"),
                                    {"toggle_collectibles": "Alt+H", "voice_assistant": "Num 1"})
            self.assertIn("fallback_polling", status["toggle_collectibles"])
            self.assertEqual(status["voice_assistant"], "disabled")
            self.assertNotIn("voice_assistant", manager._fallback_bindings)
            pressed = {parse_hotkey("Alt+H")}
            self.assertEqual(manager.poll_fallback_hotkeys(lambda m, v: (m, v) in pressed),
                             ["toggle_collectibles"])
            self.assertEqual(manager.poll_fallback_hotkeys(lambda m, v: (m, v) in pressed), [])
            manager.unregister_all()


class DesktopWaypointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for stub in (
            patch.object(HudAppController, "_setup_tray"),
            patch("core.hud_overlay._restore_game_focus"),
            patch("core.waypoint_picker.tempfile.gettempdir", return_value=folder.name),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.controller = HudAppController(self.app, "http://127.0.0.1:1", auto_switch=True,
            always_on=True, include_in_capture=True, hotkeys_path=self.folder / "hotkeys.json")
        self.addCleanup(self.controller.shutdown)
        self.adapter = Gta5Adapter()
        self.session = "a" * 32
        self.raw = dict(source_session=self.session, waypoint_ready=True, is_mission_active=False,
            location=dict(x=-0.28, y=-1732.69, z=50, heading=45, zone_code="DAVIS"),
            collected_item_ids=[])

    def frame(self, **updates):
        return self.adapter.transform(dict(self.raw, **updates)).model_dump(mode="json")

    def open_picker(self):
        self.controller._emit_hotkey_action("toggle_collectibles")
        self.app.processEvents()
        picker = self.controller._waypoint_picker
        self.assertIsNotNone(picker)
        self.assertFalse(picker.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        picker.findChild(QLineEdit).setText("信件碎片 08")
        row = next(picker.rows.item(i) for i in range(picker.rows.count())
                   if not picker.rows.item(i).isHidden())
        return picker, row

    def click(self, picker, row):
        QTest.mouseClick(picker.rows.viewport(), Qt.MouseButton.LeftButton,
                        pos=picker.rows.visualItemRect(row).center())

    def test_auto_switch_click_receipt_live_3d_and_pickup(self):
        c = self.controller
        c.select_game("slime_rancher2", preview=True)
        c._on_telemetry(self.frame())
        self.assertEqual(c._bindings.toggle_collectibles, "Num 2")
        picker, row = self.open_picker()
        point = picker.points[row.data(Qt.ItemDataRole.UserRole)]
        self.click(picker, row)
        self.assertIsNone(c._waypoint_picker)
        files = list(self.folder.glob("sgg-waypoint-*.json"))
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual((payload["session"], payload["x"], payload["y"]),
                         (self.session, round(point.position.x, 3), round(point.position.y, 3)))
        self.assertTrue(payload["explicit_request"])
        self.assertFalse(list(self.folder.glob("*.tmp")))
        self.assertIsNone(c._selected_waypoint)  # only the game can confirm a write
        c._waypoint_reply("sent:" + payload["id"], session="b" * 32)
        self.assertIsNotNone(c._pending_waypoint)
        # The native minimap waypoint has no useful height. The chosen POI does.
        receipt = dict(waypoint_receipt="sent:" + payload["id"],
                       waypoint=dict(x=point.position.x, y=point.position.y, z=0))
        c._on_telemetry(self.frame(**receipt))
        self.assertIsNone(c._pending_waypoint)
        nav = c.hud._objective_nav
        self.assertEqual(nav["label"], point.name)
        self.assertAlmostEqual(nav["distance_m"], round(math.dist(
            (-0.28, -1732.69, 50), (point.position.x, point.position.y, point.position.z)), 1))
        self.assertTrue(nav["vertical"])
        before = nav["bearing_deg"]
        location = dict(self.raw["location"], z=point.position.z, heading=135)
        c._on_telemetry(self.frame(location=location, **receipt))
        self.assertNotEqual(c.hud._objective_nav["bearing_deg"], before)
        self.assertFalse(c.hud._objective_nav["vertical"])
        c._standby()
        self.assertFalse(c.hud._compass.isHidden())
        with patch.object(c, "_waypoint_message", wraps=c._waypoint_message) as message:
            picked = self.frame(location=location, collected_item_ids=[point.poi_id], **receipt)
            c._on_telemetry(picked)
            c._on_telemetry(picked)
            message.assert_called_once()
            self.assertIn("已完成收集", message.call_args.args[0])
        self.assertIsNone(c.hud._objective_nav)
        self.assertNotIn(point.poi_id, {i.item_id for i in c._compute_collectibles_snapshot().items})
        self.assertEqual(len(list(self.folder.glob("sgg-waypoint-*.json"))), 1)
        picked["extensions"]["hud_objective_nav"] = dict(
            label="避险目标", bearing_deg=12, distance_m=30, tone="danger")
        c._on_telemetry(picked)
        self.assertEqual(c.hud._objective_nav["label"], "避险目标")

    def test_selected_navigation_yields_to_danger_and_clears_on_context_changes(self):
        c = self.controller
        for context in ("map_changed", "mission", "session", "game", "offline_game"):
            with self.subTest(context=context):
                c._on_telemetry(self.frame())
                picker, row = self.open_picker()
                point = picker.points[row.data(Qt.ItemDataRole.UserRole)]
                self.click(picker, row)
                token = c._pending_waypoint[0]
                c._on_telemetry(self.frame(waypoint_receipt="sent:" + token))
                danger = dict(label="避险目标", bearing_deg=12, distance_m=30, tone="danger")
                danger_frame = self.frame(waypoint_receipt="sent:" + token)
                danger_frame["extensions"]["hud_objective_nav"] = danger
                c._on_telemetry(danger_frame)
                self.assertEqual(c.hud._objective_nav["label"], "避险目标")
                c._on_telemetry(self.frame())
                self.assertEqual(c.hud._objective_nav["label"], point.name)
                if context == "map_changed":
                    c._on_telemetry(self.frame(waypoint=dict(x=1000, y=1000)))
                    self.assertEqual(c.hud._objective_nav["label"], "地图导航路点")
                elif context == "mission":
                    c._on_telemetry(self.frame(is_mission_active=True, active_mission_script="prologue1"))
                elif context == "session":
                    c._on_telemetry(self.frame(source_session="b" * 32))
                elif context == "game":
                    c.select_game("bannerlord2", preview=True)
                else:
                    c.select_game("bannerlord2", preview=False)
                self.assertIsNone(c._selected_waypoint)

    def test_aliases_survive_voice_settings_and_manual_game_selection(self):
        c = self.controller
        aliases = c._games_catalog["gta5"]["manifest"]["hud"]["hotkey_aliases"]
        with patch.object(c.hotkey_mgr, "reload", return_value={}) as reload:
            c._on_telemetry(self.frame())
            self.assertEqual(reload.call_args.args[1], aliases)
            c.set_voice_enabled(False)
            self.assertEqual(reload.call_args.args[1], aliases)
            c.set_voice_enabled(True)
            self.assertEqual(reload.call_args.args[1], aliases)
            dialog = Mock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_bindings.return_value = HotkeyBindings(toggle_collectibles="Num 3")
            with patch("core.hud_overlay.HotkeySettingsDialog", return_value=dialog):
                c._open_hotkey_settings()
            self.assertEqual(reload.call_args.args[1], aliases)
            c.select_game("bannerlord2", preview=False)
            self.assertIsNone(reload.call_args.args[1])
            c.select_game("gta5", preview=False)
            self.assertEqual(c._bindings.toggle_collectibles, "Num 3")
            self.assertEqual(reload.call_args.args[1], aliases)

    def test_selection_invalidated_by_session_pickup_or_mission(self):
        c = self.controller
        for change in (dict(source_session="b" * 32), dict(collected_item_ids=["letter_scrap_08"]),
                       dict(is_mission_active=True, active_mission_script="prologue1")):
            with self.subTest(change=change):
                c._on_telemetry(self.frame())
                picker, row = self.open_picker()
                c._on_telemetry(self.frame(**change))
                self.click(picker, row)
                self.assertFalse(list(self.folder.glob("sgg-waypoint-*.json")))
                self.assertIsNone(c._pending_waypoint)

    def _build_mixed_picker(self):
        points = [
            PoiEntry(poi_id="letter_scrap_08", name="信件碎片 08", category="letter_scrap", zone_id="DAVIS", position=Vec3(x=1, y=2, z=3), summary="垃圾箱旁"),
            PoiEntry(poi_id="stunt_jump_08", name="特技飞跃 08", category="stunt_jump", zone_id="DAVIS", position=Vec3(x=4, y=5, z=6), summary="坡道"),
            PoiEntry(poi_id="letter_scrap_12", name="信件碎片 12", category="letter_scrap", zone_id="DAVIS", position=Vec3(x=7, y=8, z=9), summary="屋顶"),
        ]
        items = [
            CollectibleNavItem(item_id="letter_scrap_08", name="信件碎片 08", kind="letter_scrap", kind_label="信件", distance_m=15.0, direction_label="前方", arrow="↑"),
            CollectibleNavItem(item_id="stunt_jump_08", name="特技飞跃 08", kind="stunt_jump", kind_label="跳跃", distance_m=22.5, direction_label="右侧", arrow="→"),
            CollectibleNavItem(item_id="letter_scrap_12", name="信件碎片 12", kind="letter_scrap", kind_label="信件", distance_m=108.2, direction_label="后方", arrow="↓"),
        ]
        snap = CollectibleNavSnapshot(zone_id="DAVIS", zone_display_name="戴维斯", items=items, counters=[], total_remaining=3, zone_complete=False)
        return WaypointPicker(snap, points, "未核验提示", "#5EB85C")

    def test_picker_category_filter_digit_guard_empty_and_zero_write_paths(self):
        picker = self._build_mixed_picker()
        self.addCleanup(picker.close)
        picker.show()
        self.app.processEvents()
        # Only actual categories present in snapshot + "全部"
        self.assertEqual(set(picker._cat_buttons.keys()), {"", "letter_scrap", "stunt_jump"})
        self.assertEqual(picker._count_label.text(), "附近可选 3 项")
        self.assertFalse(picker._empty_btn.isVisible())

        # Numeric query "08" matches IDs/names 08, NOT distance "108.2 m" on letter_scrap_12
        picker._search.setText("08")
        visible = [picker.rows.item(i).data(Qt.ItemDataRole.UserRole) for i in range(picker.rows.count()) if not picker.rows.item(i).isHidden()]
        self.assertEqual(visible, ["letter_scrap_08", "stunt_jump_08"])
        self.assertEqual(picker._count_label.text(), "匹配 2 / 3 项")

        # Select letter_scrap_08 then filter to stunt_jump -> hidden selection cleared
        picker.rows.setCurrentRow(0)
        picker.rows.item(0).setSelected(True)
        picker._cat_buttons["stunt_jump"].click()
        self.assertFalse(picker.rows.item(0).isSelected())
        self.assertIsNone(picker.rows.currentItem())
        visible = [picker.rows.item(i).data(Qt.ItemDataRole.UserRole) for i in range(picker.rows.count()) if not picker.rows.item(i).isHidden()]
        self.assertEqual(visible, ["stunt_jump_08"])

        # Zero results -> empty button shown, clicking resets both search and category
        picker._search.setText("99")
        self.assertTrue(picker._empty_btn.isVisible())
        self.assertFalse(picker.rows.isVisible())
        picker._empty_btn.click()
        self.assertEqual(picker._search.text(), "")
        self.assertEqual(picker._active_kind, "")
        self.assertEqual(picker._count_label.text(), "附近可选 3 项")
        self.assertTrue(picker.rows.isVisible())
        self.assertIsNone(picker.choice)
        self.assertFalse(list(self.folder.glob("sgg-waypoint-*.json")))

    def test_picker_keyboard_down_enter_esc_and_passive(self):
        c = self.controller
        c._on_telemetry(self.frame())
        # Esc cancels with zero write
        c._emit_hotkey_action("toggle_collectibles")
        self.app.processEvents()
        picker = c._waypoint_picker
        picker.show()
        self.app.processEvents()
        QTest.keyClick(picker, Qt.Key.Key_Escape)
        self.app.processEvents()
        self.assertIsNone(c._waypoint_picker)
        self.assertFalse(list(self.folder.glob("sgg-waypoint-*.json")))

        # Passive button shows collectibles HUD with zero write
        c._emit_hotkey_action("toggle_collectibles")
        self.app.processEvents()
        picker = c._waypoint_picker
        picker._show_passive()
        self.app.processEvents()
        self.assertTrue(picker.passive)
        self.assertIsNone(picker.choice)
        self.assertFalse(list(self.folder.glob("sgg-waypoint-*.json")))
        self.assertTrue(c.collectibles_hud.isVisible())
        c.collectibles_hud.hide()

        # Search -> Down -> Enter chooses first visible match and writes exactly once
        c._emit_hotkey_action("toggle_collectibles")
        self.app.processEvents()
        picker = c._waypoint_picker
        picker.show()
        self.app.processEvents()
        picker._search.setText("信件碎片 08")
        QTest.keyClick(picker._search, Qt.Key.Key_Down)
        self.app.processEvents()
        self.assertIsNotNone(picker.rows.currentItem())
        self.assertFalse(picker.rows.currentItem().isHidden())
        QTest.keyClick(picker.rows, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertIsNone(c._waypoint_picker)
        files = list(self.folder.glob("sgg-waypoint-*.json"))
        self.assertEqual(len(files), 1)
        self.assertIn("letter_scrap_08", picker.choice.poi_id)

    def test_picker_theme_inverted_distance_format_and_wrapped_summary_height(self):
        from PyQt6.QtWidgets import QStyleOptionViewItem
        from core.waypoint_picker import _format_distance_m

        self.assertEqual(_format_distance_m(22.0), "22.0 m")
        self.assertEqual(_format_distance_m(1520.0), "1.5 km")
        self.assertEqual(_format_distance_m(float("nan")), "—")
        self.assertEqual(_format_distance_m(-3.0), "—")
        self.assertEqual(_format_distance_m(True), "—")

        long_summary = "沿着东侧小巷走到尽头，在红色铁皮垃圾箱旁边的木板箱后方可以发现目标，注意不要惊动对面巡逻守卫。"
        points = [
            PoiEntry(poi_id="letter_scrap_08", name="信件碎片 08", category="letter_scrap", zone_id="DAVIS", position=Vec3(x=1, y=2, z=3), summary=long_summary),
            PoiEntry(poi_id="stunt_jump_08", name="特技飞跃 08", category="stunt_jump", zone_id="DAVIS", position=Vec3(x=4, y=5, z=6), summary="短摘要"),
        ]
        items = [
            CollectibleNavItem(item_id="letter_scrap_08", name="信件碎片 08", kind="letter_scrap", kind_label="信件", distance_m=1520.0, direction_label="前方", arrow="↑"),
            CollectibleNavItem(item_id="stunt_jump_08", name="特技飞跃 08", kind="stunt_jump", kind_label="跳跃", distance_m=22.5, direction_label="右侧", arrow="→"),
        ]
        snap = CollectibleNavSnapshot(zone_id="DAVIS", zone_display_name="戴维斯", items=items, counters=[], total_remaining=2, zone_complete=False)
        theme = {
            "flat_panel": True,
            "badge_radius_px": 0,
            "selection_bg": "#FFFFFF",
            "selection_fg": "#101010",
            "accent": "#5EB85C",
            "surface": "rgba(18, 18, 18, 0.92)",
            "background": "rgba(12, 12, 12, 0.90)",
            "border": "#404040",
            "text_primary": "#F4F4F4",
            "text_muted": "#A8A8A8",
            "warning": "#F2B84B",
        }
        picker = WaypointPicker(snap, points, "", "#5EB85C", theme=theme)
        self.addCleanup(picker.close)
        picker.resize(360, 480)
        picker.show()
        self.app.processEvents()
        self.assertIn("1.5 km", picker.rows.item(0).text())
        self.assertEqual(picker._delegate._sel_bg.name(), "#ffffff")
        self.assertEqual(picker._delegate._sel_fg.name(), "#101010")
        opt = QStyleOptionViewItem()
        opt.widget = picker.rows
        h_long = picker._delegate.sizeHint(opt, picker.rows.model().index(0, 0)).height()
        h_short = picker._delegate.sizeHint(opt, picker.rows.model().index(1, 0)).height()
        self.assertGreater(h_long, h_short)


if __name__ == "__main__":
    unittest.main()
