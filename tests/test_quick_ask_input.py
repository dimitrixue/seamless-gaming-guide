"""Typing, IME, buttons and bounded focus ownership for the interactive panel."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import QRect, Qt
from PyQt6.QtGui import QInputMethodEvent
from PyQt6.QtTest import QTest
from core import hud_overlay as ui
from core.models import HudHint, SessionState


class QuickAskInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ui.QApplication.instance() or ui.QApplication([])

    def setUp(self):
        self.activate = self.enterContext(patch.object(ui, "activate_window", return_value=True))
        self.enterContext(patch.object(ui, "foreground_window", return_value=0x100000001))
        self.restore = self.enterContext(patch.object(ui, "_restore_game_focus"))
        self.enterContext(patch.object(ui, "_resolve_game_logical_rect", return_value=QRect(1200, 100, 1280, 720)))
        self.popup = ui.QuickAskPopup()
        self.popup.set_theme("example_game", ui.ThemeSpec())
        self.addCleanup(self.popup.close)

    def open(self):
        self.popup.open_centered()
        self.app.processEvents()

    def test_open_type_edit_and_send_keeps_draft(self):
        popup = self.popup
        popup.set_search_enabled(True)
        answers = []
        popup.submitted.connect(lambda *args: answers.append(args))
        self.open()
        self.assertTrue(popup._question_input.hasFocus())
        self.assertFalse(popup.windowFlags() & Qt.WindowType.WindowTransparentForInput)
        self.assertFalse(popup.windowFlags() & Qt.WindowType.WindowDoesNotAcceptFocus)
        self.assertFalse(popup.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        self.assertTrue(popup.cursor().shape() == Qt.CursorShape.ArrowCursor)
        self.assertTrue(QRect(1200, 100, 1280, 720).contains(popup.geometry()))
        QTest.keyClicks(popup._question_input, "sand")
        QTest.keyClick(popup._question_input, Qt.Key.Key_Left)
        QTest.keyClicks(popup._question_input, "!")
        self.assertEqual(popup._question_input.text(), "san!d")
        QTest.keyClick(popup._question_input, Qt.Key.Key_Return)
        self.assertEqual(answers[0][:3], ("san!d", "approach", ""))
        self.assertFalse(popup.isVisible())
        self.restore.assert_called_once_with("example_game")
        self.open()
        self.assertEqual(popup._question_input.text(), "san!d")

    def test_location_correction_is_consumed_on_submit(self):
        popup = self.popup
        submissions = []
        popup.submitted.connect(lambda *args: submissions.append(args))
        self.open()
        popup._question_input.setText("第一个问题")
        popup._correction_toggle.setChecked(True)
        popup._correction_input.setText("我在温室")
        QTest.keyClick(popup._correction_input, Qt.Key.Key_Return)
        self.assertEqual(submissions[0][2], "我在温室")
        self.assertEqual(popup._correction_input.text(), "")
        self.assertFalse(popup._correction_toggle.isChecked())

        self.open()
        self.assertEqual(popup._question_input.text(), "第一个问题")
        popup._question_input.setText("下一个问题")
        QTest.keyClick(popup._question_input, Qt.Key.Key_Return)
        self.assertEqual(submissions[1][0], "下一个问题")
        self.assertEqual(submissions[1][2], "")

    def test_button_click_search_and_escape_from_buttons(self):
        popup = self.popup
        popup.set_search_enabled(True)
        searches = []
        popup.search_requested.connect(lambda *args: searches.append(args))
        self.open()
        popup._question_input.setText("sample material")
        QTest.mouseClick(popup._r3, Qt.MouseButton.LeftButton)
        QTest.mouseClick(popup._search_btn, Qt.MouseButton.LeftButton)
        self.assertEqual(searches, [("sample material", "walkthrough")])
        self.assertFalse(popup.isVisible())
        self.restore.assert_called_once()
        self.open()
        popup._send_btn.setFocus()
        QTest.keyClick(popup._send_btn, Qt.Key.Key_Escape)
        self.assertFalse(popup.isVisible())
        self.assertEqual(self.restore.call_count, 2)
        self.assertFalse(popup._focus_timer.isActive())

    def test_ime_composition_does_not_submit_until_commit(self):
        answers = []
        popup = self.popup
        popup.submitted.connect(lambda *args: answers.append(args))
        self.open()
        self.app.sendEvent(popup._question_input, QInputMethodEvent("si hua sha", []))
        popup._on_submit()
        self.assertEqual(answers, [])
        commit = QInputMethodEvent()
        commit.setCommitString("丝滑沙在哪")
        self.app.sendEvent(popup._question_input, commit)
        self.assertEqual(popup._question_input.text(), "丝滑沙在哪")
        QTest.keyClick(popup._question_input, Qt.Key.Key_Return)
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers[0][0], "丝滑沙在哪")

    def test_failed_focus_retry_cancels_after_alt_tab_or_close(self):
        self.activate.return_value = False
        self.open()
        self.assertTrue(self.popup._focus_timer.isActive())
        with patch.object(ui, "foreground_window", return_value=0x200000002):
            self.popup._acquire_input()
        self.assertFalse(self.popup._focus_timer.isActive())
        self.assertIn("点击输入框", self.popup._input_status.text())
        self.popup.close_and_return_focus()
        count = self.activate.call_count
        self.popup._acquire_input()
        self.assertEqual(self.activate.call_count, count)

    def test_pause_label_is_honest_and_recent_answer_can_be_read(self):
        popup = self.popup
        self.open()
        popup.set_pause_state(None)
        self.assertIn("未知", popup._pause_status.text())
        popup.set_pause_state(SimpleNamespace(session=SessionState(paused=False)))
        self.assertIn("仍在运行", popup._pause_status.text())
        popup.set_pause_state(SimpleNamespace(session=SessionState(paused=True)))
        self.assertIn("已暂停", popup._pause_status.text())
        popup.set_last_answer(HudHint(game_id="example_game", title="资源", body="目标提示"))
        QTest.mouseClick(popup._answer_toggle, Qt.MouseButton.LeftButton)
        self.assertTrue(popup._answer_view.isVisible())
        self.assertTrue(popup._answer_view.isReadOnly())
        self.assertIn("目标提示", popup._answer_view.toPlainText())
        popup.clear_context()
        self.assertTrue(popup._answer_toggle.isHidden())
        self.assertEqual(popup._answer_view.toPlainText(), "")

    def test_typing_suspends_other_assistant_hotkeys(self):
        self.enterContext(patch.object(ui.HudAppController, "_setup_tray"))
        self.enterContext(patch.object(ui.Win32HotkeyManager, "reload", return_value={}))
        ctl = ui.HudAppController(self.app, "http://unused")
        self.addCleanup(ctl.shutdown)
        self.addCleanup(self.app.removeNativeEventFilter, ctl.hotkey_mgr)
        with patch.object(ctl, "_start_voice") as voice, patch.object(ctl, "_dispatch_ask") as ask:
            ctl._handle_hotkey_action("quick_ask")
            for key in ("voice_assistant", "screen_analyze", "progressive_guide", "fade_hint", "toggle_collectibles"):
                ctl._handle_hotkey_action(key)
            voice.assert_not_called()
            ask.assert_not_called()
            self.assertTrue(ctl.quick_ask.isVisible())
            self.assertFalse(ctl.collectibles_hud.isVisible())
            ctl._handle_hotkey_action("quick_ask")
            self.assertFalse(ctl.quick_ask.isVisible())
