import asyncio
from concurrent.futures import Future
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from core.screen_capture import CapturedFrame, ScreenCaptureService, WindowMatch
from games.gta5.auto_analysis import AutoAnalyzer, StockWatch
from games.gta5.adapter import Gta5Adapter


def telemetry(script="freeroam"):
    return Gta5Adapter().transform(dict(
        source_session="abc", protagonist="Franklin",
        active_mission_script=script, is_mission_active=script != "freeroam",
        location=dict(x=1, y=2, z=3, heading=5), is_cutscene_active=False,
        is_player_control_on=True, player_status={"wanted_level": 0},
    )).model_dump(mode="json")


class TestStocks(unittest.TestCase):
    def setUp(self):
        self.watch = StockWatch()

    def read(self, price, hero="Franklin", shares=None, gain=None, now=20):
        return self.watch.read("portfolio" if shares is not None else "market", [
            dict(ticker="VAP", price=price, shares=shares, return_pct=gain)
        ], hero, now)

    def test_buy_requires_task_and_three_quotes(self):
        for p in (50, 41, 42):
            self.assertNotIn("买入", self.read(p).body)
        self.watch.after_mission("assassin_bus", 0)
        for p in (50, 41, 41, 41.1):
            self.assertNotIn("买入", self.read(p).body)
        self.read(40)
        self.assertIn("买入", self.read(41).body)
        self.read(39)
        self.assertNotIn("买入", self.read(41).body)

    def test_sell_requires_same_character_positive_position(self):
        for p in (43, 49):
            self.read(p, shares=100, gain=10)
        self.assertNotIn("卖出", self.read(47, "Michael", 10, 12).body)
        self.assertIn("卖出", self.read(47, shares=100, gain=12).body)
        self.assertEqual(self.watch.holdings["Franklin", "VAP"][:2], (100, 12))
        for p in (48, 52, 51):
            self.assertNotIn("卖出", self.read(p, "Michael", 10, -2).body)

    def test_returns_without_price_and_position_changes(self):
        for gain in (5, 12, 10):
            result = self.read(None, shares=100, gain=gain)
        self.assertIn("卖出", result.body)
        self.assertIn("5% → 12% → 10%", result.body)
        self.assertNotIn("美元", result.body)
        for gain, shares in [(8, 10), (13, 10), (11, 20)]:
            result = self.read(None, "Michael", shares, gain)
        self.assertNotIn("卖出", result.body)

    def test_invalid_values_and_stale_quotes(self):
        for bad in (None, -2, True, float("nan"), "10"):
            self.assertIsNone(self.read(bad))
        self.watch.after_mission("assassin_bus", 0)
        self.read(21)
        self.read(20)
        self.assertNotIn("买入", self.read(21, now=800).body)
        self.assertIsNone(self.watch.read("market", [{"ticker":"XYZ","price":3}], "Michael", 0))


