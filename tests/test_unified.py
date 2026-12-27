import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import socket
import unittest
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler
import json

from PyQt6.QtWidgets import QApplication
from core.hud_overlay import HudAppController
from core.launcher import gateway
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.guide_search import parse_steam_guides
from examples.demo_four_games_switch import ORDER, frames, replay


class UnifiedTests(unittest.TestCase):
    def test_all_hotkeys_registered(self):
        from core.hotkeys import HotkeyBindings, Win32HotkeyManager
        bindings = HotkeyBindings()
        self.assertEqual({getattr(bindings, key) for key in Win32HotkeyManager.ACTION_IDS},
                         {"Alt+G", "Alt+H", "F1", "F2", "F3"})

    def test_four_game_switch(self):
        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.Win32HotkeyManager.reload", return_value={}), \
                patch.object(HudAppController, "_setup_tray"):
            ctrl = HudAppController(app, "http://127.0.0.1", auto_switch=True,
                                    include_in_capture=True, voice_enabled=False)
        self.addCleanup(ctrl.shutdown)
        hud = ctrl.hud
        with patch.object(ctrl, "_cancel_turn", wraps=ctrl._cancel_turn) as cancel:
            for i, data in enumerate(frames()):
                ctrl._on_telemetry(data)
                ctrl._on_event(dict(type="GAME_CONNECTED", game_id=data["game_id"]))
                self.assertIs(ctrl.hud, hud)
                self.assertTrue(hud.isVisible())
                self.assertTrue(hud.include_in_capture)
                self.assertEqual(ctrl._active_game_id, ORDER[i])
                self.assertEqual(hud._theme.theme_id, ctrl._games_catalog[ORDER[i]]["ui_theme"]["theme_id"])
                self.assertEqual(hud._title_label.text(), data["extensions"]["replay_hints"]["title"])
                for tier in (0, 1, 2):
                    if tier:
                        ctrl._handle_hotkey_action("progressive_guide")
                    self.assertEqual(ctrl._cached_tier_idx, tier)
                    for width in (960, 1920):
                        hud.reposition_to_target((0, 0, width, width * 9 // 16))
                        app.processEvents()
                        for label in (hud._title_label, hud._body_label, hud._key_bar,
                                      hud._game_badge, hud._zone_badge):
                            if label.isVisible():
                                self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()),
                                                        (ORDER[i], tier, label.accessibleName() or label.text()))
                ctrl._handle_hotkey_action("toggle_collectibles")
                self.assertTrue(ctrl.collectibles_hud.isVisible())
                ctrl._handle_hotkey_action("toggle_collectibles")
                ctrl._handle_hotkey_action("voice_assistant")
                self.assertFalse(ctrl._voice_active)
            self.assertGreaterEqual(cancel.call_count, 3)
        ctrl._on_ws_hud_hint(dict(game_id=ORDER[0], title="stale", body="old"))
        self.assertEqual(ctrl._active_game_id, ORDER[-1])

    def test_gateway_reuse_and_replay(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        with gateway(port) as owned:
            self.assertTrue(owned)
            with gateway(port) as second:
                self.assertFalse(second)
            replay(.001, url=url + "/api/v1/telemetry")
            with build_opener(ProxyHandler({})).open(url + "/health", timeout=3) as response:
                health = json.load(response)
            self.assertEqual(health["active_game_id"], ORDER[-1])
            self.assertEqual(set(health["connected_games"]), set(ORDER))

    def test_search_filters(self):
        template = '<a class="workshopItemCollection" href="https://{}/sharedfiles/filedetails/?id={}"><span class="workshopItemTitle">地图 {}</span></a>'
        page = (template.format("steamcommunity.com", 1, "索引")
                + template.format("steamcommunity.com", 2, "剧透")
                + template.format("example.org", 3, "索引"))
        self.assertEqual([s.title for s in parse_steam_guides(page, "地图")], ["地图 索引"])


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_hook_and_explicit_search(self):
        from datetime import datetime, timezone
        from core.advisory import build_local_advisory
        from core.guide_agent import LlmGuideAgent
        from core.interfaces import GuideRequest
        from core.knowledge import FileKnowledgeEngine
        from core.models import validate_telemetry_dict

        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        frame = validate_telemetry_dict(list(frames())[2])
        expected = build_local_advisory(frame)
        frame.source.adapter = "test"
        frame.timestamp = datetime.now(timezone.utc).isoformat()
        request = GuideRequest(game_id=frame.game_id, question="指引")
        with patch("core.advisory.load_hook", return_value=lambda frame: expected):
            bundle = await agent.ask_progressive_bundle(request, frame)
            self.assertEqual(bundle.llm_metrics["source"], "local_advisory")
            frame.timestamp = "2000-01-01T00:00:00Z"
            self.assertIsNone(build_local_advisory(frame))

        request.question = "/search 喷气背包"
        request.screen_mode = "always"
        request.player_correction = "不能随搜索发送"
        request.include_screen = True
        request.hint_level = "approach"
        with patch("core.guide_search.GuideSearchClient.page", return_value=b"") as page:
            answer = await agent.ask(request, frame)
            self.assertEqual(answer.hud_hint.title, "社区攻略")
            self.assertEqual(page.await_args.args[-1], "Jetpack")
            self.assertFalse(agent._active_corrections)


    async def test_local_only_before_first_chunk(self):
        from core.voice_tts import TtsConfig

        # Exercise the two-stage legacy transport without reaching Edge over the network.
        client = OpenAICompatibleLlmClient(LlmConfig(api_key=None), TtsConfig(provider="legacy"))

        async def local(text):
            yield b"local"

        async def offline(*args):
            raise OSError("offline")
            yield  # async generator, as for the real HTTP transport

        async def broken(*args):
            yield b"first"
            raise OSError("offline")

        with patch("core.voice_tts.synthesize_local", local), patch("sys.platform", "win32"):
            self.assertEqual([x async for x in client.synthesize("test", "default")], [b"local"])
            with patch.object(client, "_cloud_pcm", offline):
                self.assertEqual([x async for x in client.synthesize("test", "default")], [b"local"])
            with patch.object(client, "_cloud_pcm", broken):
                parts = []
                with self.assertRaises(OSError):
                    async for part in client.synthesize("test", "default"):
                        parts.append(part)
                self.assertEqual(parts, [b"first"])
