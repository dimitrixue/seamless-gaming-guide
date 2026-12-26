"""Windows native focus ownership, cursor release and input-queue cleanup."""
import unittest
from unittest.mock import MagicMock, patch

from core import window_focus as focus


class WindowFocusTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(focus.sys, "platform", "win32"))
        self.api = MagicMock()
        self.api.IsWindow.return_value = True
        self.api.IsIconic.return_value = False
        self.api.GetWindowThreadProcessId.return_value = 15
        self.api.AttachThreadInput.return_value = True
        self.enterContext(patch.object(focus, "_user32", return_value=self.api))
        kernel32 = self.enterContext(patch.object(focus.ctypes, "windll", create=True)).kernel32
        self.get_current_thread_id = kernel32.GetCurrentThreadId
        self.get_current_thread_id.return_value = 0x80000007

    def test_large_handle_keeps_full_value_and_cursor_releases_after_focus(self):
        hwnd = 0x100000123
        self.api.GetForegroundWindow.side_effect = [11, hwnd, hwnd]
        self.assertTrue(focus.activate_window(hwnd, {11}, release_cursor=True))
        self.api.SetForegroundWindow.assert_called_once_with(hwnd)
        self.api.ClipCursor.assert_called_once_with(None)
        self.api.AttachThreadInput.assert_not_called()

    def test_other_app_foreground_is_respected(self):
        self.api.GetForegroundWindow.return_value = 99
        self.assertFalse(focus.activate_window(33, {11}, release_cursor=True))
        self.api.SetForegroundWindow.assert_not_called()
        self.api.ClipCursor.assert_not_called()

    def test_thread_queues_detached_even_on_activation_error(self):
        self.api.GetForegroundWindow.return_value = 11
        self.api.SetForegroundWindow.side_effect = [False, OSError("window closed")]
        self.assertFalse(focus.activate_window(33, {11}, release_cursor=True))
        self.assertIs(self.get_current_thread_id.restype, focus.wt.DWORD)
        self.assertEqual(self.api.AttachThreadInput.call_args_list[-1].args, (0x80000007, 15, False))
        self.api.ClipCursor.assert_not_called()

    def test_unfocused_or_closed_window_never_unlocks_cursor(self):
        self.api.IsWindow.return_value = False
        self.assertFalse(focus.activate_window(33, {11}, release_cursor=True))
        self.api.ClipCursor.assert_not_called()
        self.api.IsWindow.return_value = True
        self.api.GetForegroundWindow.return_value = 11
        self.assertFalse(focus.activate_window(33, {11}, release_cursor=True))
        self.api.ClipCursor.assert_not_called()
