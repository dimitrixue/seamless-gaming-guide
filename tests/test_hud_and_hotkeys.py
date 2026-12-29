from __future__ import annotations

import asyncio
import copy
from unittest.mock import Mock, patch
import os
from pathlib import Path
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from tests.http_case import HttpTestCase
from PyQt6.QtWidgets import QApplication

from core.adapter_base import discover_manifests
from core.guide_agent import LlmGuideAgent
from core.hotkeys import (
    HotkeyBindings,
    MOD_ALT,
    MOD_CONTROL,
    MOD_SHIFT,
    ProgressiveTriggerState,
    Win32HotkeyManager,
    load_hotkey_bindings,
    parse_hotkey,
    save_hotkey_bindings,
)
from core.hud_overlay import HudAppController, HudOverlayWindow
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint
from core.poi_matcher import build_collectible_navigation, build_supply_navigation, resolve_zone_display_name
from core.server import create_app
from games.re4_remake.adapter import Re4RemakeAdapter
from tests.test_guide_agent_and_vlm import _FakeLlmClient, _FakeScreenCapture


REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_re4_frame(stage_id: str, purpose_id: int) -> object:
    raw = {
        "timestamp": "2026-11-28T03:55:58Z",
        "stage_id": stage_id,
        "stage_name": f"st{stage_id[:2]}_{stage_id[2:]}",
        "position": {"x": 51.9, "y": 3.26, "z": -79.38},
        "heading_yaw_deg": 67.5,
        "camera": {
            "position": {"x": 51.39, "y": 5.10, "z": -77.86},
            "yaw_deg": -31.1,
            "pitch_deg": -12.2,
            "is_event_camera": False,
        },
        "health": 1260,
        "max_health": 1260,
        "health_ratio": 1.0,
        "campaign": {
            "campaign_mode": "main",
            "chapter_id": 21100,
            "chapter_name": "cp10_chp1_1",
            "chapter_number": 1,
            "difficulty_label": "标准",
            "save_count": 2,
        },
        "objective": {"purpose_id": purpose_id, "purpose_text": "前往湖畔"},
        "map_state": {"map_scene_name": "MapScene01", "player_floor_id": 0, "location_id": 43000},
        "player_state": {"is_battle": False, "in_safe_room": False},
        "game_state": {"is_combat_state": False, "is_playing_event": False},
    }
    return Re4RemakeAdapter().transform(raw)


