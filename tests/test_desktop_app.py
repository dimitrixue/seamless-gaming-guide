import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest
from core.desktop_app import DesktopWindow, QApplication
from core.adapter_base import discover_manifests
from core.hud_overlay import HudAppController, Win32HotkeyManager
from core.launcher import URL
from examples.demo_four_games_switch import frames


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        for stub in (
            patch.object(Win32HotkeyManager, "reload", return_value={}),
            patch.object(HudAppController, "_setup_tray"),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.c = HudAppController(self.app, URL, auto_switch=True, always_on=True)
        self.addCleanup(self.c.shutdown)
        self.w = DesktopWindow(self.c)
        self.addCleanup(self.w.deleteLater)
        self.w.show()
        self.app.processEvents()

    def test_library_and_real_hud(self):
        catalog = discover_manifests()
        self.assertEqual(set(catalog), set(self.w.cards))
        self.assertEqual(len(catalog), 4)
        for gid, card in self.w.cards.items():
            card.click()
            self.assertTrue(card.selected)
            self.assertEqual(
                self.c.hud._theme.theme_id, catalog[gid]["ui_theme"]["theme_id"]
            )
            self.assertEqual(self.c._latest_frame.game_id, gid)
            self.assertTrue(self.c.hud.standby)
            for level in (0, 1, 2):
                self.w.guide.click()
                self.assertEqual(self.c._cached_tier_idx, level)
                self.assertFalse(self.c.hud._ttl_timer.isActive())
            self.w.compass.click()
            self.assertTrue(self.c.collectibles_hud.isVisible())
            self.w.compass.click()
        self.w.resize(930, 640)
        self.app.processEvents()
        self.assertEqual(self.w.columns, 2)
        for i, tab in enumerate(self.w.nav):
            tab.click()
            self.assertEqual(self.w.pages.currentIndex(), i)

    def test_standby_and_force_hide(self):
        hud = self.c.hud
        self.w.guide.click()
        self.assertFalse(hud.standby)
        self.c._handle_hotkey_action("fade_hint")
        QTest.qWait(480)
        self.assertTrue(hud.isVisible() and hud.standby)
        self.c._handle_hotkey_action("toggle_hud")
        self.app.processEvents()
        self.assertFalse(hud.isVisible())
        self.c._handle_hotkey_action("toggle_hud")
        self.assertTrue(hud.isVisible())
        self.w.pin.click()
        self.assertFalse(hud.isVisible())
        self.w.guide.click()
        self.assertTrue(hud._ttl_timer.isActive())
        self.w.pin.click()
        self.assertFalse(hud._ttl_timer.isActive())

    def test_capture_and_voice_switches(self):
        with patch("core.hud_overlay._set_win32_clickthrough") as affinity:
            for enabled in (True, False):
                self.w.capture.click()
                for panel in (self.c.hud, self.c.collectibles_hud):
                    self.assertEqual(panel.include_in_capture, enabled)
                    affinity.assert_any_call(int(panel.winId()), enabled)
        self.w.voice.click()
        self.assertFalse(self.c.voice_enabled)
        self.assertIn("voice_assistant", self.c.hotkey_mgr.disabled_actions)
        self.w.voice.click()
        self.assertTrue(self.c.voice_enabled)

    def test_tour_and_live_takeover(self):
        self.assertEqual(self.w.tour.interval(), 4000)
        self.w.play.click()
        self.assertTrue(self.w.tour.isActive())
        visited = set()
        for _ in self.w.cards:
            self.w.tour.timeout.emit()
            visited.add(self.c._active_game_id)
        self.assertEqual(visited, set(self.w.cards))
        self.w.run_button.click()
        self.assertFalse(self.w.tour.isActive())
        self.w.play.click()
        data = next(frames())
        data["source"]["adapter"] = "test_live"
        self.c._on_telemetry(data)
        self.assertFalse(self.w.tour.isActive())
        self.assertFalse(self.c._manual_preview)
        self.assertEqual(self.c._active_game_id, data["game_id"])
        self.w.cards[data["game_id"]].click()
        self.assertEqual(self.c._latest_frame.source.adapter, "test_live")
