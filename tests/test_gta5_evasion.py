"""Unit tests for the GTA V 10-state wanted-level evasion engine and wanted knowledge."""

from __future__ import annotations

import json
import unittest

from core.models import validate_telemetry_dict
from games.gta5.evasion_copilot import (
    EvasionSpot,
    EvasionTracker,
    MissionEvasionConstraints,
    bearing_to_direction_label,
    normalize_telemetry,
    recommend_evasion,
    to_unified_telemetry_frame,
)
from games.gta5.wanted_knowledge import wanted_context_for_api


def _raw_telemetry(
    *,
    x: float = 0.0,
    y: float = 0.0,
    z: float = 10.0,
    heading: float | None = 0.0,
    wanted_level: int = 3,
    speed_mps: float | None = 12.0,
    stars_flashing: bool | None = False,
    in_police_sight: bool | None = True,
    any_tyre_burst: bool | None = False,
    tyres_burst_count: int | None = 0,
    burst_wheel_ids: list[int] | None = None,
    engine_health: float | None = 900.0,
    is_vehicle_on_fire: bool | None = False,
    is_vehicle_upside_down: bool | None = False,
    vehicle: str = "Blista (HP: 900/1000)",
    hp: int = 100,
    max_hp: int = 100,
    armor: int = 50,
    nearby_police: list[dict] | None = None,
) -> dict:
    return {
        "timestamp": 1700000000000,
        "protagonist": "Franklin",
        "is_mission_active": False,
        "active_mission_script": "freeroam",
        "location": {
            "x": x,
            "y": y,
            "z": z,
            **({"heading": heading} if heading is not None else {}),
            **({"speed_mps": speed_mps} if speed_mps is not None else {}),
            "zone_name": "Strawberry",
            "street_name": "Innocence Blvd",
        },
        "player_status": {
            "hp": hp,
            "max_hp": max_hp,
            "armor": armor,
            "wanted_level": wanted_level,
            **({"stars_flashing": stars_flashing} if stars_flashing is not None else {}),
            **({"in_police_sight": in_police_sight} if in_police_sight is not None else {}),
            **({"any_tyre_burst": any_tyre_burst} if any_tyre_burst is not None else {}),
            **({"tyres_burst_count": tyres_burst_count} if tyres_burst_count is not None else {}),
            **({"burst_wheel_ids": burst_wheel_ids} if burst_wheel_ids is not None else {}),
            **({"engine_health": engine_health} if engine_health is not None else {}),
            **({"is_vehicle_on_fire": is_vehicle_on_fire} if is_vehicle_on_fire is not None else {}),
            **({"is_vehicle_upside_down": is_vehicle_upside_down} if is_vehicle_upside_down is not None else {}),
            "money": 5000,
            "vehicle": vehicle,
        },
        "nearby_police": nearby_police if nearby_police is not None else [],
        "active_objectives": [],
    }


