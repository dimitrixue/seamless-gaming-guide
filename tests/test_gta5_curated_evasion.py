"""Historical eight-route compatibility tests for GTA V evasion navigation."""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from aiohttp import WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.guide_agent import LlmGuideAgent
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.screen_capture import ScreenCaptureService
from core.server import create_app
from core.state_hub import StateHub
from games.gta5.adapter import Gta5Adapter
from games.gta5.curated_evasion import (
    DEFAULT_CURATED_ROUTES_PATH,
    CuratedEvasionRouter,
    load_curated_evasion_routes,
)

DEFAULT_CURATED_ROUTES_PATH = Path(__file__).resolve().parent / "fixtures/gta5/curated_evasion_legacy.json"
_LEGACY_DEFAULT = patch("games.gta5.adapter.DEFAULT_CURATED_ROUTES_PATH", DEFAULT_CURATED_ROUTES_PATH)

# Tests must stay hermetic: ignore any local data/runtime hot-override (e.g. the 2-spot demo config).
_ISOLATE_RUNTIME_CURATED = patch(
    "games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH",
    Path(__file__).resolve().parent / "__no_runtime_curated_override__.json",
)


def setUpModule() -> None:
    _ISOLATE_RUNTIME_CURATED.start()
    _LEGACY_DEFAULT.start()


def tearDownModule() -> None:
    _LEGACY_DEFAULT.stop()
    _ISOLATE_RUNTIME_CURATED.stop()


def _mk_raw(
    session: str,
    x: float,
    y: float,
    z: float,
    *,
    heading: float = 0.0,
    wanted: int = 3,
    waypoint_ready: bool = True,
    receipt: str | None = None,
    cutscene: bool = False,
    stars_flashing: bool = False,
    vehicle: str = "Buffalo (HP: 900/1000)",
    police: list[dict] | None = None,
) -> dict:
    return {
        "timestamp": 1797100000000,
        "source_session": session,
        "waypoint_ready": waypoint_ready,
        "waypoint_receipt": receipt,
        "is_mission_active": False,
        "active_mission_script": "freeroam",
        "protagonist": "Franklin",
        "is_cutscene_active": cutscene,
        "is_player_control_on": not cutscene,
        "location": {"x": x, "y": y, "z": z, "heading": heading, "zone_name": "Los Santos"},
        "player_status": {
            "hp": 100,
            "max_hp": 100,
            "wanted_level": wanted,
            "in_police_sight": wanted > 0 and not stars_flashing,
            "stars_flashing": stars_flashing,
            "vehicle": vehicle,
        },
        "nearby_police": list(police or []),
        "active_objectives": [],
    }