class TestAuto(unittest.TestCase):
    def setUp(self):
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            self.auto = AutoAnalyzer()
        self.frame = telemetry()
        self.clock = patch("games.gta5.auto_analysis.time.monotonic").start()
        self.scheduler = patch("asyncio.run_coroutine_threadsafe", side_effect=self.schedule).start()
        self.addCleanup(patch.stopall)
        self.reasons = []

    def schedule(self, coro, loop):
        self.reasons.append(coro.cr_frame.f_locals["reason"])
        coro.close()
        f = Future()
        f.set_result({"page":"game","hint":"注意入口标记"})
        return f

    def tick(self, at, busy=False, reading=False):
        self.clock.return_value = at
        return self.auto.tick(self.frame, None, busy=busy, reading=reading)

    def test_period_stuck_and_dedup(self):
        for t in range(120):
            self.tick(t)
        self.assertEqual(self.reasons, [])
        self.tick(120)
        self.assertIn("入口", self.tick(121).body)
        self.frame = telemetry("assassin_bus")
        for t in range(122, 213):
            self.assertIsNone(self.tick(t))
        self.assertEqual(self.reasons[:2], ["freeroam", "mission"])
        self.assertIn("卡关", self.reasons[2])
        self.frame = telemetry()
        self.tick(213)
        self.assertEqual(self.auto.watch.rebound, "VAP")
        self.assertEqual(self.auto.due, 233)

    def test_manual_scan_and_pause(self):
        self.tick(0)
        self.auto.command("盯盘")
        self.tick(1)
        self.assertFalse(self.reasons)
        self.tick(2)
        self.assertTrue(self.reasons)
        self.assertIsNone(self.tick(3, busy=True))
        self.assertIsNone(self.auto.pending)
        self.auto.set_enabled(False)
        for t in range(4, 70):
            self.tick(t)
        self.assertEqual(len(self.reasons), 1)

    def test_visible_objective_is_scoped_to_current_route_and_attempt(self):
        self.frame = telemetry("agency_heist3b")
        self.tick(0)
        self.auto.request_scan()
        self.tick(2)
        screen = {"page": "game", "objective": "在电脑上破解", "hint": "不相关的教程"}
        self.auto.pending = Future()
        self.auto.pending.set_result(screen)
        result = self.tick(3)
        self.assertIn("在电脑上破解", result.body)
        self.assertIn("等待下载", result.body)
        self.assertNotIn("教程", result.body)
        self.assertIsNone(self.frame["objective"]["current_id"])
        wrong_route = self.auto._result(screen, "Franklin", 3, pending=True, script="agency_heist3a")
        self.assertEqual(wrong_route.body, "在电脑上破解")
        self.auto.request_scan()
        self.tick(5)
        self.frame["extensions"]["guide_scope"] = "retry"
        self.assertIsNone(self.tick(6))
        self.assertIsNone(self.auto.pending)

    def test_stage_keyword_matching_and_deferred_objective_delivery(self):
        self.frame = telemetry("family3")
        self.tick(0)
        self.auto.request_scan()
        self.tick(2)
        self.auto.pending = Future()
        self.auto.pending.set_result({"page": "game", "objective": "追赶教练的房车", "hint": ""})
        self.assertIsNone(self.tick(3, reading=True))
        deferred = self.tick(4, reading=False)
        self.assertIsNotNone(deferred)
        self.assertIn("追赶教练的房车", deferred.body)
        self.assertIn("开麦克驾皮卡", deferred.body)

        # Route isolation: agency_heist3a must not borrow agency_heist3b's step tip
        self.assertEqual(
            self.auto._result({"page": "game", "objective": "在电脑上破解", "hint": ""}, "Franklin", 5, pending=True, script="agency_heist3a").body,
            "在电脑上破解",
        )
        # Freeroam must not trigger pending objective mode (no Future shadowing)
        self.frame = telemetry("freeroam")
        self.tick(10)
        self.auto.request_scan()
        self.tick(12)
        self.auto.pending = Future()
        self.auto.pending.set_result({"page": "game", "objective": "自由目标", "hint": "保持车距"})
        free_res = self.tick(13, reading=False)
        self.assertIn("保持车距", free_res.body)

    def test_load_and_cutscene_discard_result(self):
        self.tick(0)
        self.auto.request_scan()
        self.tick(2)
        self.frame["extensions"]["source_session"] = "new"
        self.assertIsNone(self.tick(3))
        self.assertIsNone(self.auto.pending)
        self.frame["session"]["in_cutscene"] = True
        for t in range(4, 100):
            self.tick(t)
        self.assertEqual(len(self.reasons), 1)

    def test_hud_integration(self):
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        app = QApplication.instance() or QApplication([])
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient") as client:
            client.return_value.is_configured = True
            controller = HudAppController(app, "http://localhost", "gta5", auto_analysis=True)
        controller._loop = Mock()
        self.clock.return_value = 1
        controller._on_telemetry(self.frame)
        self.assertEqual(controller._auto.due, 121)
        controller._on_quick_ask_submitted("盯盘","direction","",False)
        self.assertTrue(controller._auto.forced)
        controller._loop = None
        controller.hud.hide()

    def test_pinned_hud_refreshes_an_old_unconfirmed_goal_on_next_press(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        app = QApplication.instance() or QApplication([])
        hud = HudAppController(app, "http://localhost", "gta5", pinned=True)
        self.addCleanup(hud.hud.hide)
        self.clock.return_value = 10
        hud._on_telemetry(telemetry("agency_heist3a"))
        hud._on_bundle_finished(hud._build_instant_local_bundle("gta5"))
        with patch.object(hud, "_dispatch_progressive_bundle") as dispatch:
            self.clock.return_value = 14
            hud._handle_hotkey_action("progressive_guide")
            dispatch.assert_not_called()
            self.clock.return_value = 26
            hud._handle_hotkey_action("progressive_guide")
            dispatch.assert_called_once_with(game_id="gta5")

    def test_changed_save_invalidates_hidden_hints_drafts_and_queued_submissions(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.models import HudHint

        app = QApplication.instance() or QApplication([])
        hud = HudAppController(app, "http://localhost", "gta5", pinned=True)
        self.addCleanup(hud.hud.hide)
        self.clock.return_value = 10
        frame = telemetry("agency_heist3b")
        hud._on_telemetry(frame)
        old_generation = hud._guide_generation
        hud.hud.render_hint(HudHint(game_id="gta5", title="旧回复", body="旧纠偏"))
        hud._handle_hotkey_action("toggle_hud")
        hud.quick_ask._correction_input.setText("旧纠偏")
        hud.quick_ask._screen_chk.setChecked(True)
        with patch("core.hud_overlay._restore_game_focus"), patch("core.hud_overlay.QTimer.singleShot") as timer:
            hud.quick_ask._on_submit()
            submit = timer.call_args.args[1]
        hud.quick_ask._correction_input.setText("未发送的旧纠偏")
        hud._on_telemetry(frame)
        self.assertEqual(hud.quick_ask._correction_input.text(), "未发送的旧纠偏")
        hud._request_in_flight = True
        hud._cached_bundle = {"correction_applied": True}
        frame["extensions"].update(source_session="new", guide_scope="new-scope")
        hud._on_telemetry(frame)
        self.assertFalse(hud._request_in_flight)
        self.assertIsNone(hud._cached_bundle)
        self.assertFalse(hud.hud.isVisible())
        self.assertFalse(hud.quick_ask._correction_input.text())
        with patch.object(hud, "_dispatch_ask") as ask:
            submit()
            ask.assert_not_called()
        hud._handle_hotkey_action("toggle_hud")
        self.assertNotIn("旧纠偏", hud.hud._body_label.text())
        hud._request_in_flight = True
        hud._deliver_guide(old_generation, "ask", {"error": "旧请求"})
        self.assertTrue(hud._request_in_flight)
        self.assertNotIn("旧请求", hud.hud._body_label.text())
        hud._expire_frame()
        hud.hud.render_hint(HudHint(game_id="gta5", title="临时回复", body="离线时的纠偏"))
        hud._on_telemetry(frame)
        self.assertNotIn("离线时的纠偏", hud.hud._body_label.text())


class TestVision(unittest.IsolatedAsyncioTestCase):
    async def test_reject_non_game_and_accept_json(self):
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            auto = AutoAnalyzer()
        auto.client.chat = AsyncMock(return_value=SimpleNamespace(content='{"page":"game","hint":""}'))
        auto.capture.capture_foreground = Mock(return_value=CapturedFrame(ok=True, source="primary_screen", image_base64="test"))
        self.assertIsNone(await auto.analyze("test",""))
        auto.client.chat.assert_not_called()
        auto.capture.capture_foreground.return_value = CapturedFrame(ok=True, source="game_window", image_base64="test")
        self.assertEqual((await auto.analyze("test",""))["page"], "game")
        auto.client.chat.assert_awaited_once()

    async def test_scan_through_worker_and_market_result(self):
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            auto = AutoAnalyzer()
        auto.capture.capture_foreground = Mock(return_value=CapturedFrame(ok=True, source="game_window", image_base64="mock"))
        auto.client.chat = AsyncMock(return_value=SimpleNamespace(content=(
            '{"page":"portfolio","rows":[{"ticker":"RWC","price":23.7,"shares":520,"return_pct":13}]}'
        )))
        frame = telemetry()
        loop = asyncio.get_running_loop()
        auto.tick(frame, loop, busy=False, reading=False)
        auto.command("盯盘")
        auto.not_before = 0
        auto.tick(frame, loop, busy=False, reading=True)
        await asyncio.wrap_future(auto.pending)
        result = auto.tick(frame, loop, busy=False, reading=True)
        self.assertIn("RWC", result.body)
        self.assertIn("520 股", result.body)
        self.assertIn("23.70", result.body)
        auto.client.chat.assert_awaited_once()

    async def test_background_window_not_captured(self):
        from core import screen_capture
        if screen_capture.sys.platform != "win32":
            self.skipTest("Windows foreground checks")
        win = WindowMatch(hwnd=42, title="game", client_rect=(0,0,200,200), window_rect=(0,0,200,200))
        with patch.object(screen_capture, "_find_matching_window_win32", return_value=win), \
                patch.object(screen_capture.ctypes.windll.user32, "GetForegroundWindow", return_value=1), \
                patch.object(screen_capture.ImageGrab, "grab") as grab:
            self.assertFalse(ScreenCaptureService().capture_foreground("gta5").ok)
            grab.assert_not_called()

    async def test_analyze_uses_fast_mode_and_dynamic_resolution(self):
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            auto = AutoAnalyzer()
        auto.capture.capture_foreground = Mock(return_value=CapturedFrame(ok=True, source="game_window", image_base64="test"))
        auto.client.chat = AsyncMock(return_value=SimpleNamespace(content='{"page":"game","hint":""}'))

        await auto.analyze("test", "")
        chat_kwargs = auto.client.chat.call_args.kwargs
        self.assertEqual(auto.capture.max_dim, 1280)
        self.assertEqual(auto.capture.jpeg_quality, 80)
        self.assertTrue(chat_kwargs.get("fast"))
        self.assertLessEqual(chat_kwargs.get("max_tokens", 9999), 512)

        auto.capture.capture_foreground.reset_mock()
        auto.client.chat.reset_mock()
        auto.command("盯盘")
        await auto.analyze("test", "")
        chat_kwargs_market = auto.client.chat.call_args.kwargs
        self.assertEqual(auto.capture.max_dim, 1920)
        self.assertEqual(auto.capture.jpeg_quality, 90)
        self.assertTrue(chat_kwargs_market.get("fast"))
        self.assertLessEqual(chat_kwargs_market.get("max_tokens", 9999), 512)

