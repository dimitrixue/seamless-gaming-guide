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