class TestCuratedEvasionDemo(unittest.TestCase):
    def test_acceptance_negative_queries_and_active_readonly_never_write(self):
        import copy
        cases = [(0, "不要去阿尔塔街施工隧道"), (0, "卡森大街地铁隧道在哪里"),
                 (0, "三星通缉有什么惩罚"), (0, "消星需要多久"),
                 (3, "别帮我消星"), (3, "帮我找一下武器店")]
        for wanted, question in cases:
            adapter = Gta5Adapter()
            frame = adapter.transform(_mk_raw("abababababababababababababababab", -600., -1000., 35., wanted=wanted))
            before = copy.deepcopy(vars(adapter.curated_evasion))
            with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                adapter.answer_question(question, frame)
                adapter.answer_voice_question(question, frame)
            self.assertEqual(write.call_count, 0)
            self.assertEqual(vars(adapter.curated_evasion), before)
        adapter = Gta5Adapter()
        frame = adapter.transform(_mk_raw("abababababababababababababababab", -600., -1000., 35., wanted=3))
        with patch("games.gta5.adapter.request_mission_evasion_waypoint", return_value="token"):
            adapter.answer_question("导航去小首尔停车场", frame)
        before = copy.deepcopy(vars(adapter.curated_evasion))
        with patch.object(adapter, "observe_frame", side_effect=AssertionError("read-only query must not observe")), patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
            adapter.answer_voice_question("最近的藏身点在哪", frame, allow_side_effects=False)
        self.assertEqual(write.call_count, 0)
        self.assertEqual(vars(adapter.curated_evasion), before)

    def test_curated_routes_json_has_three_drivable_routes(self) -> None:
        routes = load_curated_evasion_routes(DEFAULT_CURATED_ROUTES_PATH, None)
        self.assertGreaterEqual(len(routes), 3)
        self.assertTrue(
            {"underground_garage", "river_drain_tunnel", "subway_tunnel"}.issubset({r.route_id for r in routes})
        )
        for route in routes:
            self.assertGreaterEqual(len(route.stages), 1)
            for idx in range(len(route.stages) - 1):
                a = route.stages[idx]
                b = route.stages[idx + 1]
                dxy = math.hypot(b.x - a.x, b.y - a.y)
                dz = b.z - a.z
                slope_deg = abs(math.degrees(math.atan2(dz, dxy)))
                self.assertGreaterEqual(dxy, 30.0, f"{route.route_id} segment {idx} too short")
                self.assertLessEqual(dxy, 300.0, f"{route.route_id} segment {idx} too long")
                self.assertLessEqual(slope_deg, 12.0, f"{route.route_id} segment {idx} slope {slope_deg:.1f} too steep")

    def test_phase_a_wanted_stays_silent_until_voice_request(self) -> None:
        sid = "11111111111111111111111111111111"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
                waypoint_dir=wp_dir,
            )
            f1 = adapter.transform(
                _mk_raw(
                    sid,
                    -100.0,
                    -540.0,
                    31.0,
                    wanted=3,
                    vehicle="Buffalo (HP: 150/1000)",
                    police=[{"type": "cruiser", "x": -60.0, "y": -510.0, "z": 31.0, "dist": 50.0, "in_sight": True}],
                )
            )
            self.assertEqual(f1.extensions["hud_accent_key"], "wanted")
            self.assertIn("3星", f1.extensions["hud_status_line"])
            self.assertTrue(any(chip["text"] == "3星" for chip in f1.extensions["hud_status_chips"]))
            self.assertIsNone(f1.extensions.get("hud_objective_nav"))
            self.assertNotIn("voice_reminder", f1.extensions)
            self.assertIsNone(f1.extensions.get("guidance_reminder"))
            self.assertFalse((wp_dir / f"sgg-waypoint-{sid}.json").exists())

            f2 = adapter.transform(_mk_raw(sid, -100.0, -540.0, 31.0, wanted=3, stars_flashing=True))
            self.assertIsNone(f2.extensions.get("hud_objective_nav"))
            self.assertNotIn("voice_reminder", f2.extensions)
            self.assertFalse((wp_dir / f"sgg-waypoint-{sid}.json").exists())

    def test_phase_b_voice_fast_path_speaks_concise_reply_and_writes_waypoint(self) -> None:
        sid = "22222222222222222222222222222222"
        utterances = (
            "我被通缉了，帮我消星",
            "我被通缉了",
            "帮我消星",
            "被警察追了帮我消星",
            "带我去消星",
            "怎么消星",
            "帮我甩掉警察",
            "导航去消星点",
            "我现在三星，我被通缉了，帮我消星",
            "我被通缉了帮我小星",
            "我被统计了帮我消心",
            "我被通缉了，快带我去消星吧",
            "帮我导航消星",
            "帮我导航",
            "消星",
        )
        llm = OpenAICompatibleLlmClient(LlmConfig(api_key="test-key", base_url="http://127.0.0.1:0"))
        for phrase in utterances:
            with self.subTest(phrase=phrase), tempfile.TemporaryDirectory() as tmp:
                wp_dir = Path(tmp) / "wp"
                adapter = Gta5Adapter(
                    escape_route_path=Path(tmp) / "route.json",
                    escape_state_path=Path(tmp) / "state.json",
                    waypoint_dir=wp_dir,
                )
                agent = LlmGuideAgent(
                    knowledge_engine=FileKnowledgeEngine(),
                    llm_client=llm,
                    screen_capture=ScreenCaptureService(),
                    adapters={"gta5": adapter},
                )
                frame = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))
                metrics: dict = {}

                async def _run():
                    return [
                        ev
                        async for ev in agent.ask_voice_stream(
                            GuideRequest(game_id="gta5", question=phrase, voice=True, screen_mode="never"),
                            frame,
                            metrics=metrics,
                        )
                    ]

                with patch.object(llm, "chat_stream", side_effect=AssertionError("LLM must not be called")):
                    events = asyncio.run(_run())

                self.assertTrue(metrics.get("fast_path"))
                self.assertEqual(events[0], "收到，跟着导航走。")
                answer = events[-1]
                self.assertEqual(answer.context_summary["spoken_text"], "收到，跟着导航走。")
                self.assertIn("地下停车库", answer.hud_hint.title)
                wp_file = wp_dir / f"sgg-waypoint-{sid}.json"
                self.assertTrue(wp_file.is_file(), f"Waypoint missing for {phrase!r}")
                wp_data = json.loads(wp_file.read_text(encoding="utf-8"))
                self.assertTrue(wp_data["explicit_request"])
                self.assertTrue(wp_data["allow_mission"])
                self.assertAlmostEqual(wp_data["x"], -143.05, delta=0.1)
                self.assertAlmostEqual(wp_data["y"], -579.51, delta=0.1)

    def test_phase_b_voice_stale_or_cutscene_or_missing_pose_blocks_waypoint_write(self) -> None:
        sid = "33333333333333333333333333333333"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
                waypoint_dir=wp_dir,
            )
            agent = LlmGuideAgent(
                knowledge_engine=FileKnowledgeEngine(),
                llm_client=OpenAICompatibleLlmClient(LlmConfig(api_key=None)),
                screen_capture=ScreenCaptureService(),
                adapters={"gta5": adapter},
            )
            wp_file = wp_dir / f"sgg-waypoint-{sid}.json"

            f_cutscene = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3, cutscene=True))
            f_stale = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))
            f_stale.extensions["telemetry_stale"] = True
            f_no_pose = f_stale.model_copy(deep=True)
            f_no_pose.extensions["telemetry_stale"] = False
            f_no_pose.pose = None

            for label, bad_frame in (("cutscene", f_cutscene), ("stale", f_stale), ("no_pose", f_no_pose)):
                with self.subTest(case=label):
                    async def _run(fr):
                        return [
                            ev
                            async for ev in agent.ask_voice_stream(
                                GuideRequest(game_id="gta5", question="我被通缉了，帮我消星", voice=True, screen_mode="never"),
                                fr,
                            )
                        ]

                    events = asyncio.run(_run(bad_frame))
                    self.assertFalse(wp_file.exists(), f"{label} must not write waypoint")
                    self.assertFalse(adapter.curated_evasion.active)
                    self.assertNotEqual(events[0], "收到，跟着导航走。")

    def test_phase_c_river_drain_three_stage_progression_and_vertical_guard(self) -> None:
        sid = "44444444444444444444444444444444"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
                waypoint_dir=wp_dir,
            )
            wp_file = wp_dir / f"sgg-waypoint-{sid}.json"

            # Start near East Vinewood surface street -> Stage 1 bank ramp (never bridge top!)
            f0 = adapter.transform(_mk_raw(sid, 1080.0, -20.0, 42.0, heading=220.0, wanted=3))
            hint, spoken = adapter.answer_voice_question("我被通缉了，帮我消星", f0)
            self.assertEqual(spoken, "收到，跟着导航走。")
            self.assertIn("洛圣都河水道 (1/3)", hint.title)
            wp1 = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertAlmostEqual(wp1["x"], 1015.0, delta=0.1)
            self.assertAlmostEqual(wp1["y"], -76.0, delta=0.1)

            # Driving on an overpass high above river_deep (z=38m vs target z=6.23m) MUST NOT jump to stage 3
            f_bridge = adapter.transform(_mk_raw(sid, 823.6, -300.0, 38.0, heading=220.0, wanted=3, receipt=f"sent:{wp1['id']}"))
            self.assertEqual(f_bridge.extensions["evasion_stage_index"], 1)
            self.assertEqual(f_bridge.extensions["evasion_stage_id"], "river_ramp")

            # Reach Stage 1 ramp -> auto-advances to Stage 2 river_mouth (v_31_newtun4), writes new waypoint
            f_s2 = adapter.transform(_mk_raw(sid, 1015.0, -76.0, 41.2, heading=220.0, wanted=3))
            self.assertEqual(f_s2.extensions["evasion_stage_id"], "river_mouth")
            self.assertEqual(f_s2.extensions["evasion_stage_index"], 2)
            self.assertEqual(f_s2.extensions["hud_objective_nav"]["vertical"], "下层")
            self.assertIn("2/3", f_s2.extensions["hud_objective_nav"]["label"])
            self.assertIn("涵洞", f_s2.extensions["guidance_reminder"])
            wp2 = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertNotEqual(wp2["id"], wp1["id"])
            self.assertAlmostEqual(wp2["x"], 963.55, delta=0.1)
            self.assertAlmostEqual(wp2["y"], -136.53, delta=0.1)

            # Enter Stage 2 mouth -> auto-advances to Stage 3 deep tunnel (v_31_newtun3), writes new waypoint
            f_s3 = adapter.transform(_mk_raw(sid, 963.55, -136.53, 33.1, heading=220.0, wanted=3))
            self.assertEqual(f_s3.extensions["evasion_stage_id"], "river_deep")
            self.assertEqual(f_s3.extensions["evasion_stage_index"], 3)
            self.assertEqual(f_s3.extensions["hud_objective_nav"]["vertical"], "下层")
            wp3 = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertNotEqual(wp3["id"], wp2["id"])
            self.assertAlmostEqual(wp3["x"], 823.63, delta=0.1)
            self.assertAlmostEqual(wp3["y"], -300.0, delta=0.1)

            # Arrive at deep tunnel -> tone switches to safe and never regresses when drifting near mouth
            hold_raw = _mk_raw(sid, 823.63, -300.0, 6.23, heading=220.0, wanted=3, stars_flashing=True, receipt=f"sent:{wp3['id']}")
            hold_raw['waypoint'] = {'x': wp3['x'], 'y': wp3['y'], 'z': 6.23}
            f_hold = adapter.transform(hold_raw)
            self.assertEqual(f_hold.extensions["hud_objective_nav"]["tone"], "safe")
            self.assertIn("已设地图导航", f_hold.extensions["hud_objective_nav"]["sub"])
            f_still = adapter.transform(_mk_raw(sid, 963.55, -136.53, 33.1, heading=220.0, wanted=3, stars_flashing=True))
            self.assertEqual(f_still.extensions["evasion_stage_id"], "river_deep")

            # Shortcut skip: activating while already at river_mouth jumps straight to Stage 3
            adapter2 = Gta5Adapter(waypoint_dir=Path(tmp) / "wp2")
            f_shortcut = adapter2.transform(_mk_raw(sid, 963.55, -136.53, 33.1, heading=220.0, wanted=3))
            hint_sc, _ = adapter2.answer_voice_question("帮我消星", f_shortcut)
            self.assertIn("3/3", hint_sc.title)
            self.assertEqual(adapter2.curated_evasion.stage_index, 2)

    def test_phase_c_garage_and_subway_progression(self) -> None:
        sid = "55555555555555555555555555555555"
        with tempfile.TemporaryDirectory() as tmp:
            # Underground garage (2 stages)
            wp_g = Path(tmp) / "wp_g"
            adapter_g = Gta5Adapter(waypoint_dir=wp_g)
            fg0 = adapter_g.transform(_mk_raw(sid, -110.0, -540.0, 31.4, heading=210.0, wanted=3))
            hg, _ = adapter_g.answer_voice_question("帮我消星", fg0)
            self.assertIn("地下停车库 (1/2)", hg.title)
            fg1 = adapter_g.transform(_mk_raw(sid, -143.05, -579.51, 31.42, heading=210.0, wanted=3))
            self.assertEqual(fg1.extensions["evasion_stage_id"], "garage_deep")
            self.assertIn("2/2", fg1.extensions["hud_objective_nav"]["label"])
            wp_deep = json.loads((wp_g / f"sgg-waypoint-{sid}.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(wp_deep["x"], -164.38, delta=0.1)

            # Rail/subway tunnel (4 stages, verified dirt-road -> rail -> portal -> deep)
            wp_s = Path(tmp) / "wp_s"
            adapter_s = Gta5Adapter(waypoint_dir=wp_s)
            fs0 = adapter_s.transform(_mk_raw(sid, -580.0, -1680.0, 19.0, heading=315.0, wanted=3))
            hs, _ = adapter_s.answer_voice_question("带我去消星", fs0)
            self.assertIn("地铁隧道洞口 (1/4)", hs.title)
            fs1 = adapter_s.transform(_mk_raw(sid, -542.0, -1650.0, 19.0, heading=315.0, wanted=3))
            self.assertEqual(fs1.extensions["evasion_stage_id"], "subway_rail_join")
            fs2 = adapter_s.transform(_mk_raw(sid, -472.0, -1596.0, 22.0, heading=315.0, wanted=3))
            self.assertEqual(fs2.extensions["evasion_stage_id"], "subway_portal")
            fs3 = adapter_s.transform(_mk_raw(sid, -430.0, -1555.0, 22.0, heading=315.0, wanted=3))
            self.assertEqual(fs3.extensions["evasion_stage_id"], "subway_deep")
            fs4 = adapter_s.transform(_mk_raw(sid, -365.0, -1490.0, 22.0, heading=315.0, wanted=3, stars_flashing=True))
            self.assertEqual(fs4.extensions["hud_objective_nav"]["tone"], "safe")

    def test_switch_rotation_across_three_spots_and_hot_override_json(self) -> None:
        sid = "66666666666666666666666666666666"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = Gta5Adapter(waypoint_dir=wp_dir)
            frame = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))

            _, s0 = adapter.answer_voice_question("我被通缉了，帮我消星", frame)
            r1 = adapter.curated_evasion.active_route_id
            _, s1 = adapter.answer_voice_question("换一个消星点", frame)
            r2 = adapter.curated_evasion.active_route_id
            _, s2 = adapter.answer_voice_question("换个地方消星", frame)
            r3 = adapter.curated_evasion.active_route_id
            _, s3 = adapter.answer_voice_question("换一个消星点", frame)
            r4 = adapter.curated_evasion.active_route_id

            self.assertEqual((s0, s1, s2, s3), ("收到，跟着导航走。",) * 4)
            self.assertEqual(len({r1, r2, r3}), 3)
            self.assertNotEqual(r4, r3)

            # Hot-override JSON supersedes default coordinates without code edits
            custom_json = Path(tmp) / "custom_curated.json"
            custom_json.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "routes": [
                            {
                                "route_id": "custom_garage",
                                "display_name": "校准地下库",
                                "short_name": "校准地下库",
                                "stages": [
                                    {"id": "c1", "stage": 1, "x": 10.0, "y": 20.0, "z": 30.0, "radius_m": 15.0, "label": "校准入口", "sub": "校准"},
                                    {"id": "c2", "stage": 2, "x": 50.0, "y": 60.0, "z": 28.0, "radius_m": 15.0, "label": "校准深处", "sub": "校准"},
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            router = CuratedEvasionRouter(default_path=DEFAULT_CURATED_ROUTES_PATH, custom_path=custom_json)
            st = router.activate(0.0, 0.0, 30.0, 0.0, session=sid, wanted_level=3)
            self.assertIsNotNone(st)
            self.assertEqual(st.route.route_id, "custom_garage")
            self.assertAlmostEqual(st.stage.x, 10.0)

    def test_asr_homophones_and_bare_switch_phrases(self) -> None:
        find_phrases = (
            "那我找降声点",
            "带我去找藏分点",
            "帮我消息",
            "帮我找一下最近的藏神点",
        )
        switch_phrases = (
            "换藏身点",
            "换一个藏身点",
            "换不同藏身点",
            "下一个藏身点",
            "换一个藏身",
        )
        for phrase in find_phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(Gta5Adapter._classify_shelter_intent(phrase, wanted_level=3), ("find", True))
        for phrase in switch_phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(Gta5Adapter._classify_shelter_intent(phrase, wanted_level=3), ("switch", True))
        for phrase in ("不要换藏身点", "换车", "切换武器"):
            with self.subTest(phrase=phrase):
                self.assertNotEqual(Gta5Adapter._classify_shelter_intent(phrase, wanted_level=3)[0], "switch")

        sid = "abababababababababababababababab"
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Gta5Adapter(waypoint_dir=Path(tmp))
            frame = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))
            _, spoken = adapter.answer_voice_question("帮我消星", frame)
            self.assertEqual(spoken, "收到，跟着导航走。")
            first_route = adapter.curated_evasion.active_route_id
            _, spoken_switch = adapter.answer_voice_question("换藏身点", frame)
            self.assertEqual(spoken_switch, "收到，跟着导航走。")
            self.assertNotEqual(adapter.curated_evasion.active_route_id, first_route)

    def test_phase_d_wanted_clear_resets_and_next_wanted_is_silent_again(self) -> None:
        sid = "77777777777777777777777777777777"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = Gta5Adapter(waypoint_dir=wp_dir)
            wp_file = wp_dir / f"sgg-waypoint-{sid}.json"

            f1 = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))
            adapter.answer_voice_question("我被通缉了，帮我消星", f1)
            self.assertTrue(adapter.curated_evasion.active)
            self.assertTrue(wp_file.is_file())

            # Clear wanted -> auto reset + emit reset hint
            f_clear = adapter.transform(_mk_raw(sid, -164.0, -619.0, 33.3, wanted=0))
            self.assertFalse(adapter.curated_evasion.active)
            self.assertIsNone(f_clear.extensions.get("hud_objective_nav"))
            self.assertIn("通缉已解除", f_clear.extensions["guide_context_reset_hint"]["title"])

            # Next 3-star wanted event MUST be completely silent again
            wp_file.unlink()
            f_again = adapter.transform(_mk_raw(sid, -120.0, -550.0, 31.4, wanted=3))
            self.assertFalse(adapter.curated_evasion.active)
            self.assertIsNone(f_again.extensions.get("hud_objective_nav"))
            self.assertNotIn("voice_reminder", f_again.extensions)
            self.assertFalse(wp_file.exists())


