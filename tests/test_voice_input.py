from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QProcess, Qt
from PyQt6.QtTest import QSignalSpy, QTest
from PyQt6.QtWidgets import QApplication

from core import voice_model
from core.hud_overlay import QuickAskPopup


class FakeDecoder(QProcess):
    def start(self, *args):
        self.pcm = b""
        self.result = b""

    def write(self, data):
        self.pcm = data

    def closeWriteChannel(self):
        pass

    def respond(self, text, code=0):
        self.result = text.encode("utf-8")
        self.finished.emit(code, QProcess.ExitStatus.NormalExit)

    def readAllStandardOutput(self):
        return self.result


class VoiceInputTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.ready = self.enterContext(patch("core.voice_model.ready", return_value=True))
        self.enterContext(patch("core.voice_input.QProcess", FakeDecoder))
        devices = self.enterContext(patch("PyQt6.QtMultimedia.QMediaDevices"))
        self.mic = devices.defaultAudioInput.return_value
        self.mic.isNull.return_value = False
        self.source = self.enterContext(patch("PyQt6.QtMultimedia.QAudioSource")).return_value
        self.source.error.return_value.value = 0
        self.audio = self.source.start.return_value
        self.audio.readAll.return_value = b"\x00\x04" * 8000
        self.popup = QuickAskPopup()
        self.addCleanup(self.popup.close)
        self.popup._screen_chk.setChecked(False)
        self.popup.open_centered()
        self.app.processEvents()
        self.question = self.popup._question_input
        self.correction = self.popup._correction_input
        self.voice = self.popup._voice
        self.sent = QSignalSpy(self.popup.submitted)

    def test_f2_inserts_at_cursor_and_requires_confirmation(self):
        self.question.setText("请问？")
        self.question.setCursorPosition(2)
        QTest.keyClick(self.question, Qt.Key.Key_F2)
        self.assertTrue(self.voice.recording)
        self.assertFalse(self.popup._send_btn.isEnabled())
        self.popup._on_submit()
        QTest.keyClick(self.question, Qt.Key.Key_F2)
        self.source.stop.assert_called_once()
        self.assertEqual(len(self.voice._process.pcm), 32000)
        self.voice._process.respond("下一步怎么走")
        self.assertEqual(self.question.text(), "请问下一步怎么走？")
        self.assertFalse(self.question.isReadOnly())
        self.assertEqual(len(self.sent), 0)
        QTest.keyClick(self.question, Qt.Key.Key_Return)
        self.assertEqual(self.sent[0], ["请问下一步怎么走？", "direction", "", False])

    def test_button_targets_correction_even_when_focus_changes(self):
        self.question.setText("怎么走")
        self.correction.setFocus()
        QTest.mouseClick(self.popup._voice_btn, Qt.MouseButton.LeftButton)
        self.question.setFocus()
        QTest.mouseClick(self.popup._voice_btn, Qt.MouseButton.LeftButton)
        self.voice._process.respond("我已经到农场了")
        self.assertEqual(self.question.text(), "怎么走")
        self.assertEqual(self.correction.text(), "我已经到农场了")
        self.assertEqual(len(self.sent), 0)

    def test_escape_releases_mic_and_ignores_old_results(self):
        self.popup._voice_btn.click()
        stale = self.voice._process
        QTest.keyClick(self.question, Qt.Key.Key_Escape)
        self.source.stop.assert_called_once()
        self.assertFalse(self.voice.recording)
        self.assertFalse(self.popup.isVisible())
        self.popup.open_centered()
        self.popup._voice_btn.click()
        stale.respond("不该出现")
        self.assertTrue(self.voice.recording)
        self.assertEqual(self.question.text(), "")

    def test_manual_input_survives_failures(self):
        self.question.setText("原有问题")
        self.ready.return_value = False
        self.popup._voice_btn.click()
        self.assertIn("core.voice_model", self.popup._voice_status.text())
        self.ready.return_value = True
        self.mic.isNull.return_value = True
        self.popup._voice_btn.click()
        self.assertIn("麦克风", self.popup._voice_status.text())
        self.mic.isNull.return_value = False
        self.audio.readAll.return_value = bytes(16000)
        self.popup._voice_btn.click()
        self.popup._voice_btn.click()
        self.assertIn("没有听清", self.popup._voice_status.text())
        self.assertTrue(self.popup._send_btn.isEnabled())
        self.assertFalse(self.question.isReadOnly())
        self.assertEqual(self.question.text(), "原有问题")

    def test_recording_limit_and_decoder_failure(self):
        self.audio.readAll.return_value = b"\x00\x10" * (voice_model.MAX_BYTES // 2 + 1)
        self.popup._voice_btn.click()
        self.assertFalse(self.voice.recording)
        self.assertFalse(self.popup._voice_btn.isEnabled())
        self.assertEqual(len(self.voice._process.pcm), voice_model.MAX_BYTES)
        self.voice._process.respond("", 1)
        self.assertTrue(self.popup._voice_btn.isEnabled())
        self.assertTrue(self.popup._send_btn.isEnabled())
        self.assertEqual(len(self.sent), 0)

    def test_direct_voice_ask_never_steals_focus_or_opens_popup(self):
        from core.hud_overlay import HudAppController
        from core.hotkeys import HotkeyBindings

        self.popup.hide()
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(self.app, "http://localhost", "re4_remake", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)
        ctrl._active_game_id = "re4_remake"
        ctrl._direct_voice.set_stop_hotkey_label(HotkeyBindings().voice_ask)

        # Pressing global voice_ask starts recording without opening focus-stealing QuickAskPopup
        ctrl._handle_hotkey_action("voice_ask")
        self.assertFalse(ctrl.quick_ask.isVisible())
        self.assertTrue(ctrl._direct_voice.recording)
        self.assertTrue(ctrl.hud._voice_banner.isVisible())
        self.assertIn("F6 停止", ctrl.hud._voice_banner.text())

        # Pressing voice_ask again stops mic and decodes locally, then auto-submits question
        ctrl._handle_hotkey_action("voice_ask")
        self.assertFalse(ctrl._direct_voice.recording)
        with patch.object(ctrl, "_dispatch_ask") as dispatch_mock:
            ctrl._direct_voice._process.respond("怎么进屋")
            dispatch_mock.assert_called_once()
            self.assertEqual(dispatch_mock.call_args.kwargs["question"], "怎么进屋")
        self.assertFalse(ctrl.quick_ask.isVisible())

    def test_focus_pause_preserves_question_and_answer_on_same_scope(self):
        from core.hud_overlay import HudAppController

        self.popup.hide()
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(self.app, "http://localhost", "re4_remake", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.quick_ask.hide)

        def make_frame(session: str) -> dict:
            return {
                "schema_version": "1.0",
                "game_id": "re4_remake",
                "timestamp": "2026-12-15T00:00:00Z",
                "region": {"chapter": 1, "zone_id": "43300", "zone_name": "Farm"},
                "extensions": {"guide_scope": session},
            }

        ctrl._on_telemetry(make_frame("s1"))
        with patch.object(ctrl.quick_ask, "open_centered", side_effect=ctrl.quick_ask.show), \
                patch("core.hud_overlay._restore_game_focus"):
            ctrl._handle_hotkey_action("quick_ask")
            self.assertTrue(ctrl.quick_ask.isVisible())

            # Telemetry pauses while user lost focus to ask a question
            ctrl._expire_frame()
            self.assertIsNone(ctrl._latest_frame)

            ctrl.quick_ask._screen_chk.setChecked(False)
            ctrl.quick_ask._question_input.setText("怎么进房子")
            with patch.object(ctrl, "_dispatch_ask") as dispatch_mock:
                ctrl.quick_ask._on_submit()
                dispatch_mock.assert_called_once()
                self.assertEqual(dispatch_mock.call_args.kwargs["scope_override"], "s1")

        # Server returns answer while telemetry is still offline/paused
        ctrl._on_ask_finished({
            "hud_hint": {"game_id": "re4_remake", "hint_level": "direction", "title": "农舍回答", "body": "绕到侧面梯子上去"},
            "used_screen": False,
        })
        self.assertIn("绕到侧面梯子上去", ctrl.hud._body_label.text())

        # User clicks back to game -> telemetry resumes with SAME scope s1 -> answer stays visible!
        ctrl._on_telemetry(make_frame("s1"))
        self.assertIn("绕到侧面梯子上去", ctrl.hud._body_label.text())

        # Switching to a DIFFERENT save/session scope s2 still discards the old answer
        ctrl._on_telemetry(make_frame("s2"))
        self.assertNotIn("绕到侧面梯子上去", ctrl.hud._body_label.text())

    def test_requires_request_nav_stays_hidden_until_hotkey_or_voice(self):
        from core.hud_overlay import HudAppController

        self.popup.hide()
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(self.app, "http://localhost", "re4_remake", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)
        self.addCleanup(ctrl.quick_ask.hide)

        gated_nav = {
            "label": "翻墙入口",
            "sub": "翻墙进院潜行",
            "bearing_deg": 25.0,
            "distance_m": 12.0,
            "vertical": "",
            "tone": "accent",
            "requires_request": True,
        }
        normal_nav = {
            "label": "正常任务目标",
            "sub": "直接前往",
            "bearing_deg": 0.0,
            "distance_m": 50.0,
            "vertical": "",
            "tone": "accent",
        }

        def make_frame(session: str, nav: dict) -> dict:
            return {
                "schema_version": "1.0",
                "game_id": "re4_remake",
                "timestamp": "2026-12-15T00:00:00Z",
                "region": {"chapter": 1, "zone_id": "43300", "zone_name": "Yard"},
                "extensions": {"guide_scope": session, "hud_objective_nav": nav},
            }

        with patch.object(ctrl, "_hud_options", return_value={"objective_nav_extension": "hud_objective_nav"}), \
                patch.object(ctrl.hud, "set_objective_nav") as set_nav_mock:
            # 1. Gated nav stays hidden until a help hotkey or voice ask unlocks it
            ctrl._on_telemetry(make_frame("s1", gated_nav))
            set_nav_mock.assert_called_with(None)

            # 2. Pressing Alt+G (progressive_guide) unlocks gated nav for this scope
            set_nav_mock.reset_mock()
            with patch.object(ctrl, "_dispatch_progressive_bundle"):
                ctrl._handle_hotkey_action("progressive_guide")
            set_nav_mock.assert_called_with(gated_nav)

            # 3. Switching to a new guide_scope re-locks gated nav
            set_nav_mock.reset_mock()
            ctrl._on_telemetry(make_frame("s2", gated_nav))
            set_nav_mock.assert_called_with(None)

            # 4. Submitting voice/text ask unlocks gated nav again
            set_nav_mock.reset_mock()
            with patch.object(ctrl, "_dispatch_ask"):
                ctrl._on_quick_ask_submitted("怎么进屋", "direction", "", False)
            set_nav_mock.assert_called_with(gated_nav)

            # 5. Normal (non-gated) nav always displays even on a fresh scope
            set_nav_mock.reset_mock()
            ctrl._on_telemetry(make_frame("s3", normal_nav))
            set_nav_mock.assert_called_with(normal_nav)
