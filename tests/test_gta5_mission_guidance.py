"""Unit tests for GTA V mission coordination, story knowledge, and protagonist random-event reminders."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from core.knowledge import FileKnowledgeEngine
from games.gta5.adapter import Gta5Adapter
from games.gta5.mission_guidance import MissionCoordinator
from games.gta5.rag_retriever import (
    ASSASSINATION_KEYS,
    get_mission_guide_for_api,
    get_tactical_context,
    sanitize_mission_steps,
    story_knowledge,
)


def _mission_frame(
    *,
    script: str = "prologue1",
    is_mission: bool = True,
    protagonist: str = "Michael",
    hp: int = 100,
    max_hp: int = 100,
    wanted: int = 0,
    vehicle: str = "On Foot",
    speed_mps: float = 0.0,
    x: float = 0.0,
    y: float = 0.0,
    z: float = 10.0,
    zone_name: str = "North Yankton",
    zone_code: str | None = None,
    objectives: list[dict] | None = None,
    is_dead: bool = False,
    is_vehicle_on_fire: bool = False,
    is_cutscene_active: bool = False,
    in_police_sight: bool | None = None,
    stars_flashing: bool | None = None,
    chapter: int | None = None,
) -> dict:
    location: dict = {
        "x": x,
        "y": y,
        "z": z,
        "heading": 0.0,
        "speed_mps": speed_mps,
        "zone_name": zone_name,
        "street_name": "Main St",
    }
    if zone_code is not None:
        location["zone_code"] = zone_code
    frame: dict = {
        "timestamp": 1700000000000,
        "protagonist": protagonist,
        "is_mission_active": is_mission,
        "active_mission_script": script,
        "is_cutscene_active": is_cutscene_active,
        "location": location,
        "player_status": {
            "hp": hp,
            "max_hp": max_hp,
            "armor": 50,
            "wanted_level": wanted,
            "is_dead": is_dead,
            "is_vehicle_on_fire": is_vehicle_on_fire,
            **({"in_police_sight": in_police_sight} if in_police_sight is not None else {}),
            **({"stars_flashing": stars_flashing} if stars_flashing is not None else {}),
            "vehicle": vehicle,
        },
        "active_objectives": objectives or [],
    }
    if chapter is not None:
        frame["chapter"] = chapter
    return frame


class Gta5MissionGuidanceTests(unittest.TestCase):
    def test_mission_lookup_by_script_and_chinese_titles(self) -> None:
        engine = FileKnowledgeEngine()
        adapter = Gta5Adapter()
        for script, question in (
            ("armenian3", "怎么翻窗进屋？"),
            ("", "节外生枝怎么进屋？"),
            ("", "錯綜複雜怎麼翻窗？"),
        ):
            with self.subTest(script=script, question=question):
                guide = get_mission_guide_for_api(script, question)
                self.assertEqual(guide["mission_key"], "armenian3")
        frame = adapter.transform(_mission_frame(script="armenian3"))
        cards = {item["card_id"] for item in engine.build_context(frame, "翻窗 皮卡")["matched_cards"]}
        self.assertIn("complications_window", cards)

        self.assertEqual(get_mission_guide_for_api("armenian2")["selected_by"], "telemetry")
        self.assertEqual(get_mission_guide_for_api(question="誤踩陷阱怎麼過")["mission_key"], "the_long_stretch")
        self.assertEqual(get_mission_guide_for_api(question="拉瑪遇險")["mission_key"], "lamar_down")
        named = get_mission_guide_for_api("armenian2", "The Bureau Raid 怎么过？")
        self.assertEqual(named["selected_by"], "player_question")
        self.assertEqual(set(named["walkthrough"]["approaches"]), {"fire_crew", "roof"})
        self.assertEqual(get_mission_guide_for_api(question="序幕怎么过？")["mission_key"], "prologue1")
        self.assertIsNone(get_mission_guide_for_api(question="怎么打开设置？"))

    def test_live_heist_branches_only_load_their_route(self) -> None:
        for script, route in {
            "docks_heista": "freighter",
            "docks_heistb": "offshore",
            "agency_heist3a": "fire_crew",
            "agency_heist3b": "roof",
            "finale_heist2a": "subtle",
            "finale_heist2b": "obvious",
        }.items():
            with self.subTest(script=script):
                guide = get_mission_guide_for_api(script)
                self.assertEqual(guide["approach"], route)
                self.assertEqual(set(guide["walkthrough"]["approaches"]), {route})
                self.assertNotIn("steps", guide)
                live = get_tactical_context({"active_mission_script": script}, include_pois=False)
                self.assertFalse(live["knowledge_gap"])
                self.assertEqual(len(live["clean_steps"]), live["audit"]["effective_step_count"])
        self.assertFalse(get_tactical_context({"active_mission_script": "jewelry_heist"}, include_pois=False)["knowledge_gap"])

    def test_correction_expires_and_resets_after_live_mission_switch(self) -> None:
        coord = MissionCoordinator()
        frame = _mission_frame(script="armenian3", is_mission=True, wanted=0, vehicle="On Foot")
        with patch("games.gta5.mission_guidance.time.monotonic", return_value=1000):
            coord.evaluate(frame)
            coord.set_player_correction("节外生枝")
        with patch("games.gta5.mission_guidance.time.monotonic", return_value=1300):
            coord.evaluate(frame)
            self.assertFalse(coord.player_correction)
            coord.set_player_correction("节外生枝")
            coord.evaluate(dict(frame, active_mission_script="family1"), telemetry_stale=True)
            self.assertTrue(coord.player_correction)
            coord.evaluate(dict(frame, active_mission_script="family1"))
            self.assertFalse(coord.player_correction)

    def test_rag_retriever_script_mapping_and_stub_filtering(self) -> None:
        ctx_fbi4 = get_tactical_context({"active_mission_script": "fbi4", "location": {"x": 0.0, "y": 0.0}}, include_pois=False)
        self.assertEqual(ctx_fbi4["mission_id"], "fbi4")
        self.assertEqual(ctx_fbi4["resolved_catalog_key"], "blitz_play")
        self.assertIsInstance(ctx_fbi4["mission"], dict)
        self.assertIsInstance(ctx_fbi4["nearby_pois"], list)

        ctx_trevor1 = get_tactical_context({"active_mission_script": "trevor1"}, include_pois=False)
        self.assertEqual(sanitize_mission_steps(ctx_trevor1["mission"]), [])
        self.assertGreaterEqual(ctx_trevor1["audit"]["effective_step_count"], 2)
        self.assertFalse(ctx_trevor1["knowledge_gap"])

        ctx_family1 = get_tactical_context({"active_mission_script": "family1"}, include_pois=False)
        self.assertEqual(ctx_family1["resolved_catalog_key"], "father_son")
        self.assertEqual(ctx_family1["audit"]["clean_step_count"], 0)
        self.assertGreaterEqual(len(ctx_family1["clean_steps"]), 3)
        self.assertFalse(ctx_family1["knowledge_gap"])
        self.assertEqual(get_mission_guide_for_api(question="与其父其子怎么过？")["mission_key"], "father_son")

        ctx_tonya1 = get_tactical_context({"active_mission_script": "tonya1"}, include_pois=False)
        self.assertEqual(ctx_tonya1["resolved_catalog_key"], "pulling_favors")
        self.assertFalse(ctx_tonya1["knowledge_gap"])

    def test_no_time_based_auto_advance_and_player_correction_priority(self) -> None:
        coord = MissionCoordinator()
        f = _mission_frame(script="prologue1", is_mission=True, wanted=0, vehicle="On Foot")
        g1 = coord.evaluate(f, now_ms=1000)
        g2 = coord.evaluate(f, now_ms=60_000)
        self.assertEqual(g1.mission.stage_confidence, "pending_confirmation")
        self.assertEqual(g2.mission.stage_confidence, "pending_confirmation")
        self.assertEqual(g1.mission.phase, g2.mission.phase)

        coord.set_player_correction("我现在正在用枪瞄准人质进壁橱")
        g3 = coord.evaluate(f, now_ms=61_000)
        self.assertEqual(g3.mission.stage_confidence, "confirmed")
        self.assertEqual(g3.mission.phase, "interaction_or_special")
        self.assertIn("人质", g3.mission.next_action)

    def test_coordination_between_mission_goal_and_urgent_evasion(self) -> None:
        coord = MissionCoordinator()
        combat_frame = _mission_frame(
            script="prologue1",
            is_mission=True,
            wanted=5,
            in_police_sight=True,
            stars_flashing=False,
            objectives=[{"role": "Enemy_Target", "name": "Police", "distance_m": 25.0}],
        )
        g_combat = coord.evaluate(combat_frame, now_ms=1000)
        self.assertEqual(g_combat.mission.phase, "combat")
        self.assertEqual(g_combat.primary_source, "mission")
        self.assertIn("北扬克顿", g_combat.mission.current_goal)
        self.assertIn("掩体", g_combat.primary_action)

        fire_drive = _mission_frame(
            script="prologue1",
            is_mission=True,
            protagonist="Michael",
            wanted=5,
            in_police_sight=True,
            vehicle="Police Rancher (HP: 150/1000)",
            speed_mps=15.0,
            is_vehicle_on_fire=True,
            objectives=[{"role": "Destination_Route", "name": "Pickup", "distance_m": 300.0}],
        )
        g_urgent = coord.evaluate(fire_drive, now_ms=2000)
        self.assertEqual(g_urgent.primary_source, "hybrid_urgent")
        self.assertIn("紧急避险", g_urgent.primary_action)
        self.assertIn("任务约束", g_urgent.primary_action)

    def test_driving_does_not_confirm_late_stage_and_correction_wins(self):
        coord = MissionCoordinator()
        raw = _mission_frame(script="armenian3", vehicle="Sedan (HP: 1000/1000)",
                             objectives=[{"role": "Destination_Route", "distance_m": 500}])
        guide = coord.evaluate(raw)
        self.assertEqual(guide.mission.stage_confidence, "pending_confirmation")
        self.assertNotIn("橱窗", guide.l1_text)
        coord.set_player_correction("怎么进屋")
        guide = coord.evaluate(dict(raw, objective_text="开车驶向车行并完成近战对决"))
        self.assertEqual(guide.mission.stage_id, "armenian3:stealth_house")
        self.assertIn("园丁皮卡", guide.l1_text)
        self.assertNotIn("橱窗", guide.l2_text)

    def test_progressive_tiers_l1_l2_l3_no_spoiler_dump(self) -> None:
        coord = MissionCoordinator()
        drive = _mission_frame(
            script="prologue1",
            is_mission=True,
            wanted=5,
            vehicle="Police Rancher (HP: 900/1000)",
            speed_mps=18.0,
            objectives=[{"role": "Destination_Route", "name": "Pickup", "distance_m": 400.0}],
        )
        g = coord.evaluate(drive, now_ms=1000)
        self.assertLess(len(g.l1_text), 90)
        self.assertNotIn("谷仓", g.l1_text)
        self.assertIn("理由：", g.l2_text)
        self.assertIn("避免：", g.l2_text)
        self.assertIn("1.", g.l3_text)
        self.assertNotIn("来源：", g.l3_text)
        self.assertNotIn("http", g.l3_text)

    def test_demo_has_player_facing_instructions_and_structured_sources(self) -> None:
        from games.gta5.adapter import Gta5Adapter
        from games.gta5.tools.demo_replay import build_demo_acts

        for act in ("complications", "jewelry"):
            adapter = Gta5Adapter()
            for step in build_demo_acts()[act].steps:
                with self.subTest(step=step.label):
                    raw = step.raw_frame.copy()
                    raw.pop("objective_text", None)
                    ext = adapter.transform(raw).extensions
                    self.assertTrue(ext["guidance_source"])
                    for tier in ("guidance_approach", "guidance_walkthrough"):
                        self.assertNotRegex(
                            ext[tier],
                            r"https?://|powerpyx|来源：|[<>]=?|\d+\.?\d*m\b|\(\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*\)",
                        )

    def test_jewelry_player_copy_hides_world_coordinates(self) -> None:
        from games.gta5.adapter import Gta5Adapter

        cases = [
            ("enter_store", {"x": -635.0, "y": -238.0, "z": 38.0, "interior_id": 0}),
            ("roof_vantage", {"x": -625.9, "y": -216.6, "z": 58.4, "interior_id": 0}),
        ]
        for label, pos in cases:
            with self.subTest(stage=label):
                adapter = Gta5Adapter()
                raw = _mission_frame(
                    script="jewelry_setup1",
                    is_mission=True,
                    x=pos["x"],
                    y=pos["y"],
                    z=pos["z"],
                )
                raw["interior_id"] = pos["interior_id"]
                ext = adapter.transform(raw).extensions
                self.assertTrue(ext["guidance_source"])
                for tier in ("guidance_direction", "guidance_approach", "guidance_walkthrough"):
                    self.assertNotRegex(
                        ext[tier],
                        r"https?://|powerpyx|来源：|[<>]=?|\d+\.?\d*m\b|（-?\d+\.\d+,\s*-?\d+\.\d+）|\(\s*-?\d+\.\d+\s*,\s*-?\d+\.\d+\s*\)",
                    )

    def test_mission_death_replay_and_restart_reset_state(self) -> None:
        coord = MissionCoordinator()
        coord.set_player_correction("旧纠偏：我在屋顶")
        coord.evaluate(
            _mission_frame(script="armenian2", is_mission=True, hp=80, max_hp=100, wanted=2, x=100.0, y=100.0),
            now_ms=1000,
        )
        epoch_before = coord.context_epoch

        g_dead = coord.evaluate(
            _mission_frame(script="armenian2", is_mission=True, hp=0, max_hp=100, is_dead=True, wanted=0, x=100.0, y=100.0),
            now_ms=2000,
        )
        self.assertEqual(g_dead.mission.phase, "failure_or_retry")
        self.assertTrue(g_dead.mission.reset_occurred)
        self.assertGreater(coord.context_epoch, epoch_before)
        self.assertEqual(coord.evasion_tracker.last_phase, "clear")

        g_retry = coord.evaluate(
            _mission_frame(script="armenian2", is_mission=True, hp=100, max_hp=100, wanted=0, x=120.0, y=120.0),
            now_ms=4000,
        )
        self.assertEqual(g_retry.reset_reason, "respawn_or_retry")
        self.assertEqual(coord.player_correction, "")

    def test_finale_nine_and_all_stock_guides(self) -> None:
        data = story_knowledge()
        keys = (
            "planning_the_big_score", "stingers", "gauntlet", "driller", "sidetracked",
            "the_big_score", "something_sensible", "the_time_s_come", "the_third_way",
        )
        for key in keys:
            with self.subTest(key=key):
                self.assertEqual(data["missions"][key]["chapter"], 6)
                guide = get_mission_guide_for_api(key)
                self.assertIn("walkthrough", guide)
        for key in ASSASSINATION_KEYS:
            stock = data["missions"][key]["stock_guide"]
            self.assertEqual([row["timing"] for row in stock], ["任务前", "任务后"])
        self.assertEqual(data["controls_pc"]["detonate_sticky"], "G")
        self.assertEqual(data["controls_pc"]["air_hook"], "E")

    def test_coordinator_uses_live_structured_stage_and_pc_binding(self) -> None:
        coord = MissionCoordinator()
        frame = _mission_frame(
            script="finale_heist_prepd",
            is_mission=True,
            vehicle="Skylift (HP: 1000/1000)",
        )
        frame["objective_text"] = "用天吊运车头"
        guide = coord.evaluate(frame)
        self.assertEqual(guide.mission.stage_confidence, "confirmed")
        self.assertEqual(guide.mission.stage_id, "sidetracked_02")
        self.assertIn("挂磁铁", guide.l1_text)
        self.assertLessEqual(len(guide.l1_text), 45)
        self.assertIn("任务字幕", guide.l2_text)
        self.assertIn("第一辆拖板收到车头", guide.l3_text)
        self.assertIn("按 E 启用磁铁", guide.l3_text)

    def test_stage_change_within_one_phase_invalidates_cached_guidance(self) -> None:
        coordinator = MissionCoordinator()
        steps = story_knowledge()["missions"]["the_big_score"]["approaches"]["subtle"]["steps"]
        frame = _mission_frame(script="finale_heist2a", is_mission=True)
        first = coordinator.evaluate(dict(frame, objective_text=steps[1]["objective"]))
        epoch = coordinator.context_epoch
        coordinator.evaluate(dict(frame, objective_text=steps[1]["objective"]))
        self.assertEqual(coordinator.context_epoch, epoch)

        second = coordinator.evaluate(dict(frame, objective_text=steps[2]["objective"]))
        self.assertEqual(first.mission.phase, second.mission.phase)
        self.assertNotEqual(first.mission.stage_id, second.mission.stage_id)
        self.assertGreater(coordinator.context_epoch, epoch)

    def test_progress_gate_and_nearby_optional_mission(self) -> None:
        self.assertIsNone(get_mission_guide_for_api(question="第三条路", max_chapter=2))
        self.assertIsNone(get_mission_guide_for_api("finale_heist2_intro", "第三条路", max_chapter=6))
        self.assertIsNotNone(get_mission_guide_for_api("finalec1", max_chapter=6))
        coordinator = MissionCoordinator()
        frame = {"is_mission_active": False, "available_mission_script": "assassin_bus"}
        self.assertIn("先别接", coordinator.evaluate(frame).l1_text)
        coordinator.evaluate(_mission_frame(script="finalec1", is_mission=True))
        self.assertNotIn("先别接", coordinator.evaluate(frame).l1_text)

    def test_protagonist_switch_and_random_event_reminders(self) -> None:
        # Chapter 1 anti-spoiler blocks Trevor/Altruist/Taliana reminders, allows Packie & Simeon
        coord_ch1 = MissionCoordinator()
        self.assertIsNone(
            coord_ch1.evaluate(
                _mission_frame(script="freeroam", is_mission=False, protagonist="Michael", zone_code="CMSW", zone_name="Chiliad", chapter=1)
            ).mission.reminder
        )
        packie = coord_ch1.evaluate(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Franklin", zone_code="STRAW", zone_name="Strawberry", chapter=1), now_ms=0
        )
        self.assertIn("帕奇", packie.mission.reminder or "")
        # Deduplicated during cooldown
        self.assertIsNone(
            coord_ch1.evaluate(
                _mission_frame(script="freeroam", is_mission=False, protagonist="Franklin", zone_code="STRAW", zone_name="Strawberry", chapter=1), now_ms=599_999
            ).mission.reminder
        )

        repeated = coord_ch1.evaluate(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Franklin", zone_code="STRAW"),
            now_ms=600_000,
        )
        self.assertIn("帕奇", repeated.mission.reminder or "")

        # Chapter 2+ Altruist: Trevor gets delivery tip, Michael/Franklin gets switch-to-Trevor tip
        coord_trevor = MissionCoordinator()
        altruist_trevor = coord_trevor.evaluate(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Trevor", zone_code="CMSW", zone_name="奇力耶德山自然保护区", chapter=2)
        )
        self.assertIn("利他教", altruist_trevor.mission.reminder or "")

        coord_mike = MissionCoordinator()
        altruist_switch = coord_mike.evaluate(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Michael", zone_code="CMSW", zone_name="Chiliad", chapter=2)
        )
        self.assertIn("切换崔佛", altruist_switch.mission.reminder or "")

        # Chapter 2+ Michael in Richman gets Epsilon reminder; Franklin does not
        coord_eps = MissionCoordinator()
        self.assertIsNone(
            coord_eps.evaluate(
                _mission_frame(script="freeroam", is_mission=False, protagonist="Franklin", zone_code="RGLEN", zone_name="Richman Glen", chapter=2)
            ).mission.reminder
        )
        eps = coord_eps.evaluate(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Michael", zone_code="RGLEN", zone_name="Richman Glen", chapter=2)
        )
        self.assertIn("埃普西隆", eps.mission.reminder or "")

        # Suppressed when wanted > 0, active mission, or cutscene
        coord_suppressed = MissionCoordinator()
        self.assertIsNone(
            coord_suppressed.evaluate(
                _mission_frame(script="freeroam", is_mission=False, protagonist="Trevor", wanted=1, zone_code="CMSW", zone_name="Chiliad", chapter=3)
            ).mission.reminder
        )
        self.assertIsNone(
            coord_suppressed.evaluate(
                _mission_frame(script="freeroam", is_mission=False, protagonist="Trevor", is_cutscene_active=True, zone_code="CMSW", zone_name="Chiliad", chapter=3)
            ).mission.reminder
        )

        # Propagates through Gta5Adapter -> LocalAdvisory.reminder
        adapter = Gta5Adapter()
        adapter.transform(_mission_frame(script="trevor1", is_mission=True, protagonist="Trevor"))
        frame = adapter.transform(
            _mission_frame(script="freeroam", is_mission=False, protagonist="Michael", zone_code="CMSW", zone_name="奇力耶德山")
        )
        advisory = adapter.build_local_advisory(frame)
        self.assertIsNotNone(advisory)
        self.assertIn("切换崔佛", advisory.reminder or "")

    def test_wanted_clear_replaces_stale_evasion_text_in_hud(self) -> None:
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.models import HudHint
        from games.gta5.adapter import Gta5Adapter

        adapter = Gta5Adapter()
        wanted_frame = adapter.transform(
            _mission_frame(script="freeroam", is_mission=False, wanted=3, protagonist="Franklin")
        )
        self.assertEqual(wanted_frame.extensions["hud_accent_key"], "wanted")
        self.assertNotEqual(wanted_frame.extensions["evasion_phase"], "clear")

        cleared_frame = adapter.transform(
            _mission_frame(script="freeroam", is_mission=False, wanted=0, protagonist="Franklin")
        )
        self.assertEqual(cleared_frame.extensions["evasion_phase"], "clear")
        self.assertNotEqual(cleared_frame.extensions["hud_accent_key"], "wanted")
        reset_hint = cleared_frame.extensions.get("guide_context_reset_hint")
        self.assertIsInstance(reset_hint, dict)
        self.assertIn("通缉已解除", reset_hint["title"])
        self.assertNotRegex(reset_hint["body"], r"避险|躲避|掩体|甩开|地下车库")

        steady_frame = adapter.transform(
            _mission_frame(script="freeroam", is_mission=False, wanted=0, protagonist="Franklin")
        )
        self.assertNotIn("guide_context_reset_hint", steady_frame.extensions)

        from unittest.mock import patch

        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(app, "http://127.0.0.1:17890", "gta5", pinned=True)
        try:
            ctrl.hud.show()
            ctrl._on_telemetry(wanted_frame.model_dump(mode="json"))
            ctrl.hud.render_hint(
                HudHint(
                    game_id="gta5",
                    hint_level="direction",
                    title="3星 · 逃离中",
                    body="立刻拐进地下车库避险并找掩体甩开警方视线。",
                ),
                live_frame=wanted_frame,
            )
            app.processEvents()
            self.assertIn("避险", ctrl.hud._body_label.text())

            ctrl._on_telemetry(cleared_frame.model_dump(mode="json"))
            app.processEvents()
            self.assertIn("通缉已解除", ctrl.hud._title_label.text())
            self.assertNotRegex(ctrl.hud._body_label.text(), r"避险|躲避|掩体|甩开|地下车库")
            self.assertEqual(ctrl.hud._dynamic_accent_key, cleared_frame.extensions["hud_accent_key"])
        finally:
            ctrl.hud.hide()
            ctrl.collectibles_hud.hide()
            ctrl.quick_ask.hide()
            ctrl.shutdown()

    def test_shard_location_query_refreshes_distance_and_pickup_live(self) -> None:
        import asyncio
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PyQt6.QtWidgets import QApplication
        from core.guide_agent import LlmGuideAgent
        from core.hud_overlay import HudOverlayWindow
        from core.interfaces import GuideRequest
        from core.knowledge import FileKnowledgeEngine
        from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
        from games.gta5.adapter import Gta5Adapter

        ke = FileKnowledgeEngine()
        ls = ke.load_pack("gta5").pois_by_id["letter_scrap_01"]
        adapter = Gta5Adapter()

        def _make_frame(dx: float, dy: float, dz: float, collected: list[str] | None = None):
            raw = _mission_frame(
                script="freeroam",
                is_mission=False,
                wanted=0,
                protagonist="Franklin",
                x=ls.position.x + dx,
                y=ls.position.y + dy,
                z=ls.position.z + dz,
                zone_code="EBURO",
                zone_name="Elysian Island",
            )
            raw["collected_item_ids"] = list(collected or [])
            return adapter.transform(raw)

        from core.screen_capture import ScreenCaptureService

        start_frame = _make_frame(6.0, 0.0, -6.7)
        agent = LlmGuideAgent(
            knowledge_engine=ke,
            llm_client=OpenAICompatibleLlmClient(LlmConfig(api_key=None)),
            screen_capture=ScreenCaptureService(),
        )

        async def _query():
            ans = await agent.ask(
                GuideRequest(game_id="gta5", question="你知道最近的碎片在哪里吗", hint_level="approach"),
                start_frame,
            )
            evs = [
                ev
                async for ev in agent.ask_voice_stream(
                    GuideRequest(
                        game_id="gta5",
                        question="你知道最近的碎片在哪里吗",
                        hint_level="approach",
                        voice=True,
                        screen_mode="never",
                    ),
                    start_frame,
                )
            ]
            return ans, evs

        ans, evs = asyncio.run(_query())
        self.assertEqual(ans.hud_hint.kind, "location")
        self.assertEqual(ans.target_poi_id, "letter_scrap_01")
        self.assertIn("letter_scrap_01", ans.spatial_anchors)
        voice_ans = evs[-1]
        self.assertEqual(voice_ans.hud_hint.kind, "location")
        self.assertEqual(voice_ans.target_poi_id, "letter_scrap_01")
        self.assertEqual(voice_ans.context_summary.get("source"), "local_poi")

        app = QApplication.instance() or QApplication([])
        hud = HudOverlayWindow()
        try:
            hud.show()
            hud.render_hint(
                ans.hud_hint,
                spatial_anchors=ans.spatial_anchors,
                target_poi_id=ans.target_poi_id,
                live_frame=start_frame,
            )
            app.processEvents()
            self.assertIn("9.0 米", hud._title_label.text())
            self.assertIn("上方", hud._title_label.text())

            closer_frame = _make_frame(3.0, 0.0, 0.0)
            hud.refresh_dynamic_state(
                closer_frame,
                supplies_nav=None,
                collectibles_nav=None,
                hide_collectible_missables=True,
            )
            app.processEvents()
            self.assertIn("3.0 米", hud._title_label.text())
            self.assertNotIn("上方", hud._title_label.text())

            picked_frame = _make_frame(0.5, 0.0, 0.0, collected=["letter_scrap_01"])
            hud.refresh_dynamic_state(
                picked_frame,
                supplies_nav=None,
                collectibles_nav=None,
                hide_collectible_missables=True,
            )
            app.processEvents()
            self.assertIn("已拾取", hud._title_label.text())
            self.assertIn("已完成收集", hud._body_label.text())
            self.assertIsNone(hud._compass._bearing_deg)

            # Re-render live shard card, then enter loading state: telemetry must not overwrite loading title/body.
            hud.render_hint(
                ans.hud_hint,
                spatial_anchors=ans.spatial_anchors,
                target_poi_id=ans.target_poi_id,
                live_frame=start_frame,
            )
            hud.show_loading("direction", "正在听…")
            hud.refresh_dynamic_state(
                closer_frame,
                supplies_nav=None,
                collectibles_nav=None,
                hide_collectible_missables=True,
            )
            app.processEvents()
            self.assertEqual(hud._title_label.text(), "正在分析当前局势...")
            self.assertEqual(hud._body_label.text(), "正在听…")
            hud.refresh_dynamic_state(
                picked_frame,
                supplies_nav=None,
                collectibles_nav=None,
                hide_collectible_missables=True,
            )
            app.processEvents()
            self.assertEqual(hud._title_label.text(), "正在分析当前局势...")
            self.assertEqual(hud._body_label.text(), "正在听…")
        finally:
            hud.close()


if __name__ == "__main__":
    unittest.main()