class TestCuratedEvasionVoiceWebSocket(AioHTTPTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.wp_dir = Path(self.temp.name) / "wp"
        self.tts_texts: list[str] = []
        self.enterContext(patch("core.voice.CACHE_DIR", Path(self.temp.name) / "cache"))
        self.adapter = Gta5Adapter(
            escape_route_path=Path(self.temp.name) / "route.json",
            escape_state_path=Path(self.temp.name) / "state.json",
            waypoint_dir=self.wp_dir,
        )
        self.hub = StateHub()
        from core.voice_tts import TtsConfig
        # This fixture exposes the legacy PCM endpoint; never select a real TTS backend.
        llm = OpenAICompatibleLlmClient(
            LlmConfig(api_key="test", base_url="http://127.0.0.1:0"), TtsConfig(provider="legacy")
        )
        self.agent = LlmGuideAgent(
            FileKnowledgeEngine(),
            llm,
            Mock(spec=ScreenCaptureService),
            adapters={"gta5": self.adapter},
        )
        self.enterContext(patch("core.server.discover_push_adapters", return_value={"gta5": self.adapter}))
        app = create_app(hub=self.hub, guide_agent=self.agent, screen_capture=self.agent.screen_capture)

        async def tts(request):
            payload = await request.json()
            self.tts_texts.append(payload["text"])
            return web.Response(body=b"abcd", content_type="audio/pcm")

        app.router.add_post("/v1/tools/tts", tts)
        return app

    async def test_ws_voice_speaks_ack_and_writes_stage1_waypoint(self):
        self.agent.llm_client.config.base_url = str(self.client.make_url("/v1")).rstrip("/")
        sid = "88888888888888888888888888888888"
        raw = _mk_raw(sid, 1080.0, -20.0, 42.0, heading=220.0, wanted=3)
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as r:
            self.assertEqual(r.status, 200)

        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json({"game_id": "gta5", "question": "我被通缉了，帮我消星", "auto_screen": False, "voice_id": "tide"})
        events = []
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                events.append(msg.json())
        await ws.close()

        text_deltas = [e["text_delta"] for e in events if "text_delta" in e]
        answer = next(e["answer"] for e in events if "answer" in e)
        metrics = events[-1]["metrics"]
        self.assertTrue(metrics["fast_path"])
        self.assertEqual(text_deltas, ["收到，跟着导航走。"])
        self.assertEqual(self.tts_texts, ["收到，跟着导航走。"])
        self.assertIn("洛圣都河水道 (1/3)", answer["hud_hint"]["title"])
        wp_file = self.wp_dir / f"sgg-waypoint-{sid}.json"
        self.assertTrue(wp_file.is_file())
        wp_data = json.loads(wp_file.read_text(encoding="utf-8"))
        self.assertAlmostEqual(wp_data["x"], 1015.0, delta=0.1)
        self.assertAlmostEqual(wp_data["y"], -76.0, delta=0.1)

    async def test_ws_voice_proactive_speak_text_streams_without_low_health(self):
        self.agent.llm_client.config.base_url = str(self.client.make_url("/v1")).rstrip("/")
        sid = "91919191919191919191919191919191"
        raw = _mk_raw(sid, 119.68, -569.01, 31.18, heading=289.0, wanted=3)
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as r:
            self.assertEqual(r.status, 200)

        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json({
            "game_id": "gta5",
            "question": "主动语音导航",
            "auto_screen": False,
            "voice_id": "tide",
            "reminder": True,
            "speak_text": "前方不要上天桥，左转撞破栅栏。",
        })
        pcm_bytes = 0
        events = []
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                pcm_bytes += len(msg.data)
            elif msg.type == WSMsgType.TEXT:
                events.append(msg.json())
        await ws.close()

        self.assertGreater(pcm_bytes, 0)
        self.assertTrue(events[-1]["metrics"]["fast_path"])
        self.assertIn("前方不要上天桥，左转撞破栅栏。", "".join(self.tts_texts))

    async def test_hybrid_waypoint_interior_gate_and_proactive_voice_cues(self):
        sid = "92929292929292929292929292929292"
        with tempfile.TemporaryDirectory() as tmp:
            custom_json = Path(tmp) / "hybrid.json"
            custom_json.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "routes": [
                            {
                                "route_id": "tunnel_hybrid",
                                "display_name": "施工隧道",
                                "short_name": "施工隧道",
                                "stages": [
                                    {
                                        "id": "s1_fork",
                                        "stage": 1,
                                        "x": 119.68,
                                        "y": -569.01,
                                        "z": 31.18,
                                        "radius_m": 30.0,
                                        "max_dz": 6.0,
                                        "write_map_waypoint": True,
                                        "entry_anchor": True,
                                        "label": "岔口前",
                                        "sub": "先跟着紫线开",
                                        "voice_prompt": "收到，先跟着导航走。",
                                    },
                                    {
                                        "id": "s2_fence",
                                        "stage": 2,
                                        "x": -59.6,
                                        "y": -545.19,
                                        "z": 31.39,
                                        "radius_m": 20.0,
                                        "max_dz": 6.0,
                                        "write_map_waypoint": False,
                                        "require_interior_ids": [23298],
                                        "trigger_interior_ids": [23298],
                                        "label": "施工洞口",
                                        "sub": "左转撞破栅栏进洞",
                                        "voice_prompt": "前方不要上天桥，左转撞破栅栏进入逆行道。",
                                    },
                                    {
                                        "id": "s3_deep",
                                        "stage": 3,
                                        "x": -9.59,
                                        "y": -747.74,
                                        "z": 16.6,
                                        "radius_m": 20.0,
                                        "max_dz": 8.0,
                                        "hold_spot": True,
                                        "write_map_waypoint": False,
                                        "require_interior_ids": [36610],
                                        "label": "深处安全点",
                                        "sub": "往深处走",
                                        "voice_prompt": "已进入地下洞口，继续往里面深处走，更安全。",
                                        "arrived_voice_prompt": "已到最深处安全点，停稳等警星归零。",
                                    },
                                ],
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            wp_dir = Path(tmp) / "wp"
            wp_dir.mkdir()
            adapter = Gta5Adapter(waypoint_dir=wp_dir)
            adapter.curated_evasion = CuratedEvasionRouter(default_path=custom_json)

            f0 = adapter.transform(_mk_raw(sid, 270.0, -630.0, 29.0, heading=290.0, wanted=3))
            _, spoken = adapter.answer_voice_question("我被通缉了，需要消星", f0)
            self.assertEqual(spoken, "收到，先跟着导航走。")
            self.assertEqual(len(list(wp_dir.glob("*.json"))), 1)
            wp_file = next(wp_dir.glob("*.json"))
            wp_mtime = wp_file.stat().st_mtime_ns

            # Reach s1_fork -> advances to s2_fence (write_map_waypoint=False), emits anti-overpass voice cue
            f1 = adapter.transform(_mk_raw(sid, 120.0, -569.0, 31.2, heading=289.0, wanted=3))
            self.assertEqual(f1.extensions["evasion_stage_id"], "s2_fence")
            self.assertEqual(f1.extensions["proactive_voice_prompt"]["text"], "前方不要上天桥，左转撞破栅栏进入逆行道。")
            self.assertEqual(wp_file.stat().st_mtime_ns, wp_mtime)

            # Driving on overpass above portal (interior_id=0) must NOT trigger s2_fence
            raw_bridge = _mk_raw(sid, -59.6, -545.19, 31.4, heading=270.0, wanted=3)
            raw_bridge["interior_id"] = 0
            f_bridge = adapter.transform(raw_bridge)
            self.assertEqual(f_bridge.extensions["evasion_stage_id"], "s2_fence")

            # Entering tunnel (interior_id=23298) immediately triggers s3_deep + go-deeper voice cue
            raw_in = _mk_raw(sid, -56.0, -549.0, 30.7, heading=145.0, wanted=3)
            raw_in["interior_id"] = 23298
            f_in = adapter.transform(raw_in)
            self.assertEqual(f_in.extensions["evasion_stage_id"], "s3_deep")
            self.assertEqual(f_in.extensions["proactive_voice_prompt"]["text"], "已进入地下洞口，继续往里面深处走，更安全。")

            # Reaching final deep hold spot (interior_id=36610) emits arrival voice cue
            raw_deep = _mk_raw(sid, -9.6, -747.7, 16.6, heading=215.0, wanted=3, stars_flashing=True)
            raw_deep["interior_id"] = 36610
            f_deep = adapter.transform(raw_deep)
            self.assertEqual(f_deep.extensions["proactive_voice_prompt"]["text"], "已到最深处安全点，停稳等警星归零。")

            # Freeroam 0-star practice activation also advances stages & emits proactive voice cues
            adapter2 = Gta5Adapter(waypoint_dir=wp_dir)
            adapter2.curated_evasion = CuratedEvasionRouter(default_path=custom_json)
            fz0 = adapter2.transform(_mk_raw(sid, 270.0, -630.0, 29.0, heading=290.0, wanted=0))
            _, spoken0 = adapter2.answer_voice_question("我被通缉了，需要消星", fz0)
            self.assertEqual(spoken0, "收到，先跟着导航走。")
            fz1 = adapter2.transform(_mk_raw(sid, 120.0, -569.0, 31.2, heading=289.0, wanted=0))
            self.assertEqual(fz1.extensions["evasion_stage_id"], "s2_fence")
            self.assertEqual(fz1.extensions["proactive_voice_prompt"]["text"], "前方不要上天桥，左转撞破栅栏进入逆行道。")

    async def test_tiered_algorithmic_selection_heading_and_police_threat_switch(self):
        sid = "93939393939393939393939393939393"
        with tempfile.TemporaryDirectory() as tmp:
            pack = Path(tmp) / "tiered.json"
            pack.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "routes": [
                            {
                                "route_id": "high_north",
                                "display_name": "最高级北隧道",
                                "short_name": "北隧道",
                                "priority_tier": "highest",
                                "stages": [{"id": "hn1", "stage": 1, "x": 0.0, "y": 400.0, "z": 30.0, "radius_m": 20.0, "label": "北口", "sub": "进"}],
                            },
                            {
                                "route_id": "med_east",
                                "display_name": "中级东车库",
                                "short_name": "东车库",
                                "priority_tier": "medium",
                                "stages": [{"id": "me1", "stage": 1, "x": 200.0, "y": 0.0, "z": 30.0, "radius_m": 20.0, "label": "东口", "sub": "进"}],
                            },
                            {
                                "route_id": "low_south",
                                "display_name": "低级南点",
                                "short_name": "南点",
                                "priority_tier": "low",
                                "stages": [{"id": "ls1", "stage": 1, "x": 0.0, "y": -180.0, "z": 30.0, "radius_m": 20.0, "label": "南口", "sub": "进"}],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            router = CuratedEvasionRouter(default_path=pack)
            # 1. Without police blocking, highest-tier route wins even though low_south is closer (400-650=-250 < 180)
            st1 = router.activate(0.0, 0.0, 30.0, 0.0, session=sid, wanted_level=3, nearby_police=[])
            self.assertEqual(st1.route.route_id, "high_north")

            # 2. When multiple cruisers camp right at high_north's entrance, algorithm dynamically avoids it and picks med_east!
            router2 = CuratedEvasionRouter(default_path=pack)
            police_at_north = [
                {"x": 0.0, "y": 395.0, "z": 30.0},
                {"x": 5.0, "y": 405.0, "z": 30.0},
            ]
            st2 = router2.activate(0.0, 0.0, 30.0, 90.0, session=sid, wanted_level=3, nearby_police=police_at_north)
            self.assertEqual(st2.route.route_id, "med_east")

            # 3. Natural flexible evasion utterances work even at 0 stars
            for phrase in ("警察来了带我躲一下", "我想消个星", "找个安全的地方藏起来", "帮我逃跑"):
                self.assertEqual(Gta5Adapter._classify_shelter_intent(phrase, wanted_level=0), ("find", True), phrase)

    async def test_respotted_triggers_immediate_reroute_waypoint_and_proactive_voice(self):
        sid = "94949494949494949494949494949494"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            pack = Path(tmp) / "respotted_routes.json"
            pack.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "routes": [
                            {
                                "route_id": "high_a",
                                "display_name": "阿尔塔街地铁施工隧道",
                                "short_name": "阿尔塔街施工隧道",
                                "priority_tier": "highest",
                                "hide_stage_counter": True,
                                "stages": [
                                    {
                                        "id": "a_entry",
                                        "stage": 1,
                                        "x": 100.0,
                                        "y": 0.0,
                                        "z": 30.0,
                                        "radius_m": 25.0,
                                        "label": "阿尔塔入口",
                                        "sub": "进洞",
                                        "write_map_waypoint": True,
                                        "voice_prompt": "先跟着导航走。",
                                    },
                                    {
                                        "id": "a_hold",
                                        "stage": 2,
                                        "x": 160.0,
                                        "y": 0.0,
                                        "z": 28.0,
                                        "radius_m": 25.0,
                                        "label": "阿尔塔深处",
                                        "sub": "静待消星",
                                        "hold_spot": True,
                                        "write_map_waypoint": False,
                                        "arrived_voice_prompt": "静待消星。",
                                    },
                                ],
                            },
                            {
                                "route_id": "high_b",
                                "display_name": "卡森大街地铁隧道",
                                "short_name": "卡森大街地铁隧道",
                                "priority_tier": "highest",
                                "hide_stage_counter": True,
                                "stages": [
                                    {
                                        "id": "b_entry",
                                        "stage": 1,
                                        "x": 0.0,
                                        "y": 350.0,
                                        "z": 30.0,
                                        "radius_m": 25.0,
                                        "label": "卡森入口",
                                        "sub": "沿导航前往",
                                        "write_map_waypoint": True,
                                        "voice_prompt": "先跟着导航走。",
                                    },
                                ],
                            },
                            {
                                "route_id": "med_c",
                                "display_name": "小首尔多层停车场",
                                "short_name": "小首尔停车场",
                                "priority_tier": "medium",
                                "hide_stage_counter": True,
                                "stages": [
                                    {
                                        "id": "c_entry",
                                        "stage": 1,
                                        "x": -300.0,
                                        "y": 0.0,
                                        "z": 30.0,
                                        "radius_m": 25.0,
                                        "label": "小首尔入口",
                                        "sub": "进停车场",
                                        "write_map_waypoint": True,
                                        "voice_prompt": "先跟着导航走。",
                                    },
                                ],
                            },
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            adapter = Gta5Adapter(waypoint_dir=wp_dir)
            adapter.curated_evasion = CuratedEvasionRouter(default_path=pack)
            adapter.curated_evasion.flashing_confirm_sec = 0.0
            adapter.curated_evasion.respotted_cooldown_sec = 10.0

            # 1. Start wanted pursuit -> picks closest highest-tier high_a; staying spotted while approaching does NOT reroute
            f0 = adapter.transform(_mk_raw(sid, 50.0, 0.0, 30.0, heading=90.0, wanted=3, stars_flashing=False))
            _, spoken = adapter.answer_voice_question("我被通缉了，帮我消星", f0)
            self.assertEqual(spoken, "先跟着导航走。")
            self.assertEqual(adapter.curated_evasion.active_route_id, "high_a")

            f_chase = adapter.transform(_mk_raw(sid, 70.0, 0.0, 30.0, heading=90.0, wanted=3, stars_flashing=False))
            self.assertEqual(f_chase.extensions["evasion_route_id"], "high_a")

            # 2. Enter hideout & escape sight (stars flashing -> True)
            f_hide = adapter.transform(_mk_raw(sid, 160.0, 0.0, 28.0, heading=90.0, wanted=3, stars_flashing=True))
            self.assertEqual(f_hide.extensions["evasion_route_id"], "high_a")
            self.assertEqual(f_hide.extensions["hud_objective_nav"]["tone"], "safe")

            # 3. Police re-spot the player (stars stop flashing -> False): immediately reroutes to high_b, writes new waypoint, speaks urgent cue!
            f_spotted = adapter.transform(
                _mk_raw(
                    sid,
                    160.0,
                    0.0,
                    28.0,
                    heading=0.0,
                    wanted=3,
                    stars_flashing=False,
                    police=[{"type": "cruiser", "x": 150.0, "y": 5.0, "z": 28.0, "dist": 11.0, "in_sight": True}],
                )
            )
            self.assertEqual(f_spotted.extensions["evasion_route_id"], "high_b")
            self.assertEqual(f_spotted.extensions["evasion_rerouted_reason"], "respotted")
            self.assertIn("再次被发现", f_spotted.extensions["guidance_title"])
            self.assertIn("被警察再次发现了", f_spotted.extensions["proactive_voice_prompt"]["text"])
            self.assertIn("卡森大街地铁隧道", f_spotted.extensions["proactive_voice_prompt"]["text"])
            wp_data = json.loads((wp_dir / f"sgg-waypoint-{sid}.json").read_text(encoding="utf-8"))
            self.assertAlmostEqual(wp_data["x"], 0.0, delta=0.1)
            self.assertAlmostEqual(wp_data["y"], 350.0, delta=0.1)

            # 4. Subsequent frame (including observe_frame) keeps the exact same reroute voice cue id without double-speaking or rapid re-switching
            cue_id_1 = f_spotted.extensions["proactive_voice_prompt"]["id"]
            adapter.observe_frame(f_spotted)
            self.assertEqual(f_spotted.extensions["evasion_route_id"], "high_b")
            self.assertEqual(f_spotted.extensions["proactive_voice_prompt"]["id"], cue_id_1)

            # 5. Router-level check: sustained exposure (>= 4s) after arriving at hold spot without ever breaking LOS also reroutes!
            router = CuratedEvasionRouter(default_path=pack)
            router.activate(160.0, 0.0, 28.0, 90.0, session=sid, wanted_level=3, route_id="high_a")
            st_t0 = router.evaluate(160.0, 0.0, 28.0, 90.0, session=sid, wanted_level=3, stars_flashing=False, in_police_sight=True, now_mono=100.0)
            self.assertEqual(st_t0.route.route_id, "high_a")
            st_t5 = router.evaluate(160.0, 0.0, 28.0, 90.0, session=sid, wanted_level=3, stars_flashing=False, in_police_sight=True, now_mono=105.0)
            self.assertEqual(st_t5.route.route_id, "high_b")
            self.assertEqual(st_t5.rerouted_reason, "respotted")

    async def test_telemetry_sanitizes_malformed_waypoint_z_f2_literal(self):
        raw = _mk_raw("99999999999999999999999999999999", -120.0, -550.0, 31.4, wanted=3)
        body = json.dumps({"adapter_game_id": "gta5", "raw": raw}, ensure_ascii=False)
        injected = body[:-2] + ', "waypoint": {"x":-854.37,"y":-713.83,"z":F2}}}'
        async with self.client.post(
            "/api/v1/telemetry",
            data=injected.encode("utf-8"),
            headers={"Content-Type": "application/json"},
        ) as resp:
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertTrue(data["ok"])


    async def test_other_game_or_unrelated_field_malformed_json_is_rejected(self):
        for payload in ('{"game_id":"other","pose":{"z":F2}}',
                        '{"adapter_game_id":"other","raw":{"waypoint":{"z":F2}}}',
                        '{"adapter_game_id":"gta5","raw":{"location":{"z":F2},"player_status":{},"waypoint":{"z":null}}}',
                        '{"game_id":"other","timestamp":NaN}'):
            async with self.client.post("/api/v1/telemetry", data=payload.encode(), headers={"Content-Type":"application/json"}) as response:
                self.assertEqual(response.status,400)

if __name__ == "__main__":
    unittest.main()