class Gta5EvasionTests(unittest.TestCase):
    def test_imported_wanted_tips_depend_on_live_state_and_mission_limits(self) -> None:
        on_foot = recommend_evasion(_raw_telemetry(wanted_level=1, vehicle="On Foot"))
        self.assertIn("灌木", on_foot.rationale)
        self.assertEqual(on_foot.command_payload["hud_banner"]["arrow"], "NONE")

        searching = _raw_telemetry(wanted_level=2, stars_flashing=True, in_police_sight=False)
        free_roam = recommend_evasion(searching)
        self.assertEqual(free_roam.command_payload["hud_banner"]["arrow"], "HOLD")
        self.assertIn("再考虑脱离视线后换车", free_roam.rationale)
        constraints = MissionEvasionConstraints(preserve_vehicle=True)
        mission = recommend_evasion(searching, constraints=constraints)
        self.assertNotIn("换车", mission.rationale)
        context = wanted_context_for_api(norm=normalize_telemetry(searching), constraints=constraints)
        self.assertTrue(context["live_state"]["preserve_mission_vehicle"])
        self.assertNotIn("tac_vehicle_swap", [t["id"] for t in context["tactics"]])

    def test_respray_question_loads_conditional_story_mode_rules(self) -> None:
        recognized = wanted_context_for_api("故事模式两星，能去改车王消星吗？")
        self.assertEqual(recognized["wanted_level_discussed"], 2)
        self.assertIsNone(recognized["live_state"])
        self.assertIn("clear_respray", [m["id"] for m in recognized["clear_methods"]])
        self.assertNotIn("timers_seconds", json.dumps(recognized))
        self.assertIsNone(wanted_context_for_api("Repossession 怎么过？"))

    def test_one_star_selects_nearby_cover_and_zero_stars_clears_route(self) -> None:
        blocked = EvasionSpot("blocked", "警车旁的掩体", "garage", -60, 0, 10)
        safe = EvasionSpot("safe", "右侧掩体", "road_tunnel", 100, 0, 10)
        tracker = EvasionTracker(spots=[blocked, safe])
        raw = _raw_telemetry(wanted_level=0, nearby_police=[{"kind": "cruiser", "x": -55, "y": 0, "z": 10}])
        self.assertFalse(tracker.update(raw, now_ms=1000, use_legacy_spot_navigation=True).command_payload)
        raw["player_status"]["wanted_level"] = 1
        wanted = tracker.update(raw, now_ms=1200, use_legacy_spot_navigation=True)
        self.assertEqual(wanted.recommended_spot, safe)
        self.assertEqual(wanted.command_payload["gps_target"], {"x": 100, "y": 0, "z": 10})
        self.assertEqual(wanted.command_payload["hud_banner"]["bearing_deg"], 90.0)

        constrained = recommend_evasion(
            raw,
            spots=[safe],
            use_legacy_spot_navigation=True,
            constraints=MissionEvasionConstraints(suppress_general_evasion=True),
        )
        self.assertIsNone(constrained.command_payload["gps_target"])
        self.assertEqual(constrained.command_payload["hud_banner"]["bearing_deg"], 90.0)

        raw["player_status"]["wanted_level"] = 0
        cleared = tracker.update(raw, now_ms=1400, use_legacy_spot_navigation=True)
        self.assertEqual(cleared.command_payload["expires_at"], 0)
        self.assertIsNone(tracker.previous_spot_id)

    def test_tactical_arrow_uses_native_heading_and_fresh_telemetry(self) -> None:
        # Native heading 90 faces west. A cop north of the player means escape left (south).
        raw = _raw_telemetry(
            wanted_level=1,
            heading=90,
            vehicle="On Foot",
            nearby_police=[{"kind": "officer", "x": 0, "y": 40, "z": 10}],
        )
        for frame in (raw, to_unified_telemetry_frame(raw)):
            guidance = recommend_evasion(frame)
            self.assertEqual(guidance.command_payload["hud_banner"]["bearing_deg"], -90.0)
            self.assertIsNone(guidance.command_payload["gps_target"])
        self.assertFalse(recommend_evasion(raw, telemetry_stale=True).command_payload)
        raw["nearby_police"] = []
        self.assertEqual(recommend_evasion(raw).command_payload["hud_banner"]["arrow"], "NONE")

    def test_no_degree_symbol_in_direction_labels(self) -> None:
        for deg in range(-180, 181, 15):
            label = bearing_to_direction_label(float(deg))
            self.assertNotIn("°", label)
            self.assertTrue(len(label) <= 4)

    def test_unified_frame_compatible_with_seamless_schema(self) -> None:
        raw = _raw_telemetry(
            stars_flashing=True,
            in_police_sight=False,
            any_tyre_burst=True,
            tyres_burst_count=2,
            burst_wheel_ids=[0, 4],
            nearby_police=[{"kind": "cruiser", "x": 100.0, "y": 50.0, "z": 10.0, "dist": 111.8, "in_sight": False}],
        )
        frame = to_unified_telemetry_frame(raw)
        self.assertEqual(frame["schema_version"], "1.0")
        self.assertEqual(frame["game_id"], "gta5")
        self.assertEqual(frame["pose"]["coord_system"]["up_axis"], "z")
        self.assertEqual(frame["pose"]["coord_system"]["yaw_zero"], "north_+y")
        self.assertEqual(frame["extensions"]["tyres_burst_count"], 2)
        self.assertEqual(frame["extensions"]["burst_wheel_ids"], [{"name": "0"}, {"name": "4"}])
        validated = validate_telemetry_dict(frame)
        self.assertEqual(validated.game_id, "gta5")

    def test_single_tyre_burst_drivable_does_not_force_abandon(self) -> None:
        raw = _raw_telemetry(
            vehicle="Blista (HP: 750/1000)",
            any_tyre_burst=True,
            tyres_burst_count=1,
            burst_wheel_ids=[4],
            speed_mps=18.0,
            stars_flashing=False,
            in_police_sight=True,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": -40.0, "z": 10.0, "dist": 40.0, "in_sight": True}],
        )
        guidance = recommend_evasion(to_unified_telemetry_frame(raw), spots=[], now_ms=1000, hint_level="walkthrough")
        self.assertEqual(guidance.phase, "vehicle_damaged_drivable")
        self.assertIn("单轮爆胎", guidance.primary_action)
        self.assertIn("左后", guidance.primary_action)
        self.assertNotIn("立刻弃车", guidance.primary_action)
        self.assertTrue(any("单轮爆胎就立刻高速弃车" in a for a in guidance.avoid_actions))

    def test_critical_damage_differentiated_by_speed_proximity_and_fire(self) -> None:
        fast_crit = _raw_telemetry(
            vehicle="Blista (HP: 180/1000)",
            tyres_burst_count=2,
            speed_mps=22.0,
            in_police_sight=True,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 80.0, "z": 10.0, "dist": 80.0, "in_sight": True}],
        )
        g_fast = recommend_evasion(fast_crit, now_ms=1000, hint_level="approach")
        self.assertEqual(g_fast.phase, "vehicle_critical")
        self.assertIn("切勿高速直接跳车", g_fast.primary_action)

        close_crit = _raw_telemetry(
            vehicle="Blista (HP: 180/1000)",
            tyres_burst_count=2,
            speed_mps=8.0,
            in_police_sight=True,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 35.0, "z": 10.0, "dist": 35.0, "in_sight": True}],
        )
        g_close = recommend_evasion(close_crit, now_ms=1000)
        self.assertEqual(g_close.phase, "vehicle_critical")
        self.assertIn("55 米内有直视警力", g_close.rationale)

        slow_crit = _raw_telemetry(
            vehicle="Blista (HP: 180/1000)",
            tyres_burst_count=2,
            speed_mps=4.0,
            stars_flashing=True,
            in_police_sight=False,
        )
        g_slow = recommend_evasion(slow_crit, now_ms=1000)
        self.assertEqual(g_slow.phase, "prepare_stop_and_exit")
        self.assertIn("下车", g_slow.primary_action)

        fire_crit = _raw_telemetry(
            vehicle="Blista (HP: 150/1000)",
            is_vehicle_on_fire=True,
            speed_mps=12.0,
        )
        g_fire = recommend_evasion(fire_crit, now_ms=1000)
        self.assertEqual(g_fire.phase, "vehicle_critical")
        self.assertIn("起火", g_fire.primary_action)

    def test_mission_preserve_vehicle_constraint_blocks_bailout(self) -> None:
        crit = _raw_telemetry(
            vehicle="Tailgater (HP: 190/1000)",
            tyres_burst_count=2,
            speed_mps=5.0,
            stars_flashing=True,
            in_police_sight=False,
        )
        constraints = MissionEvasionConstraints(
            preserve_vehicle=True,
            preserve_vehicle_reason="回收指定跑车任务，不能随意弃车换车",
        )
        g = recommend_evasion(crit, now_ms=1000, constraints=constraints)
        self.assertEqual(g.phase, "vehicle_critical")
        self.assertIn("保留此车", g.primary_action)
        self.assertTrue(any("放弃任务载具" in a for a in g.avoid_actions))

    def test_search_reexposure_clear_and_hysteresis(self) -> None:
        tracker = EvasionTracker(hysteresis_ms=1800, prompt_cooldown_ms=2500)

        search_near = _raw_telemetry(
            x=0.0,
            y=0.0,
            stars_flashing=True,
            in_police_sight=False,
            speed_mps=8.0,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 55.0, "z": 10.0, "dist": 55.0, "in_sight": False, "sweep_risk": True}],
        )
        g1 = tracker.update(search_near, now_ms=1000)
        self.assertEqual(g1.phase, "police_searching")
        self.assertIn("不要原地停死", g1.primary_action)
        self.assertEqual(g1.command_payload["hud_banner"]["arrow"], "NAV")

        search_far = _raw_telemetry(
            x=0.0,
            y=200.0,
            stars_flashing=True,
            in_police_sight=False,
            speed_mps=2.0,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 500.0, "z": 10.0, "dist": 300.0, "in_sight": False}],
        )
        g2 = tracker.update(search_far, now_ms=9500)
        self.assertEqual(g2.phase, "police_searching")
        self.assertIn("搜索态", g2.primary_action)
        self.assertEqual(g2.command_payload["hud_banner"]["arrow"], "HOLD")

        reexp = _raw_telemetry(
            x=0.0,
            y=200.0,
            stars_flashing=False,
            in_police_sight=True,
            speed_mps=2.0,
            nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 240.0, "z": 10.0, "dist": 40.0, "in_sight": True}],
        )
        g3 = tracker.update(reexp, now_ms=9700)
        self.assertEqual(g3.phase, "re_exposed")
        self.assertIn("已被重新目击", g3.primary_action)

        g4a = tracker.update(
            _raw_telemetry(stars_flashing=False, in_police_sight=True, nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 40.0, "dist": 40.0, "in_sight": True}]),
            now_ms=10_000,
        )
        g4b = tracker.update(
            _raw_telemetry(stars_flashing=False, in_police_sight=True, nearby_police=[{"kind": "cruiser", "x": 0.0, "y": 130.0, "dist": 130.0, "in_sight": True}]),
            now_ms=10_200,
        )
        self.assertEqual(g4b.phase, g4a.phase)

        g5 = tracker.update(_raw_telemetry(vehicle="On Foot", stars_flashing=False, in_police_sight=True), now_ms=10_300)
        self.assertEqual(g5.phase, "on_foot_evasion")

        g6 = tracker.update(_raw_telemetry(wanted_level=0, vehicle="On Foot"), now_ms=11_000)
        self.assertEqual(g6.phase, "clear")
        self.assertEqual(tracker.last_phase, "clear")

    def test_missing_fields_stay_unknown_and_conservative_output(self) -> None:
        sparse = {
            "timestamp": 1700000000000,
            "location": {"zone_name": "Downtown"},
            "player_status": {"wanted_level": 2, "vehicle": "Sultan"},
        }
        norm = normalize_telemetry(sparse)
        self.assertIsNone(norm.heading_deg)
        self.assertIsNone(norm.in_sight)
        self.assertIsNone(norm.stars_flashing)
        self.assertIsNone(norm.any_tyre_burst)
        self.assertIsNone(norm.tyres_burst_count)
        self.assertIsNone(norm.px)

        g = recommend_evasion(sparse, spots=[], now_ms=1000, hint_level="walkthrough")
        self.assertEqual(g.phase, "breaking_los")
        self.assertTrue(any("未提供爆胎数量" in u for u in g.uncertainties))
        self.assertTrue(any("缺少玩家实时世界坐标" in u for u in g.uncertainties))
        self.assertNotIn("前方 50 米左转", g.detail_instruction)
        self.assertNotIn("前方有车可换", g.detail_instruction)
        self.assertNotIn("当前位置绝对安全", g.detail_instruction)

    def test_empty_spots_and_no_tunnel_or_countdown_in_any_default_branch(self) -> None:
        legacy_spots = [
            EvasionSpot("tun_1", "市中心地下隧道", "road_tunnel", 10.0, 20.0, 5.0),
            EvasionSpot("sub_1", "伯顿地铁站", "subway_tunnel", 30.0, 40.0, 0.0),
            EvasionSpot("lsc_1", "洛圣都改车王", "mod_shop", 50.0, 60.0, 10.0),
        ]
        scenarios = [
            None,
            _raw_telemetry(wanted_level=4, in_police_sight=True, stars_flashing=False),
            _raw_telemetry(wanted_level=3, in_police_sight=False, stars_flashing=True),
            _raw_telemetry(wanted_level=3, vehicle="On Foot", in_police_sight=True),
            _raw_telemetry(wanted_level=3, any_tyre_burst=True, tyres_burst_count=1, speed_mps=16.0),
            _raw_telemetry(wanted_level=3, any_tyre_burst=True, tyres_burst_count=2, speed_mps=20.0),
            _raw_telemetry(wanted_level=3, any_tyre_burst=True, tyres_burst_count=2, speed_mps=3.0, in_police_sight=False, stars_flashing=True),
            {"timestamp": 1700000000000, "player_status": {"wanted_level": 2}},
        ]
        forbidden_tokens = ("隧道", "地铁", "桥底", "改车王")
        for sc in scenarios:
            g = recommend_evasion(sc, spots=legacy_spots, now_ms=5000, hint_level="walkthrough")
            self.assertIsNone(g.recommended_spot)
            self.assertIsNone(g.estimated_clear_remaining_sec)
            if g.command_payload:
                self.assertIsNone(g.command_payload.get("gps_target"))
            combined = f"{g.primary_action} {g.detail_instruction} {g.hud_hint.get('body', '')}"
            for tok in forbidden_tokens:
                self.assertNotIn(tok, combined, f"Legacy spot token {tok!r} leaked in phase={g.phase}")

    def test_continuous_dual_spot_tracking_across_searching_and_compromised_switch(self) -> None:
        deep_tunnel = EvasionSpot("sub_deep", "机场北段地铁隧道", "subway_tunnel", 0.0, 260.0, -5.5, True, trigger_radius_m=28.0)
        backup_tunnel = EvasionSpot("road_alt", "高架下穿隧道", "road_tunnel", 220.0, 40.0, 12.0, True, trigger_radius_m=25.0)
        tracker = EvasionTracker(spots=[deep_tunnel, backup_tunnel], hysteresis_ms=100, prompt_cooldown_ms=100)

        # Even with 32m vertical difference (street z=26 -> deep tunnel z=-5.5) and stars flashing, both spots remain populated
        raw_searching = _raw_telemetry(
            wanted_level=3,
            z=26.5,
            stars_flashing=True,
            in_police_sight=False,
            any_tyre_burst=True,
            tyres_burst_count=1,
            nearby_police=[{"kind": "cruiser", "x": -180.0, "y": -50.0, "z": 26.0}],
        )
        g1 = tracker.update(raw_searching, now_ms=1000, use_legacy_spot_navigation=True)
        self.assertEqual(g1.recommended_spot, deep_tunnel)
        self.assertEqual(g1.backup_spot, backup_tunnel)
        self.assertIsNotNone(g1.command_payload.get("backup_spot"))
        self.assertIn("备选②", g1.primary_action)

        # When police swarm deep_tunnel and re-expose the player near Spot #1, Spot #1 is blacklisted and Spot #2 is promoted
        raw_exposed = _raw_telemetry(
            wanted_level=3,
            x=0.0,
            y=250.0,
            z=-5.0,
            stars_flashing=False,
            in_police_sight=True,
            nearby_police=[{"kind": "cruiser", "x": 10.0, "y": 255.0, "z": -5.0}],
        )
        g2 = tracker.update(raw_exposed, now_ms=2500, use_legacy_spot_navigation=True)
        self.assertEqual(g2.recommended_spot, backup_tunnel)
        self.assertNotEqual(g2.recommended_spot.spot_id, deep_tunnel.spot_id)

    def test_police_los_scan_failure_preserves_unknown_and_avoids_false_searching(self) -> None:
        # 1) Direct scan failure: wanted_level=3, in_police_sight=None, stars_flashing=None, empty police list
        raw_scan_failed = _raw_telemetry(
            wanted_level=3,
            in_police_sight=None,
            stars_flashing=None,
            nearby_police=[],
        )
        g_failed = recommend_evasion(raw_scan_failed, now_ms=2000)
        self.assertNotEqual(g_failed.phase, "police_searching")
        self.assertEqual(g_failed.phase, "breaking_los")

        # 2) Partial per-unit LOS failure: unit 1 has in_sight=False, unit 2 has in_sight=None -> must stay unknown!
        raw_partial = _raw_telemetry(
            wanted_level=3,
            in_police_sight=None,
            stars_flashing=None,
            nearby_police=[
                {"kind": "cruiser", "x": 80.0, "y": 40.0, "z": 10.0, "dist": 90.0, "in_sight": False, "sweep_risk": False},
                {"kind": "officer", "x": 45.0, "y": 20.0, "z": 10.0, "dist": 50.0, "in_sight": None, "sweep_risk": False},
            ],
        )
        norm_partial = normalize_telemetry(raw_partial)
        self.assertIsNone(norm_partial.in_sight)
        g_partial = recommend_evasion(raw_partial, now_ms=2500)
        self.assertNotEqual(g_partial.phase, "police_searching")
        self.assertEqual(g_partial.phase, "breaking_los")

        # 3) If ANY unit confirms in_sight=True despite another unit failing LOS -> in_sight=True (actively_tracked)
        raw_confirmed = _raw_telemetry(
            wanted_level=3,
            in_police_sight=None,
            stars_flashing=None,
            nearby_police=[
                {"kind": "cruiser", "x": 40.0, "y": 20.0, "z": 10.0, "dist": 45.0, "in_sight": True, "sweep_risk": True},
                {"kind": "officer", "x": 60.0, "y": 20.0, "z": 10.0, "dist": 65.0, "in_sight": None, "sweep_risk": False},
            ],
        )
        norm_confirmed = normalize_telemetry(raw_confirmed)
        self.assertIs(norm_confirmed.in_sight, True)
        g_confirmed = recommend_evasion(raw_confirmed, now_ms=3000)
        self.assertEqual(g_confirmed.phase, "actively_tracked")

    def test_explicit_null_in_police_sight_never_infers_from_stars_flashing_true_or_false(self) -> None:
        from games.gta5.evasion_copilot import to_unified_telemetry_frame

        for flashing in (True, False):
            raw = _raw_telemetry(wanted_level=3, stars_flashing=flashing, in_police_sight=None, nearby_police=[])
            raw["player_status"]["in_police_sight"] = None  # explicitly present null (LOS scan failed)
            norm_raw = normalize_telemetry(raw)
            self.assertIsNone(norm_raw.in_sight)
            self.assertIs(norm_raw.stars_flashing, flashing)

            unified = to_unified_telemetry_frame(raw)
            self.assertIn("in_police_sight", unified["extensions"])
            self.assertIsNone(unified["extensions"]["in_police_sight"])
            norm_uni = normalize_telemetry(unified)
            self.assertIsNone(norm_uni.in_sight)
            self.assertIs(norm_uni.stars_flashing, flashing)
            if flashing is False:
                g = recommend_evasion(unified, now_ms=4000)
                self.assertEqual(g.phase, "breaking_los")

    def test_find_evasion_spot_pair_exhausted_candidates_never_reselects_excluded(self) -> None:
        from games.gta5.evasion_copilot import find_evasion_spot_pair

        s1 = EvasionSpot("s1", "掩蔽点一", "subway_tunnel", 10.0, 40.0, 10.0, True)
        s2 = EvasionSpot("s2", "掩蔽点二", "road_tunnel", 60.0, 80.0, 10.0, True)
        p, b = find_evasion_spot_pair(0.0, 0.0, 10.0, 0.0, spots=[s1, s2], exclude_spot_ids={"s1", "s2"})
        self.assertIsNone(p)
        self.assertIsNone(b)

    def test_round3_legacy_missing_in_police_sight_key_matches_between_raw_and_unified_frames(self) -> None:
        from games.gta5.evasion_copilot import to_unified_telemetry_frame

        for flashing, expected_legacy_in_sight in ((True, False), (False, True)):
            # Legacy frame: "in_police_sight" key is completely ABSENT from player_status
            legacy_raw = _raw_telemetry(wanted_level=3, stars_flashing=flashing, in_police_sight=None, nearby_police=[])
            legacy_raw["player_status"].pop("in_police_sight", None)
            self.assertNotIn("in_police_sight", legacy_raw["player_status"])

            norm_raw = normalize_telemetry(legacy_raw)
            unified = to_unified_telemetry_frame(legacy_raw)
            norm_uni = normalize_telemetry(unified)
            self.assertIs(norm_raw.in_sight, expected_legacy_in_sight)
            self.assertIs(norm_uni.in_sight, expected_legacy_in_sight)
            self.assertEqual(norm_raw.in_sight, norm_uni.in_sight)

            # New frame: "in_police_sight" key is EXPLICITLY null -> BOTH raw and unified must keep in_sight=None
            explicit_raw = dict(legacy_raw, player_status={**legacy_raw["player_status"], "in_police_sight": None})
            norm_exp_raw = normalize_telemetry(explicit_raw)
            norm_exp_uni = normalize_telemetry(to_unified_telemetry_frame(explicit_raw))
            self.assertIsNone(norm_exp_raw.in_sight)
            self.assertIsNone(norm_exp_uni.in_sight)


if __name__ == "__main__":
    unittest.main()