class TestHotkeysAndHud(unittest.IsolatedAsyncioTestCase):
    def test_core_zero_hardcoding_guard_hud_hotkeys(self) -> None:
        forbidden = ("re4_remake", "gta5", "bannerlord2", "slime_rancher2")
        for fname in ("hotkeys.py", "hud_overlay.py"):
            content = (REPO_ROOT / "core" / fname).read_text(encoding="utf-8").lower()
            for token in forbidden:
                self.assertNotIn(token, content, f"Forbidden game ID '{token}' found in {fname}")

    def test_parse_hotkey_and_bindings_roundtrip(self) -> None:
        mods, vk = parse_hotkey("Alt+G")
        self.assertEqual(mods, MOD_ALT)
        self.assertEqual(vk, ord("G"))

        mods2, vk2 = parse_hotkey("Ctrl+Shift+F8")
        self.assertEqual(mods2, MOD_CONTROL | MOD_SHIFT)
        self.assertEqual(vk2, 0x77)  # VK_F8

        mods3, vk3 = parse_hotkey("Alt+1")
        self.assertEqual(mods3, MOD_ALT)
        self.assertEqual(vk3, ord("1"))

        for bad in ("", "Alt+", "InvalidKey+G", "G+H"):
            with self.assertRaises(ValueError):
                parse_hotkey(bad)

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = Path(tmpdir) / "hotkeys.json"
            self.assertEqual(HotkeyBindings().toggle_collectibles, "Alt+H")
            custom = HotkeyBindings(
                progressive_guide="Alt+Q",
                toggle_collectibles="Alt+J",
                voice_assistant="F1",
                fade_hint="F2",
                toggle_always_on="F3",
            )
            save_hotkey_bindings(custom, cfg_path)
            loaded = load_hotkey_bindings(cfg_path)
            self.assertEqual(loaded, custom)
            # Legacy hotkeys.json containing retired F8/F9/F10 fields migrates cleanly
            import json
            cfg_path.write_text(
                json.dumps(
                    {
                        "progressive_guide": "Alt+G",
                        "toggle_collectibles": "Alt+H",
                        "voice_assistant": "F1",
                        "fade_hint": "F2",
                        "screen_analyze": "F8",
                        "quick_ask": "F9",
                        "toggle_hud": "F10",
                    }
                ),
                encoding="utf-8",
            )
            migrated = load_hotkey_bindings(cfg_path)
            self.assertEqual(migrated.toggle_always_on, "F3")

    def test_progressive_trigger_state_cycle_and_reset(self) -> None:
        state = ProgressiveTriggerState(reset_timeout_sec=45.0)
        ctx_a = ("re4_remake", 1, "43300", 1103)
        ctx_b = ("re4_remake", 1, "43400", 1103)

        self.assertEqual(state.next_level(ctx_a, now_mono=100.0), "direction")
        self.assertEqual(state.next_level(ctx_a, now_mono=105.0), "approach")
        self.assertEqual(state.next_level(ctx_a, now_mono=110.0), "walkthrough")
        # Cycles back to L1 after L3
        self.assertEqual(state.next_level(ctx_a, now_mono=115.0), "direction")
        # Resets on context change
        self.assertEqual(state.next_level(ctx_a, now_mono=120.0), "approach")
        self.assertEqual(state.next_level(ctx_b, now_mono=121.0), "direction")
        # Resets after >45s timeout
        self.assertEqual(state.next_level(ctx_b, now_mono=130.0), "approach")
        self.assertEqual(state.next_level(ctx_b, now_mono=180.0), "direction")

    def test_zone_aware_story_node_matching(self) -> None:
        engine = FileKnowledgeEngine()
        farm_frame = _make_re4_frame("43300", 1103)
        farm_ctx = engine.build_context(farm_frame, query="下一步方向", hint_level="direction")
        self.assertEqual(farm_ctx["active_story_node"]["node_id"], "re4_remake_ch1_1105_farm")
        missables_joined = " ".join(farm_ctx["active_story_node"]["missables"])
        self.assertNotIn("华贵的项链", missables_joined)

        village_frame = _make_re4_frame("40200", 1103)
        village_ctx = engine.build_context(village_frame, query="下一步方向", hint_level="direction")
        self.assertEqual(village_ctx["active_story_node"]["node_id"], "re4_remake_ch1_1103_village_square")

    async def test_screen_keyword_and_runtime_capability_note(self) -> None:
        llm = _FakeLlmClient([{"title": "画面识别", "body": "已通过截屏查看当前画面。", "need_screen": False}])
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)

        frame = _make_re4_frame("43300", 1103)
        self.assertFalse(frame.capabilities.screen_capture)

        ans = await agent.ask(
            GuideRequest(game_id="re4_remake", question="screen", screen_mode="auto"),
            frame,
        )
        self.assertTrue(ans.used_screen)
        self.assertEqual(ans.screen_trigger_reason, "visual_cue")
        user_parts = llm.calls[0][-1]["content"]
        self.assertIsInstance(user_parts, list)
        self.assertIn("[RUNTIME SCREEN CAPTURE CAPABILITY]", user_parts[0]["text"])

    def test_hud_overlay_themes_and_window_anchoring_offscreen(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        hud = HudOverlayWindow()
        catalog = discover_manifests()
        win_rect = (100, 80, 1060, 620)  # simulated small windowed game viewport (960x540)

        for gid, info in catalog.items():
            manifest = info.get("manifest") or {}
            ui_theme = info.get("ui_theme") or {}
            hud.apply_theme(gid, ui_theme, display_name=manifest.get("display_name"))
            hud.render_hint(
                HudHint(
                    game_id=gid,
                    hint_level="approach",
                    title="测试指引",
                    body="验证小窗口模式下 HUD 自动锚定在游戏画面内。",
                    direction_deg=-64.4,
                ),
                used_screen=True,
                missables=["防漏提醒测试"],
                zone_label="测试区域",
            )
            placed = hud.reposition_to_target(rect_override=win_rect)
            self.assertGreaterEqual(placed.left(), win_rect[0])
            self.assertGreaterEqual(placed.top(), win_rect[1])
            self.assertLessEqual(placed.right(), win_rect[2])
            self.assertLessEqual(placed.bottom(), win_rect[3])

            expected_anchor = (ui_theme.get("overlay") or {}).get("preferred_anchor", "top_right")
            if "left" in expected_anchor:
                self.assertLess(placed.center().x(), (win_rect[0] + win_rect[2]) // 2)
            else:
                self.assertGreater(placed.center().x(), (win_rect[0] + win_rect[2]) // 2)
        hud.hide()

    def test_hud_app_controller_init_and_shutdown_offscreen(self) -> None:
        app = QApplication.instance() or QApplication([])
        controller = HudAppController(
            app=app,
            server_url="http://127.0.0.1:17899",
            initial_game_id="re4_remake",
        )
        self.assertIsNotNone(controller.hud)
        self.assertIsNotNone(controller.hotkey_mgr)
        controller.shutdown()

    def test_hotkey_fallback_edge_trigger(self) -> None:
        fired: list[str] = []
        mgr = Win32HotkeyManager(fired.append)
        mgr._fallback_bindings = {"progressive_guide": (MOD_ALT, ord("G"))}
        mgr._fallback_pressed = {"progressive_guide": False}

        pressed_flag = {"down": False}

        def probe(_m, _v):
            return pressed_flag["down"]

        self.assertEqual(mgr.poll_fallback_hotkeys(probe), [])
        pressed_flag["down"] = True
        self.assertEqual(mgr.poll_fallback_hotkeys(probe), ["progressive_guide"])
        # Holding down must NOT re-trigger
        self.assertEqual(mgr.poll_fallback_hotkeys(probe), [])
        # Release then press again triggers a second time
        pressed_flag["down"] = False
        self.assertEqual(mgr.poll_fallback_hotkeys(probe), [])
        pressed_flag["down"] = True
        self.assertEqual(mgr.poll_fallback_hotkeys(probe), ["progressive_guide"])
        self.assertEqual(fired, ["progressive_guide", "progressive_guide"])

    async def test_progressive_bundle_single_call_and_anti_spoiler(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "direction_deg": -64.4,
                    "missables": ["离开农场前打掉 5 个蓝色徽章"],
                    "direction": {"title": "风车方向", "body": "往左前方风车谷仓推进。"},
                    "approach": {"title": "风车思路", "body": "从谷仓后梯上二楼进风车塔取齿轮。"},
                    "walkthrough": {
                        "title": "风车步骤",
                        "body": "1. 绕到谷仓背面爬梯子上二楼。\n2. 进风车塔取木质齿轮装回一楼。",
                        "source_ref": "RE4 Remake Chapter 1 Puzzles",
                    },
                }
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        frame = _make_re4_frame("43300", 1103)
        bundle = await agent.ask_progressive_bundle(
            GuideRequest(game_id="re4_remake", question="下一步怎么走？", screen_mode="always"),
            frame,
        )
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(cap.capture_calls, 1)
        self.assertTrue(bundle.used_screen)
        self.assertIsNone(bundle.tiers["direction"].hud_hint.source_ref)
        self.assertIsNone(bundle.tiers["approach"].hud_hint.source_ref)
        self.assertEqual(bundle.tiers["walkthrough"].hud_hint.source_ref, "RE4 Remake Chapter 1 Puzzles")
        prompt_text = llm.calls[0][-1]["content"][0]["text"]
        self.assertNotIn("re4_remake_ch2_factory_stealth_knife", prompt_text)

    def test_hud_countdown_bar_and_3s_fade_out(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        hud = HudOverlayWindow()
        hidden_events: list[bool] = []
        hud.became_hidden.connect(lambda: hidden_events.append(True))

        for lvl, expected_ttl in (("direction", 14.0), ("approach", 14.0), ("walkthrough", 22.0)):
            hud.render_hint(
                HudHint(
                    game_id="re4_remake",
                    hint_level=lvl,  # type: ignore[arg-type]
                    title=f"{lvl} 标题",
                    body="测试倒计时光柱与最后3秒渐隐。\n第二行内容用于验证高度计算。",
                    direction_deg=-64.4,
                ),
                used_screen=True,
            )
            self.assertTrue(hud._show_ttl_bar)
            self.assertAlmostEqual(hud._ttl_total_ms, expected_ttl * 1000.0, places=1)
            end = hud._ttl_end_mono
            # Halfway through TTL -> bar ~0.5, full opacity
            hud._update_ttl(end - expected_ttl / 2.0)
            self.assertAlmostEqual(hud._ttl_ratio, 0.5, places=2)
            self.assertAlmostEqual(hud.windowOpacity(), 0.98, places=2)
            # At 1.5s remaining -> opacity ~0.49 (50% of 0.98)
            hud._update_ttl(end - 1.5)
            self.assertAlmostEqual(hud.windowOpacity(), 0.49, places=2)

        # Expire -> hides and emits became_hidden
        hud._update_ttl(hud._ttl_end_mono + 0.1)
        self.assertFalse(hud.isVisible())
        self.assertFalse(hud._show_ttl_bar)
        self.assertEqual(len(hidden_events), 1)

    def test_alt_g_cache_switch_while_visible_and_reset_after_hide(self) -> None:
        app = QApplication.instance() or QApplication([])
        controller = HudAppController(
            app=app,
            server_url="http://127.0.0.1:17899",
            initial_game_id="re4_remake",
        )
        dispatched: list[str] = []
        controller._dispatch_progressive_bundle = lambda *, game_id: dispatched.append(game_id)  # type: ignore[method-assign]

        # 1st Alt+G when hidden -> dispatches fresh bundle request
        controller._handle_hotkey_action("progressive_guide")
        self.assertEqual(dispatched, ["re4_remake"])

        # Simulate bundle response arriving
        controller._on_bundle_finished(
            {
                "game_id": "re4_remake",
                "session_id": "re4_remake",
                "used_screen": True,
                "capture_info": {"saved_path": "fake.jpg"},
                "llm_metrics": {"latency_ms": 1200, "total_tokens": 3000},
                "context_summary": {"zone_display_name": "农场"},
                "tiers": {
                    "direction": {
                        "hud_hint": {"game_id": "re4_remake", "hint_level": "direction", "title": "L1标题", "body": "L1正文"},
                        "missables": [],
                        "follow_up_prompt": "下一步",
                    },
                    "approach": {
                        "hud_hint": {"game_id": "re4_remake", "hint_level": "approach", "title": "L2标题", "body": "L2正文"},
                        "missables": [],
                        "follow_up_prompt": "下一步",
                    },
                    "walkthrough": {
                        "hud_hint": {"game_id": "re4_remake", "hint_level": "walkthrough", "title": "L3标题", "body": "L3正文"},
                        "missables": [],
                        "follow_up_prompt": None,
                    },
                },
            }
        )
        self.assertTrue(controller.hud.isVisible())
        self.assertEqual(controller._cached_tier_idx, 0)

        # 2nd and 3rd Alt+G while visible -> instant cache switch, NO new dispatch
        controller._handle_hotkey_action("progressive_guide")
        self.assertEqual(controller._cached_tier_idx, 1)
        self.assertEqual(controller.hud._title_label.text(), "L2标题")
        self.assertEqual(len(dispatched), 1)

        controller._handle_hotkey_action("progressive_guide")
        self.assertEqual(controller._cached_tier_idx, 2)
        self.assertEqual(controller.hud._title_label.text(), "L3标题")
        self.assertEqual(len(dispatched), 1)

        # When HUD disappears -> cache clears -> next Alt+G dispatches fresh L1 bundle
        controller.hud._update_ttl(controller.hud._ttl_end_mono + 0.1)
        self.assertIsNone(controller._cached_bundle)
        controller._handle_hotkey_action("progressive_guide")
        self.assertEqual(len(dispatched), 2)
        controller.shutdown()


class TestProgressiveServerEndpoints(HttpTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._fake_llm = _FakeLlmClient(
            [
                {
                    "direction_deg": -64.4,
                    "missables": ["农场 5 个蓝色徽章"],
                    "direction": {"title": "风车方向", "body": "向左前方风车谷仓前进。"},
                    "approach": {"title": "风车思路", "body": "谷仓二楼可进风车塔取齿轮。"},
                    "walkthrough": {"title": "风车步骤", "body": "1. 上二楼拿齿轮。\n2. 装回一楼拉杆。", "source_ref": "RE4 Ch1"},
                }
            ]
        )
        self._fake_cap = _FakeScreenCapture(captures_dir=tmp_path / "caps")
        self._agent = LlmGuideAgent(
            FileKnowledgeEngine(),
            self._fake_llm,
            self._fake_cap,
            corrections_log_path=tmp_path / "corrections.jsonl",
        )
        return create_app(guide_agent=self._agent, screen_capture=self._fake_cap)

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def test_progressive_and_guide_log_server_endpoints(self) -> None:
        frame_dict = _make_re4_frame("43300", 1103).model_dump(mode="json")
        await self.client.post("/api/v1/telemetry", json=frame_dict)

        async with self.client.ws_connect("/ws/stream") as ws:
            init_msg = await ws.receive_json()
            self.assertEqual(init_msg["type"], "telemetry")

            prog_resp = await self.client.post(
                "/api/v1/guide/progressive",
                json={"game_id": "re4_remake", "screen_mode": "always", "source": "hud_hotkey"},
            )
            self.assertEqual(prog_resp.status, 200)
            bundle = await prog_resp.json()
            self.assertIn("direction", bundle["tiers"])
            self.assertIn("approach", bundle["tiers"])
            self.assertIn("walkthrough", bundle["tiers"])

            ws_log1 = await ws.receive_json()
            self.assertEqual(ws_log1["type"], "guide_log")
            self.assertFalse(ws_log1["payload"]["cached"])

            log_resp = await self.client.post(
                "/api/v1/guide/log",
                json={
                    "source": "hud_hotkey",
                    "game_id": "re4_remake",
                    "hint_level": "approach",
                    "title": "风车思路",
                    "body": "谷仓二楼可进风车塔取齿轮。",
                    "cached": True,
                },
            )
            self.assertEqual(log_resp.status, 200)
            ws_log2 = await ws.receive_json()
            self.assertEqual(ws_log2["type"], "guide_log")
            self.assertTrue(ws_log2["payload"]["cached"])
            self.assertEqual(ws_log2["payload"]["hint_level"], "approach")


class TestEnemyTacticsAndHudPanel(unittest.TestCase):
    def test_enemy_tactics_live_match_and_anti_spoiler(self) -> None:
        engine = FileKnowledgeEngine()
        raw_alive = {
            "timestamp": "2026-11-28T05:36:30Z",
            "stage_id": "40200",
            "stage_name": "st40_200",
            "position": {"x": 19.859, "y": 0.568, "z": 1.470},
            "heading_yaw_deg": -29.5,
            "camera": {"position": {"x": 21.45, "y": 2.22, "z": 1.12}, "yaw_deg": 89.97, "pitch_deg": -5.6},
            "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
            "objective": {"purpose_id": 1104, "purpose_text": "抵御围攻"},
            "nearby_enemies": [
                {
                    "kind_id": 200003,
                    "kind_name": "ch1_d1z1",
                    "position": {"x": 16.109, "y": -0.084, "z": -2.305},
                    "distance": 5.36,
                    "health": 10000,
                    "max_health": 10000,
                    "is_dead": False,
                    "is_alert": True,
                }
            ],
        }
        alive_frame = Re4RemakeAdapter().transform(raw_alive)

        ctx_l1 = engine.build_context(alive_frame, query="怎么过围攻", hint_level="direction")
        self.assertEqual(len(ctx_l1["matched_enemies"]), 1)
        e1 = ctx_l1["matched_enemies"][0]
        self.assertEqual(e1["enemy_id"], "re4_enemy_salvador")
        self.assertEqual(e1["match_source"], "live_nearby")
        self.assertIsNotNone(e1["live_status"]["direction_label"])
        self.assertEqual(e1["attack_patterns"], [])
        self.assertIsNone(e1["source_ref"])

        ctx_l2 = engine.build_context(alive_frame, query="怎么过围攻", hint_level="approach")
        e2 = ctx_l2["matched_enemies"][0]
        self.assertGreater(len(e2["attack_patterns"]), 0)
        self.assertGreater(len(e2["weak_points"]), 0)
        self.assertIsNone(e2["source_ref"])

        ctx_l3 = engine.build_context(alive_frame, query="怎么过围攻", hint_level="walkthrough")
        e3 = ctx_l3["matched_enemies"][0]
        self.assertIsNotNone(e3["source_ref"])

        # Dead ch1_d1z1 must NOT auto-trigger without explicit query
        raw_dead = dict(raw_alive)
        raw_dead["nearby_enemies"] = [dict(raw_alive["nearby_enemies"][0], health=0, is_dead=True)]
        dead_frame = Re4RemakeAdapter().transform(raw_dead)
        ctx_dead = engine.build_context(dead_frame, query="怎么过围攻", hint_level="approach")
        self.assertEqual(ctx_dead["matched_enemies"], [])

        # Chapter 1 hard anti-spoiler gate: querying Ch6/Ch16 bosses must NOT unlock them
        ctx_spoiler = engine.build_context(dead_frame, query="门德斯 萨德勒怎么打", hint_level="walkthrough")
        self.assertEqual(ctx_spoiler["matched_enemies"], [])

    def test_farm_brute_shared_kind_and_vlm_detected_fallback(self) -> None:
        engine = FileKnowledgeEngine()
        # Farm Brute uses shared kind_name="ch1_c0z0" with high max_health (5040) alongside regular villagers (540)
        raw_farm = {
            "timestamp": "2026-11-28T05:57:46Z",
            "stage_id": "43300",
            "stage_name": "st43_300",
            "position": {"x": -220.0, "y": 5.0, "z": 35.0},
            "heading_yaw_deg": 0.0,
            "camera": {"position": {"x": -220.0, "y": 6.5, "z": 33.5}, "yaw_deg": 0.0, "pitch_deg": 0.0},
            "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
            "objective": {"purpose_id": 1105, "purpose_text": "前往湖畔"},
            "nearby_enemies": [
                {
                    "kind_id": 200000,
                    "kind_name": "ch1_c0z0",
                    "position": {"x": -220.0, "y": 5.0, "z": 37.0},
                    "distance": 2.0,
                    "health": 540,
                    "max_health": 540,
                    "is_dead": False,
                    "is_alert": True,
                },
                {
                    "kind_id": 200000,
                    "kind_name": "ch1_c0z0",
                    "position": {"x": -218.0, "y": 5.0, "z": 39.0},
                    "distance": 4.47,
                    "health": 4000,
                    "max_health": 5040,
                    "is_dead": False,
                    "is_alert": True,
                },
            ],
        }
        farm_frame = Re4RemakeAdapter().transform(raw_farm)
        ctx_l1 = engine.build_context(farm_frame, query="怎么打", hint_level="direction")
        self.assertEqual(len(ctx_l1["matched_enemies"]), 1)
        brute = ctx_l1["matched_enemies"][0]
        self.assertEqual(brute["enemy_id"], "re4_enemy_brute")
        self.assertEqual(brute["match_source"], "live_nearby")
        self.assertEqual(brute["live_status"]["max_health"], 5040)
        self.assertEqual(brute["attack_patterns"], [])

        ctx_l2 = engine.build_context(farm_frame, query="怎么打", hint_level="approach")
        self.assertGreater(len(ctx_l2["matched_enemies"][0]["attack_patterns"]), 0)

        # Regular villager alone (max_health=540) must NOT match Brute
        raw_villager_only = dict(raw_farm)
        raw_villager_only["nearby_enemies"] = [raw_farm["nearby_enemies"][0]]
        ctx_villager = engine.build_context(Re4RemakeAdapter().transform(raw_villager_only), query="下一步", hint_level="approach")
        self.assertEqual(ctx_villager["matched_enemies"], [])

        # Dead Brute must NOT auto-match
        raw_dead_brute = dict(raw_farm)
        raw_dead_brute["nearby_enemies"] = [dict(raw_farm["nearby_enemies"][1], health=0, is_dead=True)]
        ctx_dead_brute = engine.build_context(Re4RemakeAdapter().transform(raw_dead_brute), query="下一步", hint_level="approach")
        self.assertEqual(ctx_dead_brute["matched_enemies"], [])

    def test_vlm_detected_enemy_ids_hydration_and_anti_spoiler(self) -> None:
        async def _run() -> None:
            llm = _FakeLlmClient(
                [
                    {
                        "direction_deg": 12.0,
                        "detected_enemy_ids": ["re4_enemy_brute", "re4_boss_saddler"],
                        "missables": ["离开农场前打掉 5 个蓝色徽章"],
                        "direction": {"title": "注意绕背", "body": "牛头蛮兵正在正面逼近，先拉开距离。"},
                        "approach": {"title": "风筝与躲避", "body": "利用门口或障碍物绕背处理。"},
                        "walkthrough": {"title": "农场绕战", "body": "1. 退入木屋门口拉扯。\n2. 绕过后再去风车二楼。", "source_ref": "RE4 Ch1"},
                    }
                ]
            )
            cap = _FakeScreenCapture()
            agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
            empty_farm_frame = _make_re4_frame("43300", 1105)
            bundle = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="面前怎么打？", screen_mode="always"),
                empty_farm_frame,
            )
            l1_tactics = bundle.tiers["direction"].enemy_tactics
            l2_tactics = bundle.tiers["approach"].enemy_tactics
            l3_tactics = bundle.tiers["walkthrough"].enemy_tactics
            self.assertEqual([c.enemy_id for c in l1_tactics], ["re4_enemy_brute"])
            self.assertEqual(l1_tactics[0].status_tag, "画面识别")
            self.assertEqual(l1_tactics[0].attack_patterns, [])
            self.assertIsNone(l1_tactics[0].source_ref)
            self.assertGreater(len(l2_tactics[0].attack_patterns), 0)
            self.assertIsNone(l2_tactics[0].source_ref)
            self.assertIsNotNone(l3_tactics[0].source_ref)
            self.assertEqual(bundle.tiers["direction"].missables, [])
            self.assertEqual(bundle.tiers["approach"].missables, [])
            self.assertEqual(bundle.tiers["walkthrough"].missables, [])

        asyncio.run(_run())

    def test_hud_enemy_tactics_panel_rendering_offscreen(self) -> None:
        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        hud = HudOverlayWindow()
        hud.render_hint(
            HudHint(
                game_id="re4_remake",
                hint_level="approach",
                title="村庄围攻战",
                body="先进入右前方双层木屋二楼取枪。",
                direction_deg=54.3,
            ),
            used_screen=True,
            missables=["农场 5 个蓝色徽章"],
            enemy_tactics=[
                {
                    "enemy_id": "re4_enemy_salvador",
                    "name": "电锯村民（萨尔瓦多医生）",
                    "tier": "elite",
                    "status_tag": "HP 100%",
                    "weak_points": ["头部硬直点", "闪光弹/红桶"],
                    "attack_patterns": ["持锯疾跑冲刺", "横向挥锯"],
                    "recommended_tools": ["闪光手榴弹", "W-870 霰弹枪"],
                    "strategy": "匕首格挡或闪光弹打断后接体术。",
                }
            ],
        )
        self.assertTrue(hud._enemy_label.isVisible())
        self.assertFalse(hud._missables_label.isVisible())
        self.assertNotIn("°", hud._title_label.text())
        self.assertEqual(hud._title_label.text(), "村庄围攻战")
        self.assertTrue(hud._compass.isVisible())
        placed = hud.reposition_to_target(rect_override=(50, 50, 1010, 590))
        self.assertLessEqual(placed.bottom(), 590)

        hud.render_hint(
            HudHint(
                game_id="re4_remake",
                hint_level="direction",
                title="无精英场景",
                body="继续往前推进。",
            ),
            missables=["农场 5 个蓝色徽章"],
            enemy_tactics=[],
        )
        self.assertFalse(hud._enemy_label.isVisible())
        self.assertTrue(hud._missables_label.isVisible())
        hud.hide()

    def test_no_raw_coords_or_degrees_in_prompt_and_enemy_card_status(self) -> None:
        async def _run() -> None:
            llm = _FakeLlmClient(
                [
                    {
                        "target_poi_id": "poi_ch1_farm_windmill",
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {
                            "title": "向风车方向（约 64°）",
                            "body": "朝左前方 64° 前往风车二楼（坐标约 65.9, 6.7, -78.0）。",
                        },
                        "approach": {"title": "思路", "body": "绕到谷仓后方爬梯子上二楼。"},
                        "walkthrough": {"title": "步骤", "body": "1. 上二楼拿齿轮。", "source_ref": "RE4 Ch1"},
                    }
                ]
            )
            cap = _FakeScreenCapture()
            agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
            raw_farm = {
                "timestamp": "2026-11-28T08:42:00Z",
                "stage_id": "43300",
                "stage_name": "st43_300",
                "position": {"x": 51.9, "y": 3.26, "z": -79.38},
                "heading_yaw_deg": 0.0,
                "camera": {"position": {"x": 51.39, "y": 5.10, "z": -77.86}, "yaw_deg": 0.0},
                "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
                "objective": {"purpose_id": 1105, "purpose_text": "前往湖畔"},
                "nearby_enemies": [
                    {
                        "kind_id": 200000,
                        "kind_name": "ch1_c0z0",
                        "position": {"x": 55.0, "y": 3.26, "z": -75.0},
                        "distance": 5.36,
                        "health": 2520,
                        "max_health": 5040,
                        "is_dead": False,
                        "is_alert": True,
                    }
                ],
            }
            frame = Re4RemakeAdapter().transform(raw_farm)
            bundle = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="怎么走？", screen_mode="never"),
                frame,
            )
            prompt_text = llm.calls[0][-1]["content"]
            self.assertNotIn("relative_bearing_deg", prompt_text)
            self.assertNotIn("51.9", prompt_text)
            l1 = bundle.tiers["direction"]
            self.assertIsNotNone(l1.hud_hint.direction_deg)
            self.assertNotIn("°", l1.hud_hint.title)
            self.assertNotIn("°", l1.hud_hint.body)
            self.assertNotIn("65.9", l1.hud_hint.body)
            self.assertEqual(l1.enemy_tactics[0].status_tag, "HP 50%")

        asyncio.run(_run())

    def test_collectibles_navigation_dynamic_and_alt_h_suppression(self) -> None:
        engine = FileKnowledgeEngine()
        pack = engine.load_pack("re4_remake")

        def _make_farm_collectibles_frame(
            px: float,
            py: float,
            pz: float,
            cam_yaw_raw: float,
            *,
            health_ratio: float = 0.9,
            inventory: list[dict] | None = None,
            weapons: list[dict] | None = None,
        ) -> object:
            raw: dict = {
                "timestamp": "2026-11-28T08:45:00Z",
                "stage_id": "43300",
                "stage_name": "st43_300",
                "position": {"x": px, "y": py, "z": pz},
                "heading_yaw_deg": 0.0,
                "health": int(round(health_ratio * 1000)),
                "max_health": 1000,
                "health_ratio": health_ratio,
                "camera": {"position": {"x": px, "y": py + 1.5, "z": pz}, "yaw_deg": cam_yaw_raw},
                "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
                "objective": {"purpose_id": 1105, "purpose_text": "前往湖畔"},
                "world_items": {
                    "nearby_items": [
                        {"item_id": 120814400, "name": "老式烟斗", "count": 1, "stage_id": 43300, "position": {"x": 0.0, "y": 0.0, "z": 10.0}, "distance": 10.0},
                        {"item_id": 120812800, "name": "萤石发饰", "count": 1, "stage_id": 43310, "position": {"x": 0.0, "y": 5.0, "z": 10.0}, "distance": 11.2},
                        {"item_id": 120830400, "name": "红宝石", "count": 1, "stage_id": 43310, "position": {"x": 0.0, "y": 0.0, "z": 12.0}, "distance": 12.0},
                        {"item_id": 120801600, "name": "珍珠吊坠", "count": 1, "stage_id": 43300, "position": {"x": 26.4, "y": 3.7, "z": -70.4}, "distance": 30.0},
                        {"item_id": 120803200, "name": "脏臭的珍珠吊坠", "count": 1, "stage_id": 43300, "position": {"x": 26.4, "y": 3.7, "z": -70.4}, "distance": 30.0},
                        {"item_id": 112800000, "name": "手枪弹药", "count": 10, "stage_id": 43310, "position": {"x": 0.0, "y": 0.0, "z": 5.0}, "distance": 5.0},
                        {"item_id": 114400000, "name": "绿色草药", "count": 1, "stage_id": 43300, "position": {"x": 0.0, "y": 0.0, "z": 6.0}, "distance": 6.0},
                    ]
                },
                "collectibles": {
                    "stage_remaining_blue_coins": [
                        {"detected": False, "stage_id": 43300},
                        {"detected": False, "stage_id": 43300},
                        {"detected": False, "stage_id": 43300},
                    ],
                    "stage_remaining_castellans": [],
                },
            }
            if inventory is not None:
                raw["inventory"] = inventory
            if weapons is not None:
                raw["weapons"] = weapons
            return Re4RemakeAdapter().transform(raw)

        # Facing north_+z (raw camera yaw=-180 -> world_yaw=0): items at (0,0,10) are 正前方
        frame_front = _make_farm_collectibles_frame(0.0, 0.0, 0.0, -180.0)
        snap1 = build_collectible_navigation(
            frame_front,
            pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
        )
        names1 = [it.name for it in snap1.items]
        self.assertEqual(set(names1), {"老式烟斗", "萤石发饰", "珍珠吊坠"})
        self.assertNotIn("红宝石", names1)  # sellable gems split out to Alt+G valuable supplies
        self.assertNotIn("脏臭的珍珠吊坠", names1)
        self.assertNotIn("手枪弹药", names1)
        self.assertNotIn("绿色草药", names1)
        self.assertEqual(snap1.counters[0].remaining_count, 3)
        pipe1 = next(it for it in snap1.items if it.name == "老式烟斗")
        hairpin1 = next(it for it in snap1.items if it.name == "萤石发饰")
        self.assertEqual(pipe1.direction_label, "正前方")
        self.assertEqual(hairpin1.vertical_label, "上方")

        # Turn camera 90° right (raw camera yaw=+90 -> world_yaw=-90): target at +Z is now 左侧
        frame_turned = _make_farm_collectibles_frame(0.0, 0.0, 0.0, 90.0)
        snap2 = build_collectible_navigation(
            frame_turned,
            pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
        )
        pipe2 = next(it for it in snap2.items if it.name == "老式烟斗")
        self.assertEqual(pipe2.direction_label, "左侧")

        # Move within 2.5m proximity zone -> 就在附近
        frame_close = _make_farm_collectibles_frame(0.0, 0.0, 8.5, -180.0)
        snap3 = build_collectible_navigation(
            frame_close,
            pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
        )
        pipe3 = next(it for it in snap3.items if it.name == "老式烟斗")
        self.assertTrue(pipe3.is_nearby)
        self.assertEqual(pipe3.direction_label, "就在附近")
        self.assertEqual(pipe3.arrow, "◎")

        # Controller Alt+H toggle opens left HUD (pure arrows, no Chinese direction words)
        app = QApplication.instance() or QApplication([])
        controller = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
        controller._on_telemetry(frame_front.model_dump(mode="json"))
        controller._handle_hotkey_action("toggle_collectibles")
        self.assertTrue(controller.collectibles_hud.isVisible())
        col_html = controller.collectibles_hud._list_label.text()
        self.assertIn("↑", col_html)
        self.assertIn("↑ 上", col_html)
        self.assertNotIn("正前方", col_html)
        self.assertNotIn("右前方", col_html)
        self.assertNotIn("红宝石", col_html)
        col_rect = controller.collectibles_hud.reposition_to_target(rect_override=(100, 80, 1060, 620))
        self.assertLess(col_rect.center().x(), 580)

        # While Alt+H is open:
        # - L1/L2 missables hide special collectibles while keeping valuables + supplies (with valuable first when stocked)
        controller.hud.render_hint(
            HudHint(game_id="re4_remake", hint_level="direction", title="风车指引", body="往风车推进。"),
            missables=["农场 5 个蓝色徽章"],
            live_frame=frame_front,
            supplies_nav=controller._compute_supplies_snapshot(),
            collectibles_nav=controller._compute_collectibles_snapshot(),
            hide_collectible_missables=True,
        )
        miss_l1 = controller.hud._missables_label.text()
        self.assertTrue(controller.hud._missables_label.isVisible())
        self.assertIn("红宝石", miss_l1)
        self.assertIn("绿色草药", miss_l1)
        self.assertIn("手枪弹药", miss_l1)
        self.assertNotIn("老式烟斗", miss_l1)
        self.assertNotIn("↑", miss_l1)

        # - L3 missables use clean header 防漏 · 物资 (no 拾取即消) and show valuable + supply nav even with Alt+H open
        controller.hud.render_hint(
            HudHint(game_id="re4_remake", hint_level="walkthrough", title="风车步骤", body="1. 进谷仓。"),
            missables=["农场 5 个蓝色徽章"],
            live_frame=frame_front,
            supplies_nav=controller._compute_supplies_snapshot(),
            collectibles_nav=controller._compute_collectibles_snapshot(),
            hide_collectible_missables=True,
        )
        miss_l3_open = controller.hud._missables_label.text()
        self.assertIn("防漏 · 物资:", miss_l3_open)
        self.assertNotIn("拾取即消", miss_l3_open)
        self.assertIn("[贵重] 红宝石", miss_l3_open)
        self.assertIn("绿色草药", miss_l3_open)
        self.assertIn("↑ 6m", miss_l3_open)
        self.assertNotIn("老式烟斗", miss_l3_open)

        # Closing Alt+H restores special collectibles in L3 missables
        controller._handle_hotkey_action("toggle_collectibles")
        self.assertFalse(controller.collectibles_hud.isVisible())
        miss_l3_closed = controller.hud._missables_label.text()
        self.assertIn("红宝石", miss_l3_closed)
        self.assertIn("绿色草药", miss_l3_closed)
        self.assertIn("老式烟斗", miss_l3_closed)
        self.assertIn("蓝色徽章", miss_l3_closed)
        controller.shutdown()

    def test_valuable_split_and_state_aware_supply_priority(self) -> None:
        from games.re4_remake.adapter import (
            _analyze_re4_supply_priorities,
            _classify_re4_item_kind,
            _detect_re4_low_supply_kinds,
        )

        # Standard repeatable gems / spinels / bullion / ores -> "valuable" (Alt+G)
        for val_id in (
            120800000,  # 尖晶石
            120830400,  # 红宝石
            120832000,  # 祖母绿
            120833600,  # 蓝宝石
            120835200,  # 黄钻石
            120838400,  # 亚历山大石
            120840000,  # 金条
            120843200,  # 金砖
            120849600,  # 水晶矿石
            120857600,  # 红色线柱石
        ):
            self.assertEqual(_classify_re4_item_kind(val_id), "valuable")

        # Unique / rare / boss-drop / bounty items -> "treasure" (Alt+H)
        for tr_id in (
            120812800,  # 萤石发饰
            122404800,  # 高贵的王冠
            120851200,  # 华丽的甲虫
            120852800,  # 门德斯的义眼
            277083456,  # 金壳鸡蛋
        ):
            self.assertEqual(_classify_re4_item_kind(tr_id), "treasure")

        # Recipe-only warped inventory with healthy HP must NOT mark healing/ammo scarce
        self.assertEqual(
            _detect_re4_low_supply_kinds(
                {"health_ratio": 0.95, "inventory": [{"item_id": 124321600, "name": "配方：手枪弹药", "count": 1}]}
            ),
            [],
        )

        # Healthy + adequate supplies with handgun only (no shotgun/SMG) -> no urgent flags, unowned ammo deprioritized
        low_kinds, urgent_ids, deprio_ids = _analyze_re4_supply_priorities(
            {
                "health_ratio": 0.95,
                "inventory": [
                    {"item_id": 274835456, "name": "SG-09 R", "count": 1},
                    {"item_id": 114416000, "name": "急救喷雾", "count": 2},
                    {"item_id": 112800000, "name": "手枪弹药", "count": 10},
                ],
                "weapons": [
                    {
                        "item_id": 274835456,
                        "name": "SG-09 R",
                        "ammo_id": 112800000,
                        "ammo_loaded": 12,  # 12 loaded + 10 in case = 22 > 15 -> NOT scarce!
                        "ammo_in_case": 10,
                    }
                ],
            }
        )
        self.assertEqual(low_kinds, [])
        self.assertEqual(urgent_ids, [])
        self.assertIn("112803200", deprio_ids)  # 霰弹枪弹药 deprioritized
        self.assertIn("112806400", deprio_ids)  # 冲锋枪弹药 deprioritized
        self.assertNotIn("112800000", deprio_ids)

        pack = FileKnowledgeEngine().load_pack("re4_remake")

        def _supply_names(
            hp_ratio: float,
            inv: list[dict] | None = None,
            weapons: list[dict] | None = None,
        ) -> list[str]:
            raw: dict = {
                "timestamp": "2026-11-28T11:20:00Z",
                "stage_id": "47200",
                "stage_name": "st47_200",
                "position": {"x": 0.0, "y": 3.0, "z": 0.0},
                "heading_yaw_deg": 0.0,
                "health_ratio": hp_ratio,
                "camera": {"position": {"x": 0.0, "y": 4.5, "z": 0.0}, "yaw_deg": -180.0},
                "world_items": {
                    "nearby_items": [
                        {"item_id": 112803200, "name": "霰弹枪弹药", "count": 3, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 3.0}, "distance": 3.0},
                        {"item_id": 112806400, "name": "冲锋枪弹药", "count": 20, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 3.5}, "distance": 3.5},
                        {"item_id": 112800000, "name": "手枪弹药", "count": 10, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 4.0}, "distance": 4.0},
                        {"item_id": 112804800, "name": "步枪弹药", "count": 5, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 4.5}, "distance": 4.5},
                        {"item_id": 114400000, "name": "绿色草药", "count": 1, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 5.0}, "distance": 5.0},
                        {"item_id": 117600000, "name": "火药", "count": 5, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 8.0}, "distance": 8.0},
                        {"item_id": 120800000, "name": "尖晶石", "count": 1, "stage_id": 47200, "position": {"x": 0.0, "y": 3.0, "z": 12.0}, "distance": 12.0},
                    ]
                },
            }
            if inv is not None:
                raw["inventory"] = inv
            if weapons is not None:
                raw["weapons"] = weapons
            frame = Re4RemakeAdapter().transform(raw)
            snap = build_supply_navigation(
                frame,
                pack.config.supply_kinds,
                kind_labels=pack.config.collectible_kind_labels,
                zone_names=pack.config.zone_names,
                zone_group_divisor=pack.config.zone_group_divisor,
                max_items=8,
                valuable_kinds=pack.config.valuable_kinds,
            )
            return [it.name for it in snap.items]

        # 1) Well-stocked with Handgun + Rifle ONLY (no shotgun/SMG):
        #    尖晶石 (#1) > owned ammo/healing > 火药 > unowned 霰弹枪弹药 & 冲锋枪弹药 (bottom!)
        names_stocked = _supply_names(
            0.95,
            [
                {"item_id": 274835456, "name": "SG-09 R", "count": 1},
                {"item_id": 275475456, "name": "SR M1903", "count": 1},
                {"item_id": 114416000, "name": "急救喷雾", "count": 2},
                {"item_id": 112800000, "name": "手枪弹药", "count": 20},
                {"item_id": 112804800, "name": "步枪弹药", "count": 8},
            ],
            [
                {"item_id": 274835456, "name": "SG-09 R", "ammo_id": 112800000, "ammo_loaded": 10, "ammo_in_case": 20},
                {"item_id": 275475456, "name": "SR M1903", "ammo_id": 112804800, "ammo_loaded": 5, "ammo_in_case": 8},
            ],
        )
        self.assertEqual(names_stocked[0], "尖晶石")
        self.assertLess(names_stocked.index("步枪弹药"), names_stocked.index("火药"))
        self.assertLess(names_stocked.index("火药"), names_stocked.index("霰弹枪弹药"))
        self.assertLess(names_stocked.index("火药"), names_stocked.index("冲锋枪弹药"))

        # 2) Low on Handgun ammo (4+6=10 <= 15), stocked on Rifle (5+10=15 > 6), NO shotgun/SMG:
        #    ONLY 手枪弹药 overtakes 尖晶石; 步枪弹药 stays behind 尖晶石; 霰弹/冲锋 remain below 火药
        names_low_handgun = _supply_names(
            0.95,
            [
                {"item_id": 274835456, "name": "SG-09 R", "count": 1},
                {"item_id": 275475456, "name": "SR M1903", "count": 1},
                {"item_id": 114416000, "name": "急救喷雾", "count": 2},
                {"item_id": 112800000, "name": "手枪弹药", "count": 6},
                {"item_id": 112804800, "name": "步枪弹药", "count": 10},
            ],
            [
                {"item_id": 274835456, "name": "SG-09 R", "ammo_id": 112800000, "ammo_loaded": 4, "ammo_in_case": 6},
                {"item_id": 275475456, "name": "SR M1903", "ammo_id": 112804800, "ammo_loaded": 5, "ammo_in_case": 10},
            ],
        )
        self.assertEqual(names_low_handgun[0], "手枪弹药")
        self.assertEqual(names_low_handgun[1], "尖晶石")
        self.assertLess(names_low_handgun.index("尖晶石"), names_low_handgun.index("步枪弹药"))
        self.assertLess(names_low_handgun.index("火药"), names_low_handgun.index("霰弹枪弹药"))
        self.assertLess(names_low_handgun.index("火药"), names_low_handgun.index("冲锋枪弹药"))

        # 3) Low HP -> 绿色草药 overtakes 尖晶石
        self.assertEqual(_supply_names(0.35)[0], "绿色草药")

    def test_blue_medallions_with_3d_position_and_all_chapter_anti_spoiler(self) -> None:
        raw_medallions = {
            "timestamp": "2026-11-28T09:50:00Z",
            "stage_id": "43300",
            "stage_name": "st43_300",
            "position": {"x": 50.0, "y": 3.0, "z": -60.0},
            "heading_yaw_deg": 0.0,
            "camera": {"position": {"x": 50.0, "y": 4.5, "z": -62.0}, "yaw_deg": -180.0},
            "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
            "objective": {"purpose_id": 1105, "purpose_text": "前往湖畔"},
            "collectibles": {
                "stage_remaining_blue_coins": [
                    {"id": 1001, "stage_id": 43300, "detected": False, "position": {"x": 50.0, "y": 3.5, "z": -58.2}},
                    {"id": 1002, "stage_id": 43300, "detected": False, "position": {"x": 40.0, "y": 7.0, "z": -60.0}},
                ],
                "stage_remaining_castellans": [
                    {"id": 2001, "stage_id": 43400, "detected": False, "position": {"x": 180.0, "y": 0.0, "z": -110.0}},
                ],
            },
        }
        frame = Re4RemakeAdapter().transform(raw_medallions)
        pack = FileKnowledgeEngine().load_pack("re4_remake")
        snap = build_collectible_navigation(
            frame,
            pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
        )
        # Same-zone medallions (43300) appear with 3D direction; cross-zone castellan (43400) is filtered out
        self.assertEqual(len(snap.items), 2)
        self.assertEqual(snap.counters, [])
        close_med = next(it for it in snap.items if it.item_id == "1001")
        far_med = next(it for it in snap.items if it.item_id == "1002")
        self.assertTrue(close_med.is_nearby)
        self.assertEqual(close_med.direction_label, "就在附近")
        self.assertEqual(far_med.direction_label, "右侧")
        self.assertEqual(far_med.vertical_label, "上方")

        # Anti-spoiler: querying "蓝色徽章" in Ch1 must NOT return Ch3/Ch7/Ch9/Ch14/Ch15 medallion cards
        engine = FileKnowledgeEngine()
        ch1_ctx = engine.build_context(frame, query="蓝色徽章 位置", hint_level="walkthrough")
        ch1_ids = {c["card_id"] for c in ch1_ctx["matched_cards"]}
        self.assertIn("re4_remake_ch1_farm_blue_medallions_quest", ch1_ids)
        self.assertNotIn("re4_remake_ch3_quarry_blue_request", ch1_ids)
        self.assertNotIn("re4_remake_ch7_blue_medallion_3_quest", ch1_ids)

        # In Ch3, Quarry/Fish Farm medallion card unlocks
        raw_ch3 = dict(raw_medallions, stage_id="45302", stage_name="st45_302")
        raw_ch3["campaign"] = {"chapter_number": 3, "difficulty_label": "标准"}
        ch3_ctx = engine.build_context(Re4RemakeAdapter().transform(raw_ch3), query="蓝色徽章 采石场", hint_level="approach")
        ch3_ids = {c["card_id"] for c in ch3_ctx["matched_cards"]}
        self.assertIn("re4_remake_ch3_quarry_blue_request", ch3_ids)

    def test_bella_sisters_zone_disambiguation_over_salvador(self) -> None:
        engine = FileKnowledgeEngine()
        raw_ch6 = {
            "timestamp": "2026-11-28T10:53:36Z",
            "stage_id": "47200",
            "stage_name": "st47_200",
            "position": {"x": 149.158, "y": 2.790, "z": -219.275},
            "heading_yaw_deg": 0.0,
            "camera": {"position": {"x": 149.0, "y": 4.3, "z": -221.0}, "yaw_deg": -180.0},
            "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
            "objective": {"purpose_id": 6001, "purpose_text": "突破关隘"},
            "nearby_enemies": [
                {
                    "kind_id": 200003,
                    "kind_name": "ch1_d1z1",
                    "position": {"x": 151.0, "y": 2.8, "z": -214.0},
                    "distance": 5.58,
                    "health": 6000,
                    "max_health": 6000,
                    "is_dead": False,
                    "is_alert": True,
                },
                {
                    "kind_id": 200003,
                    "kind_name": "ch1_d1z1",
                    "position": {"x": 152.5, "y": 2.8, "z": -213.0},
                    "distance": 7.09,
                    "health": 6000,
                    "max_health": 6000,
                    "is_dead": False,
                    "is_alert": True,
                },
            ],
        }
        ctx = engine.build_context(Re4RemakeAdapter().transform(raw_ch6), query="怎么打", hint_level="approach")
        self.assertEqual([e["enemy_id"] for e in ctx["matched_enemies"]], ["re4_enemy_bella_sisters"])
        self.assertEqual(ctx["matched_enemies"][0]["live_status"]["alive_count"], 2)
        self.assertEqual(ctx["zone_display_name"], "关隘检查站")

        cards = LlmGuideAgent._build_enemy_tactic_cards(ctx["matched_enemies"], "approach")
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0].enemy_id, "re4_enemy_bella_sisters")
        self.assertEqual(cards[0].status_tag, "×2 · HP 100%")

        # When 1 sister dies, the remaining sister still matches Bella Sisters cleanly without count prefix
        raw_ch6_one = dict(raw_ch6)
        raw_ch6_one["nearby_enemies"] = [raw_ch6["nearby_enemies"][0], dict(raw_ch6["nearby_enemies"][1], health=0, is_dead=True)]
        ctx_one = engine.build_context(Re4RemakeAdapter().transform(raw_ch6_one), query="怎么打", hint_level="approach")
        cards_one = LlmGuideAgent._build_enemy_tactic_cards(ctx_one["matched_enemies"], "approach")
        self.assertEqual(cards_one[0].enemy_id, "re4_enemy_bella_sisters")
        self.assertEqual(cards_one[0].status_tag, "HP 100%")

        # Village Square (40200) still matches Dr. Salvador cleanly
        raw_ch1 = dict(raw_ch6, stage_id="40200", stage_name="st40_200")
        raw_ch1["campaign"] = {"chapter_number": 1, "difficulty_label": "标准"}
        raw_ch1["nearby_enemies"] = [raw_ch6["nearby_enemies"][0]]
        ctx_ch1 = engine.build_context(Re4RemakeAdapter().transform(raw_ch1), query="怎么打", hint_level="approach")
        self.assertEqual([e["enemy_id"] for e in ctx_ch1["matched_enemies"]], ["re4_enemy_salvador"])

    def test_alt_g_inline_live_spatial_tokens_and_pickup_update(self) -> None:
        async def _run() -> None:
            def _make_gate_raw(
                *,
                px: float,
                pz: float,
                cam_yaw_raw: float,
                crank_present: bool = True,
                herb_present: bool = True,
            ) -> dict:
                items = []
                if crank_present:
                    items.append(
                        {
                            "item_id": 119246400,
                            "name": "关隘大门摇柄",
                            "count": 1,
                            "stage_id": 47200,
                            "position": {"x": 0.0, "y": 3.0, "z": 10.0},
                            "distance": 10.0,
                        }
                    )
                if herb_present:
                    items.append(
                        {
                            "item_id": 114400000,
                            "name": "绿色草药",
                            "count": 1,
                            "stage_id": 47200,
                            "position": {"x": -4.0, "y": 5.5, "z": 4.0},
                            "distance": 6.0,
                        }
                    )
                return {
                    "timestamp": "2026-11-28T11:10:10Z",
                    "stage_id": "47200",
                    "stage_name": "st47_200",
                    "position": {"x": px, "y": 3.0, "z": pz},
                    "heading_yaw_deg": 0.0,
                    "camera": {"position": {"x": px, "y": 4.5, "z": pz}, "yaw_deg": cam_yaw_raw},
                    "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
                    "objective": {"purpose_id": 6001, "purpose_text": "突破关隘"},
                    "world_items": {"nearby_items": items},
                }

            llm = _FakeLlmClient(
                [
                    {
                        "target_poi_id": "live:119246400",
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {
                            "title": "先探前方区域",
                            "body": "往前方木屋附近推进 {{loc:live:119246400}} 找开门方法。",
                        },
                        "approach": {
                            "title": "摇柄路线",
                            "body": "先找到关隘大门摇柄，拿到后立刻往出口拉扯。",
                        },
                        "walkthrough": {
                            "title": "关隘开门步骤",
                            "body": "1. 前往拾取关隘大门摇柄 {{loc:live:119246400}} 并装回机关。",
                            "source_ref": "RE4 Ch6",
                        },
                    }
                ]
            )
            frame1 = Re4RemakeAdapter().transform(_make_gate_raw(px=0.0, pz=0.0, cam_yaw_raw=-180.0))
            agent = LlmGuideAgent(FileKnowledgeEngine(), llm, _FakeScreenCapture())
            bundle = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="never"),
                frame1,
            )

            # Prompt hides ordinary herbs from main poi_match while keeping key_item crank
            prompt_text = llm.calls[0][-1]["content"]
            self.assertIn("119246400", prompt_text)
            self.assertNotIn("114400000", prompt_text)

            # L1 strips any leaked {{loc:...}} tokens while preserving compass target_poi_id
            l1 = bundle.tiers["direction"]
            self.assertIsNone(l1.body_template)
            self.assertNotIn("{{loc:", l1.hud_hint.body)
            self.assertNotIn("↑", l1.hud_hint.body)
            self.assertEqual(bundle.target_poi_id, "live:119246400")

            # L2 automatically injects live {{loc:<key_item>}} when LLM omits it
            l2 = bundle.tiers["approach"]
            self.assertIsNotNone(l2.body_template)
            self.assertIn("{{loc:live:119246400}}", l2.body_template or "")
            self.assertIn("↑ 10m", l2.hud_hint.body)

            l3 = bundle.tiers["walkthrough"]
            self.assertEqual(l3.hud_hint.body, "1. 前往拾取关隘大门摇柄 ↑ 10m 并装回机关。")
            self.assertIsNotNone(l3.body_template)
            self.assertIn("live:119246400", bundle.spatial_anchors)

            app = QApplication.instance() or QApplication([])
            controller = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
            controller._on_telemetry(frame1.model_dump(mode="json"))
            controller._on_bundle_finished(bundle.model_dump(mode="json"))
            # L1 renders clean macro body without inline spatial arrows, while compass still points
            self.assertNotIn("↑ 10m", controller.hud._body_label.text())
            self.assertAlmostEqual(controller.hud._compass._bearing_deg, 0.0, places=1)

            controller._handle_hotkey_action("progressive_guide")  # L2
            self.assertIn(">↑ 10m</b> ", controller.hud._body_label.text())

            controller._handle_hotkey_action("progressive_guide")  # L3
            self.assertIn(" <b ", controller.hud._body_label.text())
            self.assertIn(">↑ 10m</b> ", controller.hud._body_label.text())
            self.assertIn("绿色草药", controller.hud._missables_label.text())
            self.assertNotIn("拾取即消", controller.hud._missables_label.text())

            # Rotate camera 90° right -> crank moves to 左侧 ← 10m, compass bearing updates
            frame2 = Re4RemakeAdapter().transform(_make_gate_raw(px=0.0, pz=0.0, cam_yaw_raw=90.0))
            controller._on_telemetry(frame2.model_dump(mode="json"))
            self.assertIn(">← 10m</b> ", controller.hud._body_label.text())
            self.assertAlmostEqual(controller.hud._compass._bearing_deg, -90.0, places=1)

            # Move within 2.5m -> inline token turns into ◎ 就在附近
            frame3 = Re4RemakeAdapter().transform(_make_gate_raw(px=0.0, pz=8.5, cam_yaw_raw=-180.0))
            controller._on_telemetry(frame3.model_dump(mode="json"))
            self.assertIn(">◎ 就在附近</b> ", controller.hud._body_label.text())

            # Pick up crank AND green herb -> inline flips to ✓ 已拾取 and L3 supply missables vanishes
            frame4 = Re4RemakeAdapter().transform(
                _make_gate_raw(px=0.0, pz=9.8, cam_yaw_raw=-180.0, crank_present=False, herb_present=False)
            )
            controller._on_telemetry(frame4.model_dump(mode="json"))
            self.assertIn(">✓ 已拾取</b> ", controller.hud._body_label.text())
            self.assertFalse(controller.hud._missables_label.isVisible())
            controller.shutdown()

        asyncio.run(_run())

    def test_ch6_subzone_fallback_ashley_card_and_no_valuable_l2_leak(self) -> None:
        engine = FileKnowledgeEngine()
        pack = engine.load_pack("re4_remake")

        # 1) Sub-zone exact mapping + same-group fallback (never raw st47_199)
        self.assertEqual(
            resolve_zone_display_name("47101", pack.config.zone_names, pack.config.zone_group_divisor, "st47_101"),
            "村落山道营地",
        )
        self.assertEqual(
            resolve_zone_display_name("47102", pack.config.zone_names, pack.config.zone_group_divisor, "st47_102"),
            "村落山道木屋",
        )
        self.assertEqual(
            resolve_zone_display_name("47199", pack.config.zone_names, pack.config.zone_group_divisor, "st47_199"),
            "村落山道",
        )

        # 2) Partner-aware card injection & Chapter 6 story node matching
        def _make_ch6_raw(*, has_partner: bool, zone_id: str = "47101") -> dict:
            return {
                "timestamp": "2026-11-28T13:06:00Z",
                "stage_id": zone_id,
                "stage_name": f"st{zone_id[:2]}_{zone_id[2:]}",
                "position": {"x": 10.0, "y": 2.0, "z": 10.0},
                "heading_yaw_deg": 0.0,
                "camera": {"position": {"x": 10.0, "y": 3.5, "z": 10.0}, "yaw_deg": -180.0},
                "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
                "objective": {"purpose_id": 6000, "purpose_text": ""},
                "partner": (
                    {"found": True, "kind_id": 1001, "kind_name": "艾什莉", "position": {"x": 9.0, "y": 2.0, "z": 11.0}, "distance": 1.4}
                    if has_partner
                    else {"found": False}
                ),
                "world_items": {
                    "nearby_items": [
                        {"item_id": 120835200, "name": "黄钻石", "count": 1, "stage_id": 47101, "position": {"x": 10.0, "y": 7.0, "z": 21.0}, "distance": 11.0},
                        {"item_id": 114400000, "name": "绿色草药", "count": 1, "stage_id": 47101, "position": {"x": 12.0, "y": 2.0, "z": 12.0}, "distance": 2.8},
                    ]
                },
            }

        frame_partner = Re4RemakeAdapter().transform(_make_ch6_raw(has_partner=True, zone_id="47101"))
        ctx_partner = engine.build_context(frame_partner, query="怎么配合推进？", hint_level="approach")
        matched_ids = {c["card_id"] for c in ctx_partner["matched_cards"]}
        self.assertIn("re4_ch5_ashley_commands", matched_ids)
        self.assertIn("re4_remake_ch6_village_road_camp_ambush", matched_ids)
        self.assertEqual(ctx_partner["zone_display_name"], "村落山道营地")
        self.assertIsNotNone(ctx_partner["active_story_node"])
        self.assertEqual(ctx_partner["active_story_node"]["node_id"], "re4_remake_ch6_2301_mountain_ambush")

        frame_solo = Re4RemakeAdapter().transform(_make_ch6_raw(has_partner=False, zone_id="47101"))
        ctx_solo = engine.build_context(frame_solo, query="怎么配合推进？", hint_level="approach")
        self.assertNotIn("re4_ch5_ashley_commands", {c["card_id"] for c in ctx_solo["matched_cards"]})

        # HUD controller telemetry updates localized subzone label even for unmapped 47199
        app = QApplication.instance() or QApplication([])
        controller = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
        controller._on_telemetry(Re4RemakeAdapter().transform(_make_ch6_raw(has_partner=True, zone_id="47199")).model_dump(mode="json"))
        self.assertEqual(controller._last_zone_label, "村落山道")
        controller.shutdown()

        # 3) Non-progression live items (黄钻石) MUST NOT leak into L2 spatial anchors/body
        async def _check_bundle() -> None:
            llm = _FakeLlmClient(
                [
                    {
                        "target_poi_id": None,
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {"title": "沿营地北侧突围", "body": "带着艾什莉向营地北侧大门移动。"},
                        "approach": {"title": "切换松开稳步推进", "body": "该区没有储物柜，先让艾什莉保持松开再清理窄口村民。"},
                        "walkthrough": {"title": "营地突围步骤", "body": "1. 切换松开。\n2. 从北侧拉闸门离开。", "source_ref": "RE4 Ch6"},
                    }
                ]
            )
            agent = LlmGuideAgent(engine, llm, _FakeScreenCapture())
            bundle = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="never"),
                frame_partner,
            )
            self.assertNotIn("live:120835200", bundle.spatial_anchors)
            self.assertNotIn("黄钻石", bundle.tiers["approach"].hud_hint.body)
            self.assertEqual(bundle.tiers["approach"].hud_hint.body, "该区没有储物柜，先让艾什莉保持松开再清理窄口村民。")

        asyncio.run(_check_bundle())

    def test_p0_ch6_brute_ambient_filter_and_smart_vlm_preview(self) -> None:
        from unittest.mock import patch

        engine = FileKnowledgeEngine()

        # 1) Ch6 Brute (ch1_c8z0, max_health=6000) + purpose_id=2301 + ambient ch8_g3z0 filtering
        raw_ch6 = {
            "timestamp": "2026-11-28T13:39:53Z",
            "stage_id": "47101",
            "stage_name": "st47_101",
            "position": {"x": 77.9, "y": 7.97, "z": -196.96},
            "heading_yaw_deg": -119.5,
            "camera": {"position": {"x": 78.5, "y": 9.7, "z": -194.9}, "yaw_deg": 8.5},
            "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
            "objective": {"purpose_id": 2301, "purpose_text": "逃离村庄"},
            "partner": {"found": True, "kind_id": 200030, "kind_name": "ch2_a1z0", "position": {"x": 79.5, "y": 7.98, "z": -196.4}, "distance": 1.76},
            "nearby_enemies": [
                {
                    "kind_id": 200010,
                    "kind_name": "ch1_c8z0",
                    "position": {"x": 80.36, "y": 7.97, "z": -180.5},
                    "distance": 16.64,
                    "health": 6000,
                    "max_health": 6000,
                    "is_dead": False,
                    "is_alert": True,
                },
                {
                    "kind_id": 200000,
                    "kind_name": "ch1_c0z0",
                    "position": {"x": 73.4, "y": 16.5, "z": -218.8},
                    "distance": 23.89,
                    "health": 648,
                    "max_health": 648,
                    "is_dead": False,
                    "is_alert": True,
                },
                {
                    "kind_id": 81105,
                    "kind_name": "ch8_g3z0",
                    "position": {"x": 75.0, "y": 8.0, "z": -190.0},
                    "distance": 7.5,
                    "health": 1200,
                    "max_health": 1200,
                    "is_dead": False,
                    "is_alert": False,
                },
            ],
        }
        frame_ch6 = Re4RemakeAdapter().transform(raw_ch6)
        hostile_names = [e.name for e in frame_ch6.entities.nearby_hostiles]
        self.assertEqual(hostile_names, ["ch1_c8z0", "ch1_c0z0"])
        self.assertIsNotNone(frame_ch6.extensions.get("ambient_creatures"))
        self.assertEqual(frame_ch6.extensions["ambient_creatures"][0]["name"], "ch8_g3z0")

        ctx_ch6 = engine.build_context(frame_ch6, query="怎么推进", hint_level="approach")
        self.assertEqual(ctx_ch6["active_story_node"]["node_id"], "re4_remake_ch6_2301_mountain_ambush")
        self.assertIn("re4_remake_ch6_village_road_camp_ambush", {c["card_id"] for c in ctx_ch6["matched_cards"]})
        self.assertEqual([e["enemy_id"] for e in ctx_ch6["matched_enemies"]], ["re4_enemy_brute"])

        # In Ch10, ch1_c8z0 still maps to Brute (not Novistador), while ch1_d2z0 maps to Novistador
        raw_ch10 = dict(raw_ch6, stage_id="54400", stage_name="st54_400")
        raw_ch10["campaign"] = {"chapter_number": 10, "difficulty_label": "标准"}
        raw_ch10["nearby_enemies"] = [raw_ch6["nearby_enemies"][0]]
        ctx_ch10_brute = engine.build_context(Re4RemakeAdapter().transform(raw_ch10), query="怎么打", hint_level="approach")
        self.assertEqual([e["enemy_id"] for e in ctx_ch10_brute["matched_enemies"]], ["re4_enemy_brute"])

        raw_ch10_novi = dict(raw_ch10)
        raw_ch10_novi["nearby_enemies"] = [
            {
                "kind_id": 200004,
                "kind_name": "ch1_d2z0",
                "position": {"x": 80.0, "y": 8.0, "z": -182.0},
                "distance": 12.0,
                "health": 500,
                "max_health": 500,
                "is_dead": False,
                "is_alert": True,
            }
        ]
        ctx_ch10_novi = engine.build_context(Re4RemakeAdapter().transform(raw_ch10_novi), query="怎么打", hint_level="approach")
        self.assertEqual([e["enemy_id"] for e in ctx_ch10_novi["matched_enemies"]], ["re4_enemy_novistador"])

        # 2) Smart ask_progressive_bundle screen_mode="auto": skips screen when mapped, captures on knowledge_gap
        async def _check_smart_auto() -> None:
            llm_mapped = _FakeLlmClient(
                [
                    {
                        "target_poi_id": None,
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {"title": "方向", "body": "往北推进。"},
                        "approach": {"title": "思路", "body": "从谷仓上二楼取齿轮。"},
                        "walkthrough": {"title": "步骤", "body": "1. 上二楼。", "source_ref": "RE4 Ch1"},
                    }
                ]
            )
            cap_mapped = _FakeScreenCapture()
            agent_mapped = LlmGuideAgent(engine, llm_mapped, cap_mapped)
            bundle_mapped = await agent_mapped.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                _make_re4_frame("43300", 1105),
            )
            self.assertEqual(cap_mapped.capture_calls, 0)
            self.assertFalse(bundle_mapped.used_screen)

            llm_gap = _FakeLlmClient(
                [
                    {
                        "target_poi_id": None,
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {"title": "探索当前房间", "body": "结合画面寻找出口。"},
                        "approach": {"title": "观察机关", "body": "检查墙面符号或门锁。"},
                        "walkthrough": {"title": "通行步骤", "body": "1. 先检查主通道。", "source_ref": None},
                    }
                ]
            )
            cap_gap = _FakeScreenCapture()
            agent_gap = LlmGuideAgent(engine, llm_gap, cap_gap)
            unmapped_frame = Re4RemakeAdapter().transform(
                {
                    "timestamp": "2026-11-28T13:40:00Z",
                    "stage_id": "59999",
                    "stage_name": "st59_999",
                    "position": {"x": 20.7, "y": 24.9, "z": -3.4},
                    "heading_yaw_deg": 0.0,
                    "campaign": {"chapter_number": 8, "difficulty_label": "标准"},
                    "objective": {"purpose_id": 8999, "purpose_text": "未知区域"},
                }
            )
            bundle_gap = await agent_gap.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                unmapped_frame,
            )
            self.assertEqual(cap_gap.capture_calls, 1)
            self.assertTrue(bundle_gap.used_screen)
            self.assertEqual(bundle_gap.screen_trigger_reason, "knowledge_gap")

        asyncio.run(_check_smart_auto())

        # 3) Show the local preview immediately while fetching one customized bundle.
        app = QApplication.instance() or QApplication([])
        controller = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
        controller._loop = type("_DummyLoop", (), {"is_running": lambda _self: False})()  # type: ignore[assignment]
        controller._on_telemetry(frame_ch6.model_dump(mode="json"))

        dispatched_ai = []

        def _fake_submit(coro, _loop):
            if coro.cr_code.co_name == "_post_guide":
                dispatched_ai.append(coro.cr_frame.f_locals["endpoint"])
            coro.close()

        with patch("core.hud_overlay.asyncio.run_coroutine_threadsafe", side_effect=_fake_submit):
            controller._handle_hotkey_action("progressive_guide")
            self.assertTrue(controller._request_in_flight)
            self.assertTrue(controller.hud.isVisible())
            self.assertEqual(controller._cached_tier_idx, 0)
            self.assertEqual(controller.hud._title_label.text(), "山路伏击与秘藏")
            self.assertEqual(controller._last_altg_hint["title"], "山路伏击与秘藏")
            self.assertEqual(dispatched_ai, ["progressive"])
            body = controller.hud._body_label.text()
            tailored = copy.deepcopy(controller._preview_bundle)
            for level, tier in tailored["tiers"].items():
                tier["hud_hint"].update(title="定制" + level, body="新路线")
            controller._on_turn_event(controller._turn, "bundle", tailored)
            self.assertFalse(controller._request_in_flight)
            self.assertEqual(controller.hud._title_label.text(), "山路伏击与秘藏")
            self.assertEqual(controller.hud._body_label.text(), body)
            for level in ("approach", "walkthrough", "direction"):
                controller._handle_hotkey_action("progressive_guide")
                self.assertEqual(controller.hud._title_label.text(), "定制" + level)
            self.assertEqual(dispatched_ai, ["progressive"])

            controller._clear_bundle()
            controller._handle_hotkey_action("progressive_guide")
            controller._handle_hotkey_action("progressive_guide")
            preview = controller._preview_bundle
            controller._on_turn_event(controller._turn, "error", "offline")
            self.assertIs(controller._cached_bundle, preview)
            self.assertEqual(controller._cached_tier_idx, 1)
            self.assertNotEqual(controller.hud._title_label.text(), "请求失败")

            # Unmapped area with empty local knowledge falls back to AI progressive endpoint
            unmapped_hud_frame = Re4RemakeAdapter().transform(
                {
                    "timestamp": "2026-11-28T13:40:00Z",
                    "stage_id": "59999",
                    "stage_name": "st59_999",
                    "position": {"x": 20.7, "y": 24.9, "z": -3.4},
                    "heading_yaw_deg": 0.0,
                    "campaign": {"chapter_number": 8, "difficulty_label": "标准"},
                    "objective": {"purpose_id": 8999, "purpose_text": "未知区域"},
                }
            )
            controller._on_telemetry(unmapped_hud_frame.model_dump(mode="json"))
            self.assertIsNone(controller._last_altg_hint)
            dispatched_ai.clear()
            controller._handle_hotkey_action("progressive_guide")
            self.assertTrue(controller._request_in_flight)
            self.assertEqual(len(dispatched_ai), 1)
        controller.shutdown()

    def test_pickup_invalidates_inflight_preview_and_late_bundle(self):
        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.Win32HotkeyManager.reload", return_value={}), \
             patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            c = HudAppController(app, "http://127.0.0.1", "re4_remake")
        self.addCleanup(c.shutdown)
        frame = _make_re4_frame("40200", 1105)
        frame.region.chapter = 1
        frame.capabilities.entities = False
        c._on_telemetry(frame.model_dump(mode="json"))
        c._loop = Mock()
        with patch("core.hud_overlay.asyncio.run_coroutine_threadsafe",
                   side_effect=lambda coro, _: coro.close()):
            c._handle_hotkey_action("progressive_guide")
            old_turn, old_preview = c._turn, c._preview_bundle
            self.assertIn("W-870", c.hud._active_raw_body)
            frame.extensions["owned_item_ids"] = ["274995456"]
            c._on_telemetry(frame.model_dump(mode="json"))
            c._on_turn_event(old_turn, "bundle", old_preview)
            self.assertIsNone(c._cached_bundle)
            c._handle_hotkey_action("progressive_guide")
            self.assertTrue(c._request_in_flight)
            self.assertIn("水井", c.hud._active_raw_body)
            self.assertNotIn("W-870", str(c._preview_bundle["tiers"]))
        c._loop = None

    def test_voice_interrupt_boundaries_and_manual_cancel(self):
        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.Win32HotkeyManager.reload", return_value={}), \
             patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            c = HudAppController(app, "http://127.0.0.1", "re4_remake")
        self.addCleanup(c.shutdown)
        c._loop = Mock()
        frame = _make_re4_frame("40200", 1103).model_dump(mode="json")
        frame["region"]["chapter"] = 1
        c._on_telemetry(frame)
        with patch.object(c._voice, "cancel") as cancel, patch.object(c._voice, "start"):
            c._voice_active = True
            for zone, objective, combat in [(40210, 1104, True), (40200, 1105, False)]:
                frame["region"]["zone_id"] = zone
                frame["objective"]["current_id"] = objective
                frame["session"]["in_combat"] = combat
                c._cached_bundle = {}
                c._on_telemetry(frame)
                c._on_event({"type": "OBJECTIVE_CHANGED"})
                self.assertIsNone(c._cached_bundle)
                self.assertTrue(c._voice_active)
                cancel.assert_not_called()
            for field, value in [("zone_id", 40300), ("chapter", 2), ("game_id", "other")]:
                c._voice_active = True
                (frame if field == "game_id" else frame["region"])[field] = value
                c._on_telemetry(frame)
                cancel.assert_called_once()
                self.assertFalse(c._voice_active)
                cancel.reset_mock()
            c._voice_active = True
            c._handle_hotkey_action("voice_assistant")
            cancel.assert_called_once()
            self.assertTrue(c._voice_active)
            c._handle_hotkey_action("fade_hint")
            self.assertEqual(cancel.call_count, 2)
            self.assertFalse(c._voice_active)
        c._loop = None

    def test_dedup_ghost_partner_ch2_factory_and_ch6_subzones(self) -> None:
        engine = FileKnowledgeEngine()

        # 1) Warping from Ch6 (chapter=6) to Ch2 Factory (44200) leaves ghost partner at 47101 (356m away)
        raw_warp_factory = {
            "timestamp": "2026-11-28T14:14:58Z",
            "stage_id": "44200",
            "stage_name": "st44_200",
            "position": {"x": 12.948, "y": -1.120, "z": 176.989},
            "heading_yaw_deg": 0.0,
            "camera": {"position": {"x": 12.9, "y": 0.5, "z": 175.0}, "yaw_deg": -180.0},
            "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
            "objective": {"purpose_id": 2301, "purpose_text": "逃离村庄"},
            "partner": {
                "found": True,
                "kind_id": 200030,
                "kind_name": "ch2_a1z0",
                "stage_id": 47101,
                "position": {"x": 83.4, "y": 8.0, "z": -174.0},
                "distance": 356.51,
            },
        }
        frame_warp = Re4RemakeAdapter().transform(raw_warp_factory)
        self.assertEqual(frame_warp.entities.allies, [])

        ctx_warp = engine.build_context(frame_warp, query="接下来怎么走", hint_level="approach")
        self.assertEqual(ctx_warp["active_story_node"]["node_id"], "re4_remake_ch2_1202_factory_escape")
        warp_card_ids = [c["card_id"] for c in ctx_warp["matched_cards"]]
        self.assertIn("re4_remake_ch2_factory_stealth_knife", warp_card_ids)
        self.assertNotIn("re4_ch5_ashley_commands", warp_card_ids)

        # 2) Ch1 anti-spoiler MUST still block Ch2 Factory even if stage_id=44200
        raw_ch1_spoiler = dict(raw_warp_factory)
        raw_ch1_spoiler["campaign"] = {"chapter_number": 1, "difficulty_label": "标准"}
        raw_ch1_spoiler["objective"] = {"purpose_id": 1103, "purpose_text": "前往湖畔"}
        raw_ch1_spoiler["partner"] = {"found": False}
        ctx_ch1_block = engine.build_context(
            Re4RemakeAdapter().transform(raw_ch1_spoiler),
            query="废弃工厂",
            hint_level="walkthrough",
        )
        self.assertNotIn("re4_remake_ch2_factory_stealth_knife", [c["card_id"] for c in ctx_ch1_block["matched_cards"]])
        if ctx_ch1_block["active_story_node"] is not None:
            self.assertNotEqual(ctx_ch1_block["active_story_node"]["node_id"], "re4_remake_ch2_1202_factory_escape")

        # 3) Ch6 47101 (camp) vs 47102 (upper shack + gate) sub-zone separation
        def _ch6_subzone(zid: str, pos: dict[str, float]) -> object:
            return Re4RemakeAdapter().transform(
                {
                    "timestamp": "2026-11-28T14:15:00Z",
                    "stage_id": zid,
                    "stage_name": f"st{zid[:2]}_{zid[2:]}",
                    "position": pos,
                    "heading_yaw_deg": 0.0,
                    "camera": {"position": {"x": pos["x"], "y": pos["y"] + 1.5, "z": pos["z"]}, "yaw_deg": -180.0},
                    "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
                    "objective": {"purpose_id": 2301, "purpose_text": "逃离村庄"},
                    "partner": {
                        "found": True,
                        "kind_id": 200030,
                        "kind_name": "ch2_a1z0",
                        "stage_id": int(zid),
                        "position": pos,
                        "distance": 1.8,
                    },
                }
            )

        ctx_47101 = engine.build_context(
            _ch6_subzone("47101", {"x": 80.368, "y": 7.988, "z": -185.124}),
            query="怎么走",
            hint_level="approach",
        )
        self.assertEqual(ctx_47101["active_story_node"]["node_id"], "re4_remake_ch6_2301_mountain_ambush")
        self.assertIn("re4_remake_ch6_village_road_camp_ambush", {c["card_id"] for c in ctx_47101["matched_cards"]})
        self.assertIn("poi_ch6_camp_arena", [p["poi_id"] for p in ctx_47101["poi_match"]["nearby_pois"]])

        ctx_47102 = engine.build_context(
            _ch6_subzone("47102", {"x": 98.415, "y": 7.996, "z": -233.344}),
            query="怎么走",
            hint_level="approach",
        )
        self.assertEqual(ctx_47102["active_story_node"]["node_id"], "re4_remake_ch6_2301_mountain_ambush")
        ctx_47102_cids = {c["card_id"] for c in ctx_47102["matched_cards"]}
        self.assertTrue(
            "re4_remake_ch6_shack_chalice_atonement" in ctx_47102_cids
            or "re4_remake_ch6_mutated_villager_shack" in ctx_47102_cids
        )
        self.assertNotEqual(ctx_47102["matched_cards"][0]["card_id"], "re4_remake_ch6_village_road_camp_ambush")
        self.assertIn("poi_ch6_upper_shack_gate", [p["poi_id"] for p in ctx_47102["poi_match"]["nearby_pois"]])

        # 4) mechanic-only match (re4_ch5_ashley_commands) must NOT block knowledge_gap VLM capture
        async def _check_mechanic_does_not_block_vlm() -> None:
            llm = _FakeLlmClient(
                [
                    {
                        "target_poi_id": None,
                        "direction_deg": None,
                        "detected_enemy_ids": [],
                        "missables": [],
                        "direction": {"title": "沿未知区域往前", "body": "穿过前方通道继续推进。"},
                        "approach": {"title": "观察门锁", "body": "注意通道尽头机关与敌人动向。"},
                        "walkthrough": {"title": "探索步骤", "body": "1. 清理杂兵。\n2. 从出口门离开。", "source_ref": None},
                    }
                ]
            )
            cap = _FakeScreenCapture()
            agent = LlmGuideAgent(engine, llm, cap)
            unmapped_with_partner = Re4RemakeAdapter().transform(
                {
                    "timestamp": "2026-11-28T14:20:00Z",
                    "stage_id": "59999",
                    "stage_name": "st59_999",
                    "position": {"x": 20.7, "y": 24.9, "z": -3.4},
                    "heading_yaw_deg": 0.0,
                    "campaign": {"chapter_number": 8, "difficulty_label": "标准"},
                    "objective": {"purpose_id": 8999, "purpose_text": "未知区域"},
                    "partner": {
                        "found": True,
                        "kind_id": 200030,
                        "kind_name": "ch2_a1z0",
                        "stage_id": 59999,
                        "position": {"x": 21.0, "y": 24.9, "z": -4.0},
                        "distance": 1.8,
                    },
                }
            )
            ctx_unmapped = engine.build_context(unmapped_with_partner, query="怎么走", hint_level="approach")
            self.assertIn("re4_ch5_ashley_commands", [c["card_id"] for c in ctx_unmapped["matched_cards"]])
            bundle = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                unmapped_with_partner,
            )
            self.assertEqual(cap.capture_calls, 1)
            self.assertTrue(bundle.used_screen)
            self.assertEqual(bundle.screen_trigger_reason, "knowledge_gap")

        asyncio.run(_check_mechanic_does_not_block_vlm())

    def test_mendez_boss_post_siege_village_weapon_priority_and_no_l1_jump(self) -> None:
        from games.re4_remake.adapter import Re4RemakeAdapter

        engine = FileKnowledgeEngine()
        adapter = Re4RemakeAdapter()

        # 1) Mendez Phase 1 (ch1_f4z1) & Phase 2 (ch1_f5z1) in Ch6 47410 + Salvador (ch1_d1z1) in Ch1 40200
        for kind_id, kind_name in ((200020, "ch1_f4z1"), (200021, "ch1_f5z1")):
            raw_mendez = {
                "timestamp": "2026-11-28T22:53:30Z",
                "stage_id": "47410",
                "stage_name": "st47_410",
                "position": {"x": 115.0, "y": 5.0, "z": -315.0},
                "heading_yaw_deg": 0.0,
                "campaign": {"chapter_number": 6, "difficulty_label": "标准"},
                "objective": {"purpose_id": 2304, "purpose_text": "逃离屠宰场"},
                "nearby_enemies": [
                    {
                        "kind_id": kind_id,
                        "kind_name": kind_name,
                        "position": {"x": 115.0, "y": 5.0, "z": -305.0},
                        "distance": 10.0,
                        "health": 9000,
                        "max_health": 11000,
                        "is_dead": False,
                        "is_alert": True,
                    }
                ],
            }
            ctx_mendez = engine.build_context(adapter.transform(raw_mendez), query="怎么打门德斯", hint_level="approach")
            self.assertEqual([e["enemy_id"] for e in ctx_mendez["matched_enemies"]], ["re4_boss_mendez"])

        raw_salvador = {
            "timestamp": "2026-11-28T22:41:00Z",
            "stage_id": "40200",
            "stage_name": "st40_200",
            "position": {"x": -100.0, "y": 0.5, "z": -20.0},
            "heading_yaw_deg": 0.0,
            "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
            "objective": {"purpose_id": 1104, "purpose_text": "应对袭击"},
            "nearby_enemies": [
                {
                    "kind_id": 200003,
                    "kind_name": "ch1_d1z1",
                    "position": {"x": -95.0, "y": 0.5, "z": -18.0},
                    "distance": 5.4,
                    "health": 2500,
                    "max_health": 2500,
                    "is_dead": False,
                    "is_alert": True,
                }
            ],
        }
        ctx_salvador = engine.build_context(adapter.transform(raw_salvador), query="电锯人怎么打", hint_level="approach")
        self.assertEqual([e["enemy_id"] for e in ctx_salvador["matched_enemies"]], ["re4_enemy_salvador"])

        # 2) Post-siege Village Square (40200, objective 1105) matches village cleanup node, not Windmill gear
        raw_post_siege = {
            "timestamp": "2026-11-28T22:45:00Z",
            "stage_id": "40200",
            "stage_name": "st40_200",
            "position": {"x": -102.0, "y": 0.6, "z": -25.0},
            "heading_yaw_deg": 0.0,
            "health": 400,
            "max_health": 1000,
            "health_ratio": 0.4,
            "campaign": {"chapter_number": 1, "difficulty_label": "标准"},
            "objective": {"purpose_id": 1105, "purpose_text": "前往湖畔"},
            "world_items": {
                "nearby_items": [
                    {
                        "item_id": 274995456,
                        "name": "W-870 霰弹枪",
                        "count": 1,
                        "stage_id": 40200,
                        "distance": 26.0,
                        "position": {"x": -96.0, "y": 4.2, "z": -5.0},
                    },
                    {
                        "item_id": 120857600,
                        "name": "红色线柱石",
                        "count": 1,
                        "stage_id": 40200,
                        "distance": 8.0,
                        "position": {"x": -98.0, "y": 0.5, "z": -20.0},
                    },
                    {
                        "item_id": 114400000,
                        "name": "绿色草药",
                        "count": 1,
                        "stage_id": 40200,
                        "distance": 3.0,
                        "position": {"x": -100.0, "y": 0.5, "z": -23.0},
                    },
                    {
                        "item_id": 112800000,
                        "name": "手枪弹药",
                        "count": 10,
                        "stage_id": 40200,
                        "distance": 2.0,
                        "position": {"x": -101.0, "y": 0.5, "z": -24.0},
                    },
                ]
            },
        }
        frame_post_siege = adapter.transform(raw_post_siege)
        ctx_post = engine.build_context(frame_post_siege, query="接下来怎么走？", hint_level="walkthrough")
        self.assertEqual(ctx_post["active_story_node"]["node_id"], "re4_ch1_1105_village_cleanup")
        hints_dict = ctx_post["active_story_node"].get("hints") or {}
        combined_node_text = (
            str(ctx_post["active_story_node"].get("title") or "")
            + str(hints_dict.get("direction") or "")
            + str(hints_dict.get("approach") or "")
            + str(hints_dict.get("walkthrough") or "")
        )
        self.assertNotIn("木质齿轮", combined_node_text)
        self.assertNotIn("齿轮", combined_node_text)

        # 3) Uncollected weapon ranks #1 in supply nav (even when HP < 55%) and avoids duplicate under collectibles
        pack = engine.load_pack("re4_remake")
        sup_nav = build_supply_navigation(
            frame_post_siege,
            supply_kinds=pack.config.supply_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
            max_items=6,
            valuable_kinds=pack.config.valuable_kinds,
            priority_kinds=pack.config.priority_supply_kinds,
        )
        col_nav = build_collectible_navigation(
            frame_post_siege,
            collectible_kinds=pack.config.collectible_kinds,
            kind_labels=pack.config.collectible_kind_labels,
            zone_names=pack.config.zone_names,
            zone_group_divisor=pack.config.zone_group_divisor,
        )
        self.assertEqual(sup_nav.items[0].name, "W-870 霰弹枪")
        self.assertEqual(sup_nav.items[0].kind, "weapon")

        app = QApplication.instance() or QApplication([])
        _ = app
        hud_win = HudOverlayWindow()
        hud_win._valuable_kinds = {"valuable"}
        hud_win._priority_supply_kinds = {"weapon"}
        hud_win._active_hint_level = "direction"
        html_l1 = hud_win._format_missables_html(
            supplies_nav=sup_nav,
            collectibles_nav=col_nav,
            hide_collectible_missables=False,
        )
        self.assertIn("[武器] W-870 霰弹枪", html_l1)
        hud_win._active_hint_level = "walkthrough"
        html_l3 = hud_win._format_missables_html(
            supplies_nav=sup_nav,
            collectibles_nav=col_nav,
            hide_collectible_missables=False,
        )
        self.assertIn("防漏 · 物资:", html_l3)
        self.assertIn("[武器] W-870 霰弹枪", html_l3)
        special_section = html_l3.split("防漏 · 特殊收集:", 1)[1] if "防漏 · 特殊收集:" in html_l3 else ""
        self.assertNotIn("W-870 霰弹枪", special_section)
        hud_win.close()

        # 4) No mid-read L1 jump: AI bundle arrives while preview L1 is visible -> keeps L1 title/body, steps cleanly to L2
        ctrl = HudAppController(
            app=app,
            server_url="http://127.0.0.1:17899",
            initial_game_id="re4_remake",
        )
        try:
            ctrl._on_telemetry(frame_post_siege.model_dump(mode="json"))
            preview = ctrl._build_instant_local_bundle("re4_remake")
            self.assertIsNotNone(preview)
            ctrl._request_in_flight = True
            ctrl._desired_tier_idx = 0
            ctrl._preview_bundle = preview
            ctrl._render_bundle_tier(preview, "direction", 0, cached=True, log_switch=False)
            preview_title = ctrl.hud._title_label.text()
            preview_body = ctrl.hud._active_raw_body

            ai_bundle = {
                "game_id": "re4_remake",
                "session_id": "re4_remake",
                "tiers": {
                    "direction": {
                        "hud_hint": {
                            "game_id": "re4_remake",
                            "hint_level": "direction",
                            "title": "完全不同的AI标题",
                            "body": "AI重新措辞的完全不同L1正文。",
                            "direction_deg": 10.0,
                        },
                        "follow_up_prompt": "再按Alt+G查看AI L2",
                        "enemy_tactics": [
                            {
                                "enemy_id": "re4_enemy_salvador",
                                "name": "电锯村民",
                                "tier": "elite",
                                "strategy": "保持距离用霰弹枪打断前摇。",
                            }
                        ],
                        "missables": ["先拿W-870"],
                    },
                    "approach": {
                        "hud_hint": {
                            "game_id": "re4_remake",
                            "hint_level": "approach",
                            "title": "AI精修L2思路",
                            "body": "进木屋拿霰弹枪后再走东北门离开。",
                            "direction_deg": 15.0,
                        },
                        "follow_up_prompt": "再按Alt+G查看AI L3",
                        "enemy_tactics": [],
                        "missables": [],
                    },
                    "walkthrough": {
                        "hud_hint": {
                            "game_id": "re4_remake",
                            "hint_level": "walkthrough",
                            "title": "AI精修L3步骤",
                            "body": "1. 上二楼拿W-870。\n2. 走东北门前往农场。",
                            "direction_deg": 15.0,
                        },
                        "follow_up_prompt": None,
                        "enemy_tactics": [],
                        "missables": [],
                    },
                },
                "context_summary": {"zone_display_name": "村庄广场"},
                "llm_metrics": {"latency_ms": 3200, "total_tokens": 2100},
            }
            ctrl._on_bundle_finished(ai_bundle)
            self.assertEqual(ctrl.hud._title_label.text(), preview_title)
            self.assertEqual(ctrl.hud._active_raw_body, preview_body)
            self.assertEqual(ctrl.hud._active_follow_up, "再按Alt+G查看AI L2")
            self.assertTrue(ctrl.hud._enemy_label.isVisible())

            ctrl._handle_hotkey_action("progressive_guide")
            self.assertEqual(ctrl.hud._title_label.text(), "AI精修L2思路")
        finally:
            ctrl.hud.close()
            ctrl.collectibles_hud.close()
            ctrl.quick_ask.close()

        # 5) State-keyed bundle cache: repeats hit cache (0 extra LLM calls); picking up W-870 invalidates cache
        async def _check_bundle_cache() -> None:
            resp_payload = {
                "target_poi_id": None,
                "direction_deg": None,
                "detected_enemy_ids": [],
                "missables": [],
                "direction": {"title": "搜刮村庄并拿枪", "body": "进双层木屋拿W-870后东门离开。"},
                "approach": {"title": "清场搜刮思路", "body": "先拿二楼W-870再开井盖红宝石。"},
                "walkthrough": {"title": "战后步骤", "body": "1. 拿W-870。\n2. 走东北门。", "source_ref": "RE4 Ch1"},
            }
            llm = _FakeLlmClient([resp_payload, resp_payload])
            cap = _FakeScreenCapture()
            agent = LlmGuideAgent(engine, llm, cap)

            b1 = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                frame_post_siege,
            )
            self.assertEqual(len(llm.calls), 1)
            b2 = await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                frame_post_siege,
            )
            self.assertEqual(len(llm.calls), 1)
            self.assertTrue(b2.llm_metrics.get("cache_hit"))
            self.assertEqual(b2.tiers["direction"].hud_hint.title, b1.tiers["direction"].hud_hint.title)

            raw_after_pickup = dict(raw_post_siege)
            raw_after_pickup["world_items"] = {
                "nearby_items": [
                    it for it in raw_post_siege["world_items"]["nearby_items"] if it["item_id"] != 274995456
                ]
            }
            frame_after_pickup = adapter.transform(raw_after_pickup)
            await agent.ask_progressive_bundle(
                GuideRequest(game_id="re4_remake", question="接下来怎么走？", screen_mode="auto"),
                frame_after_pickup,
            )
            self.assertEqual(len(llm.calls), 2)

        asyncio.run(_check_bundle_cache())

    def test_p1_06_voice_phase_chip_transitions_and_hotkey_dialog_labels(self) -> None:
        from core.hud_overlay import HotkeySettingsDialog

        app = QApplication.instance() or QApplication([])
        ctrl = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
        try:
            self.assertFalse(ctrl.hud._voice_chip.isVisible())
            ctrl._voice_active = True
            turn = ctrl._turn

            # opening -> repeated partial -> thinking -> text_delta -> playing
            ctrl._on_turn_event(turn, "opening", "准备麦克风")
            self.assertEqual(ctrl._voice_stage, "opening")
            self.assertEqual(ctrl.hud._voice_chip.text(), "准备中")
            self.assertTrue(ctrl.hud._voice_chip.isVisible())

            ctrl._on_turn_event(turn, "partial", "前半句")
            ctrl._on_turn_event(turn, "partial", "完整一句")
            self.assertEqual(ctrl._voice_stage, "listening")
            self.assertEqual(ctrl.hud._voice_chip.text(), "正在听")

            ctrl._on_turn_event(turn, "thinking", "思考中")
            self.assertEqual(ctrl._voice_stage, "thinking")
            self.assertEqual(ctrl.hud._voice_chip.text(), "生成中")

            ctrl._on_turn_event(turn, "text_delta", "先绕到")
            self.assertEqual(ctrl._voice_stage, "thinking")

            # First playing event confirms playback
            ctrl._on_turn_event(turn, "playing", 1.0)
            self.assertEqual(ctrl._voice_stage, "playing")
            self.assertEqual(ctrl.hud._voice_chip.text(), "播报中")

            # Late text_delta or answer MUST NOT downgrade playing -> thinking
            ctrl._on_turn_event(turn, "text_delta", "左侧。")
            self.assertEqual(ctrl._voice_stage, "playing")
            self.assertEqual(ctrl.hud._voice_chip.text(), "播报中")
            ctrl._on_turn_event(turn, "answer", {
                "hud_hint": {"game_id": "re4_remake", "hint_level": "approach", "title": "回答", "body": "先绕到左侧。"},
                "context_summary": {},
                "llm_metrics": {},
            })
            self.assertEqual(ctrl._voice_stage, "playing")
            self.assertEqual(ctrl.hud._voice_chip.text(), "播报中")

            # Late event from previous turn ignored
            ctrl._on_turn_event(turn - 1, "done", None)
            self.assertEqual(ctrl._voice_stage, "playing")

            # done clears chip
            ctrl._on_turn_event(turn, "done", None)
            self.assertIsNone(ctrl._voice_stage)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())

            # Text-only answer never reports playing
            ctrl._voice_active = True
            turn = ctrl._turn
            ctrl._on_turn_event(turn, "thinking", "分析")
            ctrl._on_turn_event(turn, "answer", {
                "hud_hint": {"game_id": "re4_remake", "hint_level": "approach", "title": "文本", "body": "内容"},
                "context_summary": {},
                "llm_metrics": {},
            })
            self.assertNotEqual(ctrl._voice_stage, "playing")
            ctrl._on_turn_event(turn, "done", None)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())

            # cancel + done clears cleanly
            ctrl._voice_active = True
            ctrl._on_turn_event(turn, "opening", "准备")
            ctrl._on_turn_event(turn, "cancel", None)
            self.assertIsNone(ctrl._voice_stage)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())
            ctrl._on_turn_event(turn, "done", None)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())

            # Disable voice clears chip immediately
            ctrl._voice_active = True
            ctrl._on_turn_event(ctrl._turn, "playing", 1.0)
            self.assertTrue(ctrl.hud._voice_chip.isVisible())
            ctrl.set_voice_enabled(False)
            self.assertIsNone(ctrl._voice_stage)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())
            ctrl.set_voice_enabled(True)

            # Cutscene suppression clears chip immediately
            ctrl._voice_active = True
            ctrl._on_turn_event(ctrl._turn, "partial", "说话")
            ctrl._set_hud_suppressed(True)
            self.assertIsNone(ctrl._voice_stage)
            self.assertFalse(ctrl.hud._voice_chip.isVisible())
            ctrl._set_hud_suppressed(False)

            # HotkeySettingsDialog status labels & F2 cancel wording
            from PyQt6.QtWidgets import QLabel
            dlg = HotkeySettingsDialog(
                HotkeyBindings(),
                {
                    "progressive_guide": None,
                    "toggle_collectibles": "raw_input",
                    "voice_assistant": "disabled",
                    "fade_hint": "fallback_polling (RegisterHotKey winerr=1409)",
                    "toggle_always_on": "non_windows_platform",
                },
            )
            labels_text = " | ".join(w.text() for w in dlg.findChildren(QLabel))
            self.assertIn("(已注册)", labels_text)
            self.assertIn("(物理键)", labels_text)
            self.assertIn("(已停用)", labels_text)
            self.assertIn("(轮询兜底)", labels_text)
            self.assertIn("(未验证)", labels_text)
            self.assertIn("取消当前播报", labels_text)
            self.assertIn("开关常显", labels_text)
            self.assertNotIn("单帧看图", labels_text)
            self.assertNotIn("文字提问 / 纠偏", labels_text)
            self.assertNotIn("显示 / 隐藏 HUD", labels_text)
            dlg.close()
        finally:
            ctrl.shutdown()

    def test_voice_loading_clears_dynamic_l3_state_no_telemetry_overwrite(self) -> None:
        app = QApplication.instance() or QApplication([])
        ctrl = HudAppController(app=app, server_url="http://127.0.0.1:17899", initial_game_id="re4_remake")
        try:
            frame1 = _make_re4_frame("40200", 1104)
            anchors = {
                "shotgun": {
                    "poi_id": "shotgun",
                    "name": "W-870",
                    "zone_id": "40200",
                    "position": {"x": 80.0, "y": 6.5, "z": -79.38},
                }
            }
            ctrl.hud.render_hint(
                HudHint(
                    game_id="re4_remake",
                    hint_level="walkthrough",
                    title="村庄广场行动顺序",
                    body="1. 先到二楼取霰弹枪。",
                ),
                missables=["绿色草药"],
                body_template="1. 先到 {{loc:shotgun}} 二楼取霰弹枪。",
                spatial_anchors=anchors,
                target_poi_id="shotgun",
                live_frame=frame1,
            )
            self.assertIn("取霰弹枪", ctrl.hud._body_label.text())
            self.assertIn("28m", ctrl.hud._body_label.text())
            self.assertTrue(ctrl.hud._missables_label.isVisible())
            self.assertIsNotNone(ctrl.hud._compass._bearing_deg)

            ctrl._voice_active = True
            turn = ctrl._turn
            for step, (kind, payload, expected) in enumerate(
                [
                    ("opening", "请稍候，麦克风就绪后开始说话", "请稍候"),
                    ("partial", "哪里有草药", "哪里有草药"),
                    ("thinking", "哪里有草药", "哪里有草药"),
                    ("text_delta", "左前方十五米有绿色草药", "左前方十五米有绿色草药"),
                ],
                start=1,
            ):
                ctrl._on_turn_event(turn, kind, payload)
                moved = copy.deepcopy(frame1)
                moved.pose.position.x += step * 3.0
                ctrl.hud.refresh_dynamic_state(
                    moved,
                    supplies_nav=None,
                    collectibles_nav=None,
                    hide_collectible_missables=False,
                )
                self.assertIn(expected, ctrl.hud._body_label.text())
                self.assertNotIn("取霰弹枪", ctrl.hud._body_label.text())
                self.assertFalse(ctrl.hud._missables_label.isVisible())
                self.assertIsNone(ctrl.hud._compass._bearing_deg)

            ctrl.hud.show_standby("村庄广场", "待命")
            moved_standby = copy.deepcopy(frame1)
            moved_standby.pose.position.x += 15.0
            ctrl.hud.refresh_dynamic_state(
                moved_standby,
                supplies_nav=None,
                collectibles_nav=None,
                hide_collectible_missables=False,
            )
            self.assertTrue(ctrl.hud.standby)
            self.assertFalse(ctrl.hud._missables_label.isVisible())
        finally:
            ctrl.shutdown()


if __name__ == "__main__":
    unittest.main()
