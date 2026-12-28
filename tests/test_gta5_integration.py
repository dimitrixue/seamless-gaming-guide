import asyncio
from contextlib import suppress
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import AioHTTPTestCase

from core.knowledge import FileKnowledgeEngine
from core.hotkeys import _physical_key, parse_hotkey
from core.models import validate_telemetry_dict
from core.screen_capture import ScreenCaptureService, diagnose_game_environment
from core.server import create_app
from games.gta5.adapter import Gta5Adapter, run_bridge
from games.gta5.rag_retriever import get_tactical_context
from games.gta5.tools.audit_knowledge import audit_pack

GAME_DIR = Path(__file__).resolve().parents[1] / "games" / "gta5"

# Tests must stay hermetic: ignore any local data/runtime hot-override (e.g. the 2-spot demo config).
_ISOLATE_RUNTIME_CURATED = patch(
    "games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH",
    GAME_DIR / "__no_runtime_curated_override__.json",
)


def setUpModule() -> None:
    _ISOLATE_RUNTIME_CURATED.start()


def tearDownModule() -> None:
    _ISOLATE_RUNTIME_CURATED.stop()


def route_frame(script="agency_heist3b"):
    return {
        "timestamp": 1796990400000,
        "is_mission_active": True,
        "active_mission_script": script,
        "is_cutscene_active": False,
        "is_player_control_on": True,
        "interior_id": 0,
        "location": {"x": 100, "y": 100, "z": 30, "heading": 90, "zone_name": "Pillbox Hill"},
        "player_status": {
            "hp": 80, "max_hp": 100, "wanted_level": 2, "vehicle": "On Foot",
            "stars_flashing": True, "in_police_sight": False,
        },
        "active_objectives": [
            {"role": "Destination_Route", "x": 120, "y": 100, "z": 30},
            {"role": "Vehicle_Or_Item_Target", "x": 0, "y": 0, "z": 0},
            {"role": "Ally_Target", "x": 900, "y": 100, "z": 30},
        ],
    }


class Gta5AdapterTests(unittest.TestCase):
    def test_static_pack_passes_the_team_ingestor_rules(self):
        report = audit_pack()
        self.assertEqual(report["hint_issues"], {})
        self.assertEqual(report["conflicting_bindings"], [])

    def test_combat_signals_and_missing_player_state(self):
        adapter = Gta5Adapter()
        for status, expected in (
            ({"wanted_level": 3, "vehicle": "Buffalo", "in_combat": False, "is_shooting": False}, True),
            ({"wanted_level": 0, "in_combat": False, "is_shooting": True}, True),
            ({"wanted_level": 0}, False),
            ({"is_shooting": False}, False),
            ({"wanted_level": True}, None),
            ({"wanted_level": 1.5}, None),
            ({"wanted_level": None, "in_combat": None, "is_shooting": None}, None),
        ):
            with self.subTest(status=status):
                frame = adapter.transform({
                    "is_mission_active": False, "location": {"zone_code": "PBOX"}, "player_status": status,
                })
                self.assertIs(frame.session.in_combat, expected)
                state = frame.extensions.get("player_state") or {}
                if expected is None:
                    self.assertNotIn("in_combat", state)
                else:
                    self.assertIs(state["in_combat"], expected)

    def test_missing_data_stays_unknown_and_wheel_ids_round_trip(self):
        adapter = Gta5Adapter()
        raw = {"is_mission_active": False, "location": {"zone_code": "PBOX"},
               "player_status": {"wanted_level": 0, "burst_wheel_ids": [0, 4]},
               "waypoint": {"x": 1, "y": 2}}
        frame = adapter.transform(raw)
        self.assertTrue(frame.capabilities.region)
        self.assertFalse(frame.capabilities.position)
        self.assertFalse(frame.capabilities.vitals)
        self.assertIs(frame.session.in_combat, False)
        self.assertEqual(frame.extensions["waypoint"], {"x": 1.0, "y": 2.0})
        self.assertEqual(frame.extensions["burst_wheel_ids"], [{"name": "0"}, {"name": "4"}])
        from games.gta5.evasion_copilot import normalize_telemetry

        self.assertEqual(normalize_telemetry(frame.model_dump(mode="json")).burst_wheel_ids, (0, 4))

    def test_progress_cache_resets_when_source_session_changes(self):
        adapter = Gta5Adapter()
        self.assertEqual(adapter.transform(dict(route_frame(), source_session="old")).region.chapter, 5)
        raw = {"location": {}, "is_mission_active": False, "source_session": "old"}
        self.assertEqual(adapter.transform(raw).region.chapter, 5)
        self.assertIsNone(adapter.transform(dict(raw, source_session="new")).region.chapter)

    def test_scope_changes_once_per_death_and_again_on_low_health_retry(self):
        adapter = Gta5Adapter()
        raw = dict(route_frame(), source_session="save")
        def scope(**status):
            return adapter.transform(dict(raw, player_status=status)).extensions["guide_scope"]
        before = scope(hp=90, max_hp=100)
        dead = scope(is_dead=True, hp=0, max_hp=100)
        self.assertNotEqual(before, dead)
        self.assertEqual(dead, scope(is_dead=True, hp=0, max_hp=100))
        self.assertNotEqual(dead, scope(is_dead=False, hp=45, max_hp=100))

    def test_legacy_bridge_restarts_and_flat_missions_have_distinct_scopes(self):
        adapter = Gta5Adapter()
        for raw in (route_frame(), {"mission_name": "难兄难弟"}):
            scope = adapter.transform(raw).extensions["guide_scope"]
            self.assertEqual(scope, adapter.transform(raw).extensions["guide_scope"])
            self.assertNotEqual(scope, Gta5Adapter().transform(raw).extensions["guide_scope"])
        self.assertNotEqual(scope, adapter.transform({"mission_name": "序幕"}).extensions["guide_scope"])

    def test_collectibles_obey_chapter_gate_with_native_zone_codes(self):
        engine = FileKnowledgeEngine()
        poi = next(p for p in engine.load_pack("gta5").pois if p.category == "nuclear_waste")

        def matches(chapter):
            frame = Gta5Adapter().transform({"position": poi.position.model_dump(), "zone_code": "PALETO", "chapter": chapter})
            return {p["poi_id"] for p in engine.build_context(frame)["poi_match"]["nearby_pois"]}

        self.assertNotIn(poi.poi_id, matches(None))
        self.assertNotIn(poi.poi_id, matches(1))
        self.assertIn(poi.poi_id, matches(4))

    def test_all_static_points_reach_hud_and_respect_reported_progress(self):
        from types import SimpleNamespace
        from core.hud_overlay import HudAppController
        from games.gta5.tools.import_collectibles import SETS

        engine = FileKnowledgeEngine()
        pack = engine.load_pack("gta5")
        adapter = Gta5Adapter()
        options = json.loads((GAME_DIR / "manifest.json").read_text(encoding="utf-8"))["hud"]
        hud = SimpleNamespace(_knowledge_engine=engine, _collectible_scan=None, _hud_options=lambda _: options)
        self.assertEqual(len({p.poi_id for p in pack.pois}), 240)
        self.assertEqual(len({tuple(p.position.model_dump().values()) for p in pack.pois}), 240)
        for _, kind, label, count, chapter in SETS:
            points = [p for p in pack.pois if p.category == kind]
            self.assertEqual(len(points), count)
            for poi in points:
                self.assertEqual(poi.chapter, chapter)
                self.assertIn(label, poi.name)
                raw = dict(location=dict(poi.position.model_dump(), heading=90), chapter=chapter,
                           is_mission_active=False, active_mission_script="freeroam")
                hud._latest_frame = adapter.transform(raw)
                first = HudAppController._compute_collectibles_snapshot(hud).items[0]
                self.assertEqual((first.item_id, first.distance_m), (poi.poi_id, 0))
                hud._latest_frame = adapter.transform(dict(raw, collected_item_ids=[poi.poi_id]))
                remaining = HudAppController._compute_collectibles_snapshot(hud).items
                self.assertNotIn(poi.poi_id, {item.item_id for item in remaining})
            nearby = engine.build_context(hud._latest_frame)["poi_match"]["nearby_pois"]
            self.assertNotIn(poi.poi_id, {item["poi_id"] for item in nearby})

    def test_trevor_free_roam_and_completion_progress(self):
        adapter = Gta5Adapter()
        raw = dict(location={"zone_code": "CMSW"}, protagonist="Trevor", is_mission_active=False)
        frame = adapter.transform(raw)
        self.assertEqual(frame.region.chapter, 2)
        self.assertIn("利他教", frame.extensions["guidance_reminder"])
        self.assertEqual(adapter.transform(dict(raw, story_completed=True)).region.chapter, 6)
        self.assertEqual(adapter.transform(route_frame("prologue1")).region.chapter, 1)

    def test_route_cards_remain_available_without_assuming_a_story_step(self):
        engine = FileKnowledgeEngine()
        adapter = Gta5Adapter()
        for script in ("prologue1", "armenian1", "armenian3", "family1", "agency_heist3b",
                       "finale_heist2a", "docks_heista", "docks_heistb"):
            with self.subTest(script=script):
                raw = dict(route_frame(script), active_objectives=[], player_status={"wanted_level": 0})
                frame = adapter.transform(raw)
                ctx = engine.build_context(frame, "怎么过？")
                self.assertIsNone(ctx["active_story_node"])
                self.assertIsNone(frame.objective.current_id)
                self.assertTrue(frame.extensions["guide_objective_pending"])
                cards = {c["card_id"] for c in ctx["matched_cards"]}
                self.assertEqual("sticky_pc" in cards, script == "docks_heista")
                if script == "armenian3":
                    self.assertIn("complications_window", cards)
                    self.assertIsNone(frame.extensions["objective_stage"])
                if script == "agency_heist3b":
                    self.assertIn("roof_parachute", cards)
                    self.assertNotIn("bureau_mop", cards)

    def test_stage_requires_current_unambiguous_evidence(self):
        engine = FileKnowledgeEngine()
        adapter = Gta5Adapter()
        raw = dict(route_frame(), player_status={"wanted_level": 0}, active_objectives=[])
        target = dict(role="Destination_Route", name="在电脑上破解", x=101, y=100, z=30)
        for source in (dict(objective_text=target["name"]), dict(active_objectives=[target])):
            frame = adapter.transform({**raw, **source})
            self.assertEqual(frame.objective.current_id, "the_bureau_raid_roof_zh_2")
            self.assertFalse(frame.extensions["guide_objective_pending"])
            self.assertEqual(frame.extensions["stage_confidence"], "confirmed")
            self.assertEqual(engine.build_context(frame)["active_story_node"]["node_id"],
                             "gta5_the_bureau_raid_roof_zh_2")
        for source in ({}, dict(objective_text="已经完成在电脑上破解"),
                       dict(active_objectives=[dict(target, x=0, y=0, z=0)]),
                       dict(active_objectives=[dict(target, x=900)]),
                       dict(active_objectives=[target, dict(target, name="跳伞进入屋顶")]),
                       dict(active_mission_script="agency_heist3a", objective_text=target["name"])):
            frame = adapter.transform({**raw, **source})
            self.assertIsNone(frame.objective.current_id)
            self.assertTrue(frame.extensions["guide_objective_pending"])
            self.assertIsNone(engine.build_context(frame)["active_story_node"])

    def test_unidentified_mission_does_not_become_free_roam(self):
        adapter = Gta5Adapter()
        frame = adapter.transform(dict(route_frame("unknown"), active_objectives=[], player_status={}))
        self.assertEqual(frame.session.mode, "mission")
        self.assertFalse(frame.capabilities.objective)
        self.assertTrue(frame.extensions["guide_objective_pending"])
        advisory = adapter.build_local_advisory(frame)
        self.assertNotIn("自由探索", advisory.title)
        self.assertIn("任务名待确认", advisory.title)

    def test_uncatalogued_goal_is_preserved_without_guessing_a_step(self):
        raw = dict(route_frame("prologue1"), active_objectives=[], player_status={}, objective_text="去找警卫")
        frame = Gta5Adapter().transform(raw)
        self.assertIsNone(frame.objective.current_id)
        self.assertIn("去找警卫", frame.extensions["guidance_direction"])
        self.assertTrue(frame.extensions["guide_objective_pending"])

    def test_local_point_answer_does_not_hijack_other_questions(self):
        engine = FileKnowledgeEngine()
        raw = dict(location={"x": 0, "y": -1734, "z": 31}, is_mission_active=False)
        adapter = Gta5Adapter()
        frame = adapter.transform(raw)
        for question in ("飞船碎片在哪", "信件碎片奖励是什么", "第7号碎片在哪", "车在哪", "怎么过"):
            self.assertIsNone(engine.build_context(frame, question)["location_target_id"])
        found = adapter.transform(dict(raw, collected_item_ids=["letter_scrap_08"]))
        self.assertIsNone(engine.build_context(found, "碎片在哪")["location_target_id"])
        self.assertEqual(engine.build_context(frame, "信件碎片8在哪里")["location_target_id"], "letter_scrap_08")

    def test_loader_diagnosis_reads_manifest_and_service_metrics(self):
        with tempfile.TemporaryDirectory() as temp, patch("core.screen_capture.find_game_window_rect", return_value=None):
            install = Path(temp)
            (install / "GTA5.exe").touch()
            (install / "dinput8.dll.disabled").touch()
            health = {"connected_games": {"gta5": {"connected": True, "hz": 5.0, "last_seen_age_sec": 0.1}}}
            result = diagnose_game_environment("gta5", game_dir=install, hub_health=health)
        states = {item["component"]: item["status"] for item in result["loader_checks"]}
        self.assertEqual(states["game_executable"], "present")
        self.assertEqual(states["asi_loader"], "disabled")
        self.assertTrue(result["telemetry_connected"])
        self.assertEqual(result["telemetry_hz"], 5.0)

    def test_portable_pack_covers_monitored_scripts(self):
        mod = (GAME_DIR / "mod" / "GTAVTelemetryServer.cs").read_text(encoding="utf-8")
        table = mod.split("string[] KnownMissionScripts", 1)[1].split("};", 1)[0]
        scripts = re.findall(r'"([A-Za-z0-9_]+)"', table)
        self.assertGreaterEqual(len(scripts), 97)
        missing = [script for script in scripts if get_tactical_context(
            {"active_mission_script": script}, include_pois=False,
        )["knowledge_gap"]]
        self.assertEqual(missing, [])

        # All route-scoped labels must still resolve, including steps with no
        # standalone story node. This tests retrieval, not live OCR accuracy.
        for script in scripts:
            adapter = Gta5Adapter()
            raw = dict(route_frame(script), active_objectives=[], player_status={"wanted_level": 0})
            for step in get_tactical_context(raw, include_pois=False)["clean_steps"]:
                with self.subTest(script=script, step=step["id"]):
                    frame = adapter.transform(dict(raw, objective_text=step["objective"]))
                    self.assertEqual(frame.objective.current_id, step["id"])
                    self.assertEqual(frame.extensions["stage_confidence"], "confirmed")
                    advice = adapter.build_local_advisory(frame)
                    self.assertTrue(advice.direction and advice.approach and advice.walkthrough)

    def test_redacted_schema_frames_and_native_collectibles(self):
        samples = [validate_telemetry_dict(json.loads(p.read_text(encoding="utf-8")))
                   for p in sorted((GAME_DIR / "fixtures").glob("legacy_*.json"))]
        self.assertEqual(len(samples), 2)
        self.assertTrue(any(sample.objective and sample.objective.current_text == "难兄难弟" for sample in samples))
        engine = FileKnowledgeEngine()
        pois = engine.load_pack("gta5").pois
        self.assertEqual(len({poi.poi_id for poi in pois}), 240)
        self.assertTrue(all(poi.position.x or poi.position.y or poi.position.z for poi in pois))

    def test_num_one_with_numlock_off_is_distinct_from_end_and_number_row(self):
        keypad = parse_hotkey("Num 1")[1]
        end = parse_hotkey("End")[1]
        row = parse_hotkey("1")[1]
        self.assertEqual(_physical_key(0x4F, 0, end), keypad)
        self.assertEqual(_physical_key(0x4F, 0x02, end), end)
        self.assertEqual(_physical_key(0x02, 0, row), row)

    def test_screen_capture_requires_confirmed_game_window(self):
        with patch("core.screen_capture._find_matching_window_win32", return_value=None), \
                patch("core.screen_capture.ImageGrab.grab") as grab:
            captured = ScreenCaptureService().capture("gta5", save=False)
        self.assertFalse(captured.ok)
        self.assertEqual(captured.error, "game_window_unavailable")
        grab.assert_not_called()

    def test_localized_frame_filters_ghost_and_remote_objectives(self):
        frame = Gta5Adapter().transform(route_frame())
        self.assertEqual(frame.region.chapter, 5)
        self.assertIsNone(frame.objective.current_id)
        self.assertIn({"kind": "quest", "id": "the_bureau_raid:roof"}, frame.objective.sub_objectives)
        self.assertEqual(frame.objective.current_text, "突袭FIB")
        self.assertTrue(frame.capabilities.entities)
        self.assertEqual(len(frame.entities.nearby_interactables), 1)
        self.assertEqual(frame.entities.nearby_interactables[0].distance, 20)
        self.assertEqual(frame.extensions["mission_approach"], "roof")
        self.assertEqual(frame.extensions["wanted_level"], 2)
        self.assertTrue(frame.extensions["guidance_direction"])
        self.assertTrue(frame.extensions["mission_briefing"])

    def test_knowledge_does_not_surface_unselected_heist_cards(self):
        engine = FileKnowledgeEngine()
        adapter = Gta5Adapter()
        roof = adapter.transform(route_frame())
        fire = adapter.transform(route_frame("agency_heist3a"))
        query = "拖地 消防员 跳伞和黑客"
        roof_cards = {item["card_id"] for item in engine.build_context(roof, query)["matched_cards"]}
        fire_cards = {item["card_id"] for item in engine.build_context(fire, query)["matched_cards"]}
        self.assertIn("roof_parachute", roof_cards)
        self.assertNotIn("bureau_mop", roof_cards)
        self.assertIn("bureau_mop", fire_cards)
        self.assertNotIn("roof_hacker", fire_cards)
        earlier = adapter.transform(route_frame("prologue1"))
        self.assertEqual(earlier.region.chapter, 1)
        self.assertNotIn("ending_choice", {item["card_id"] for item in engine.build_context(earlier, "结局预警")["matched_cards"]})

    def test_stock_reminder_only_once_and_no_cross_save(self):
        adapter = Gta5Adapter()
        self.assertIsNone(adapter.answer_question("酒店的信件碎片在哪", None))
        for script, ticker in (("assassin_bus", "VAP"), ("assassin_hooker", "FAC"), ("assassin_valet", "BIL"),
                               ("assassin_multi", "RWC"), ("assassin_rankup", "GCD")):
            adapter.transform(dict(route_frame(script), player_status={"wanted_level": 0}))
            free = dict(route_frame("freeroam"), is_mission_active=False, player_status={"wanted_level": 0})
            reply = adapter.transform(free)
            self.assertIn(ticker, reply.extensions["guidance_reminder"])
            self.assertIsNone(adapter.transform(free).extensions["guidance_reminder"])
        adapter.transform(route_frame("assassin_bus"))
        wanted = adapter.transform(dict(route_frame("freeroam"), is_mission_active=False))
        self.assertIsNone(wanted.extensions["guidance_reminder"])
        self.assertIn("VAP", adapter.answer_question("现在买吗", wanted).body)
        with patch("games.gta5.adapter.time.monotonic", return_value=time.monotonic() + 121):
            self.assertIsNone(adapter.answer_question("现在买吗", wanted))
        new_save = adapter.transform(dict(free, source_session="new_save"))
        self.assertIsNone(new_save.extensions["guidance_reminder"])
        self.assertIsNone(adapter.answer_question("现在买吗", new_save))

    def test_cutscene_and_redacted_legacy_frame(self):
        adapter = Gta5Adapter()
        paused = adapter.transform(dict(route_frame(), is_cutscene_active=True, is_player_control_on=False))
        self.assertTrue(paused.extensions["is_cutscene_active"])
        self.assertNotIn("guidance_direction", paused.extensions)
        driving = adapter.transform(dict(route_frame(), is_cutscene_active=True, is_player_control_on=True))
        self.assertFalse(driving.session.in_cutscene)
        self.assertIn("guidance_direction", driving.extensions)
        legacy = Gta5Adapter(source=GAME_DIR / "samples" / "legacy_frame.json")
        sample = legacy.transform(legacy.read_raw())
        self.assertEqual(sample.game_id, "gta5")
        self.assertIsNone(sample.extensions["is_cutscene_active"])
        self.assertIsNone(sample.objective)

    def test_click_davis_fragment_creates_one_session_bound_waypoint(self):
        import os
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication, QLineEdit
        from core.hud_overlay import HudAppController
        from core.waypoint_picker import request_waypoint

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        session = "a" * 32
        raw = dict(source_session=session, waypoint_ready=True, letters_active=False,
                   location=dict(x=-0.28, y=-1732.69, z=31.43, heading=45, zone_code="DAVIS"),
                   collected_item_ids=[], is_mission_active=False)
        controller = HudAppController(app, "http://localhost", "gta5")
        adapter = Gta5Adapter()
        controller._latest_frame = adapter.transform(raw)
        with tempfile.TemporaryDirectory() as folder, patch("core.waypoint_picker.tempfile.gettempdir", return_value=folder):
            controller._handle_hotkey_action("toggle_collectibles")
            picker = controller._waypoint_picker
            app.processEvents()
            self.assertIn("垃圾箱", picker.rows.item(0).text())
            picker.findChild(QLineEdit).setText("信件碎片 08")
            row = picker.rows.item(0)
            QTest.mouseClick(picker.rows.viewport(), Qt.MouseButton.LeftButton, pos=picker.rows.visualItemRect(row).center())
            self.assertIsNone(controller._waypoint_picker)
            path = Path(folder) / f"sgg-waypoint-{session}.json"
            payload = json.loads(path.read_text())
            self.assertEqual((payload["x"], payload["y"]), (0.067, -1734.027))
            self.assertEqual(payload["session"], session)
            with self.assertRaises(ValueError):
                request_waypoint("../bad", picker.choice)
            with patch.object(controller, "_waypoint_message", wraps=controller._waypoint_message) as message:
                receipt = "sent:" + payload["id"]
                frame = controller._latest_frame.model_dump(mode="json")
                frame["extensions"]["waypoint_receipt"] = receipt
                controller._on_telemetry(frame)
                controller._on_telemetry(frame)
                self.assertTrue(controller.hud.isVisible())
                message.assert_called_once()
                self.assertIn("垃圾箱", message.call_args.args[0])
            path.unlink()
            controller._latest_frame = adapter.transform(dict(raw, collected_item_ids=["letter_scrap_08"]))
            self.assertIn("1/50", controller._latest_frame.extensions["waypoint_note"])
            controller._handle_hotkey_action("toggle_collectibles")
            rows = controller._waypoint_picker.rows
            self.assertFalse(any("信件碎片 08" in rows.item(i).text() for i in range(rows.count())))
            controller._handle_hotkey_action("toggle_collectibles")
            self.assertFalse(path.exists())
            controller._latest_frame = adapter.transform(dict(route_frame(), waypoint_ready=True, source_session=session))
            self.assertFalse(controller._open_waypoint_picker())
        controller.hud.hide()

    def test_hybrid_hud_status_dynamic_accents_and_safe_top_margin(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudOverlayWindow
        from core.models import HudHint

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        _ = app
        adapter = Gta5Adapter()

        trevor_raw = dict(route_frame(), protagonist="Trevor")
        trevor_raw["player_status"] = {**trevor_raw["player_status"], "wanted_level": 0}
        trevor_frame = adapter.transform(trevor_raw)
        self.assertEqual(trevor_frame.extensions["hud_accent_key"], "trevor")
        self.assertIn("崔佛", trevor_frame.extensions["hud_status_line"])

        wanted_frame = adapter.transform(dict(route_frame(), protagonist="Franklin"))
        self.assertEqual(wanted_frame.extensions["hud_accent_key"], "wanted")
        self.assertIn("2星", wanted_frame.extensions["hud_status_line"])

        ui_theme = json.loads((GAME_DIR / "ui_theme.json").read_text(encoding="utf-8"))
        hud = HudOverlayWindow(games_dir=GAME_DIR.parent)
        hud.apply_theme("gta5", ui_theme, display_name="Grand Theft Auto V", secondary_action_label="任务/收集")
        hud.set_live_status(trevor_frame.extensions["hud_status_line"], accent_key="trevor")
        hud.render_hint(HudHint(game_id="gta5", title="突袭FIB", body="按提示推进"), zone_label="圆堡山")
        self.assertTrue(hud._status_label.isVisible())
        self.assertEqual(hud._dynamic_accent_key, "trevor")
        placed = hud.reposition_to_target(rect_override=(0, 0, 1920, 1080))
        self.assertGreaterEqual(placed.top(), 100)
        self.assertGreater(placed.center().x(), 960)
        hud.hide()

        from core.hud_overlay import HudAppController
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=True), \
                patch("core.hud_overlay.QSystemTrayIcon.show"):
            controller = HudAppController(app, "http://localhost", "gta5", pinned=True)
        from core.hud_overlay import HotkeySettingsDialog
        self.assertEqual(controller._bindings.toggle_collectibles, "Num 2")
        self.assertEqual(controller.collectibles_hud._bindings.toggle_collectibles, "Num 2")
        self.assertEqual(_physical_key(0x50, 0, 0x28), parse_hotkey("Num 2")[1])
        self.assertNotEqual(_physical_key(0x50, 2, 0x28), parse_hotkey("Num 2")[1])
        dialog = HotkeySettingsDialog(controller._bindings, controller._reg_status)
        dialog._validate_and_accept()
        self.assertTrue(dialog.result())
        self.assertEqual(dialog.result_bindings().toggle_collectibles, "Num 2")
        pin = next(a for a in controller._tray.contextMenu().actions() if a.text().startswith("常驻显示"))
        self.assertTrue(pin.isChecked())
        self.assertFalse(controller.hud._show_ttl_bar)
        frame = Gta5Adapter().transform(route_frame()).model_dump(mode="json")
        controller._on_telemetry(frame)
        controller.collectibles_hud.show_nav()
        controller._expire_frame()
        self.assertTrue(controller.hud.isVisible())
        self.assertFalse(controller.collectibles_hud.isVisible())
        controller._on_telemetry(frame)
        self.assertTrue(controller.collectibles_hud.isVisible())
        # Reproduce a live server still running the old adapter during a HUD upgrade.
        frame["extensions"].update(is_cutscene_active=True, is_player_control_on=True)
        controller._on_telemetry(frame)
        self.assertTrue(controller.hud.isVisible())
        controller._handle_hotkey_action("quick_ask")
        self.assertTrue(controller.quick_ask.isVisible())
        controller._handle_hotkey_action("quick_ask")
        frame["extensions"]["is_player_control_on"] = False
        for visible in (True, False):
            frame["extensions"]["is_cutscene_active"] = True
            controller._on_telemetry(frame)
            self.assertFalse(controller.hud.isVisible())
            controller._expire_frame()
            self.assertFalse(controller._hud_suppressed)
            self.assertTrue(controller.hud.isVisible())
            if not visible:
                controller._handle_hotkey_action("toggle_hud")
            frame["extensions"]["is_cutscene_active"] = False
            controller._on_telemetry(frame)
            self.assertEqual(controller.hud.isVisible(), visible)
            self.assertTrue(controller.collectibles_hud.isVisible())
        controller.collectibles_hud.hide()
        self.assertFalse(controller.hud._ttl_timer.isActive())
        controller.hud.hide()

    def test_long_range_objective_nav_extension_keeps_interactables_filter(self) -> None:
        adapter = Gta5Adapter()
        raw = {
            "timestamp": 1796990400000,
            "is_mission_active": True,
            "active_mission_script": "agency_heist3b",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "interior_id": 0,
            "location": {"x": 0.0, "y": 0.0, "z": 30.0, "heading": 0.0, "zone_name": "Pillbox Hill"},
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "Dominator (HP: 1000/1000)"},
            "active_objectives": [
                {"role": "Destination_Route", "name": "接应点", "x": 500.0, "y": 0.0, "z": 35.0, "has_gps_route": True},
            ],
        }
        frame = adapter.transform(raw)
        # 250m filter on entities.nearby_interactables must stay intact
        self.assertIsNone(frame.entities.nearby_interactables)
        nav = frame.extensions.get("hud_objective_nav")
        self.assertIsInstance(nav, dict)
        self.assertEqual(nav["label"], "前往任务目标 · 接应点")
        self.assertEqual(nav["bearing_deg"], 90.0)
        self.assertEqual(nav["distance_m"], 500.0)
        self.assertEqual(nav["vertical"], "上层")
        self.assertEqual(nav["tone"], "accent")

    def test_complications_armenian3_spatial_stage_and_pointer_progression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
            )

            def mk(x: float, y: float, z: float, *, in_veh: bool = False, veh_model: str = "",
                   interior_id: int = 0, heading: float = 0.0, objectives: list[dict] | None = None) -> dict:
                return {
                    "timestamp": 1796990400000,
                    "is_mission_active": True,
                    "active_mission_script": "armenian3",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "vehicle_model": veh_model,
                    "location": {"x": x, "y": y, "z": z, "heading": heading, "zone_name": "Rockford Hills"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": 0,
                        "vehicle": "BeeJay XL (HP: 1000/1000)" if in_veh else "On Foot",
                    },
                    "active_objectives": objectives or [],
                }

            # 1. Outside front gate and Portola Drive sidewalk -> front low wall (hidden until requested, no premature reminder)
            f_gate = adapter.transform(mk(-845.0, 159.0, 66.0))
            self.assertIn("车道旁矮墙", f_gate.extensions["hud_objective_nav"]["label"])
            self.assertTrue(f_gate.extensions["hud_objective_nav"].get("requires_request"))
            self.assertEqual(f_gate.objective.current_id, "armenian3:stealth_house")

            f_sidewalk = adapter.transform(mk(-836.0, 165.0, 68.5))
            self.assertIn("车道旁矮墙", f_sidewalk.extensions["hud_objective_nav"]["label"])
            self.assertTrue(f_sidewalk.extensions["hud_objective_nav"].get("requires_request"))
            self.assertIn("矮墙", f_sidewalk.extensions["guidance_title"])
            self.assertIsNone(f_sidewalk.extensions.get("guidance_reminder"))

            # 2. Climbed over wall into yard grass -> sneak behind and knock out gardener (Gold Medal)
            f_yard_gardener = adapter.transform(mk(-836.0, 178.0, 70.6))
            self.assertIn("巡逻园丁", f_yard_gardener.extensions["hud_objective_nav"]["label"])
            self.assertTrue(f_yard_gardener.extensions["hud_objective_nav"].get("requires_request"))
            self.assertIn("击昏园丁", f_yard_gardener.extensions["guidance_title"])
            self.assertIsNone(f_yard_gardener.extensions.get("guidance_reminder"))

            # 2b. Approach behind gardener -> turns safe green
            f_near_gardener = adapter.transform(mk(-835.0, 182.0, 70.8))
            self.assertEqual(f_near_gardener.extensions["hud_objective_nav"]["tone"], "safe")
            self.assertTrue(f_near_gardener.extensions["hud_objective_nav"].get("requires_request"))

            # 2c. Move past gardener toward yard -> transitions smoothly to gardener's pickup truck
            f_yard_truck = adapter.transform(mk(-822.0, 170.0, 70.6))
            self.assertIn("园丁皮卡", f_yard_truck.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_yard_truck.extensions["hud_objective_nav"]["tone"], "warning")
            self.assertTrue(f_yard_truck.extensions["hud_objective_nav"].get("requires_request"))
            self.assertEqual(f_yard_truck.objective.current_id, "armenian3:stealth_house")

            # 3. Standing on truck/low roof -> 2F bathroom window with upper indicator
            f_roof = adapter.transform(mk(-800.5, 165.5, 74.0))
            self.assertIn("浴室窗", f_roof.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_roof.extensions["hud_objective_nav"]["vertical"], "上层")
            self.assertTrue(f_roof.extensions["hud_objective_nav"].get("requires_request"))
            self.assertIn("浴室窗", f_roof.extensions["guidance_title"])

            # 4. Inside mansion 2F -> go downstairs to interior garage door with lower indicator
            f_2f = adapter.transform(mk(-804.0, 173.0, 76.7, interior_id=166657))
            self.assertIn("车库内门", f_2f.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_2f.extensions["hud_objective_nav"]["vertical"], "下层")
            self.assertTrue(f_2f.extensions["hud_objective_nav"].get("requires_request"))
            self.assertIn("下楼", f_2f.extensions["guidance_title"])

            # 5. Inside garage floor -> Jimmy's yellow SUV (BJXL)
            f_garage = adapter.transform(mk(-809.0, 187.0, 71.8, interior_id=166657))
            self.assertIn("黄色越野车", f_garage.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_garage.extensions["hud_objective_nav"]["tone"], "safe")
            self.assertTrue(f_garage.extensions["hud_objective_nav"].get("requires_request"))

            # 6. Driving BJXL near dealership -> crash showroom window
            f_shop = adapter.transform(
                mk(-95.0, -1080.0, 26.0, in_veh=True, veh_model="BJXL",
                   objectives=[{"role": "Destination_Route", "x": -56.13, "y": -1097.60, "z": 25.16}])
            )
            self.assertIn("橱窗", f_shop.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_shop.extensions["hud_objective_nav"]["tone"], "warning")
            self.assertEqual(f_shop.objective.current_id, "armenian3:car_and_fight")

            # 7. Fighting Simeon inside dealership -> red combat pointer
            f_fight = adapter.transform(
                mk(-45.0, -1095.0, 26.4, interior_id=12345,
                   objectives=[{"role": "Enemy_Target", "name": "Simeon", "x": -40.0, "y": -1093.0, "z": 26.4}])
            )
            self.assertIn("西米恩", f_fight.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_fight.extensions["hud_objective_nav"]["tone"], "danger")
            self.assertEqual(f_fight.objective.current_id, "armenian3:car_and_fight")

    def test_jewelry_setup1_photo_vantage_and_rooftop_progression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
            )

            def mk(x: float, y: float, z: float, *, in_veh: bool = False, interior_id: int = 0) -> dict:
                return {
                    "timestamp": 1796990400000,
                    "is_mission_active": True,
                    "active_mission_script": "jewelry_setup1",
                    "protagonist": "Michael",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": 0,
                        "vehicle": "Tailgater (HP: 1000/1000)" if in_veh else "On Foot",
                    },
                    "active_objectives": [],
                }

            # 1. Outside door before entering
            f_door = adapter.transform(mk(-640.0, -242.0, 38.0))
            self.assertIn("珠宝店正门", f_door.extensions["hud_objective_nav"]["label"])

            # 2. Inside store walking toward 1-shot gold medal spot
            f_spot = adapter.transform(mk(-630.0, -234.0, 38.0, interior_id=140289))
            self.assertIn("一拍三机位", f_spot.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_spot.objective.current_id, "jewelry_setup1:in_store_photos")

            # 3. Standing at 1-shot spot -> points directly at the 3 targets
            f_shoot = adapter.transform(mk(-623.8, -231.2, 38.05, interior_id=140289))
            self.assertIn("安防设施拍照", f_shoot.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_shoot.extensions["hud_objective_nav"]["tone"], "safe")

            # 4. Left store -> construction scaffolding stairs
            f_stairs = adapter.transform(mk(-610.0, -265.0, 36.5))
            self.assertIn("工地楼梯入口", f_stairs.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_stairs.extensions["hud_objective_nav"]["vertical"], "上层")
            self.assertEqual(f_stairs.objective.current_id, "jewelry_setup1:roof_vent_and_plan")

            # 5. Mid scaffolding -> upper roof ladder
            f_mid = adapter.transform(mk(-593.5, -292.0, 46.0))
            self.assertIn("上层天台通道", f_mid.extensions["hud_objective_nav"]["label"])

            # 6. Top roof moving toward vantage point -> rooftop air vent
            adapter.transform(mk(-612.0, -250.0, 58.2))
            f_vantage = adapter.transform(mk(-625.8, -216.6, 58.4))
            self.assertIn("屋顶空调通风口", f_vantage.extensions["hud_objective_nav"]["label"])
            self.assertEqual(f_vantage.extensions["hud_objective_nav"]["tone"], "safe")

            # 7. Driving back to Lester's garment factory
            f_back = adapter.transform(mk(-580.0, -320.0, 35.0, in_veh=True))
            self.assertIn("制衣厂", f_back.extensions["hud_objective_nav"]["label"])

    def test_long_stretch_fixed_escape_route_state_machine_priority_and_recording(self) -> None:
        from games.gta5.auto_analysis import AutoAnalyzer

        with tempfile.TemporaryDirectory() as tmp:
            route_path = Path(tmp) / "custom_route.json"
            state_path = Path(tmp) / "route_state.json"
            adapter = Gta5Adapter(escape_route_path=route_path, escape_state_path=state_path, waypoint_dir=Path(tmp))
            with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient") as mock_llm:
                mock_llm.return_value.is_configured = False
                analyzer = AutoAnalyzer(escape_route_path=route_path, escape_state_path=state_path)

            session_demo = "99999999999999999999999999999999"

            def mk(x: float, y: float, z: float, *, in_veh: bool = False, wanted: int = 3, flashing: bool = False) -> dict:
                return {
                    "timestamp": 1796990400000,
                    "source_session": session_demo,
                    "waypoint_ready": True,
                    "is_mission_active": True,
                    "active_mission_script": "lamar1",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": 0,
                    "location": {"x": x, "y": y, "z": z, "heading": 180.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": wanted,
                        "stars_flashing": flashing, "in_police_sight": not flashing,
                        "vehicle": "Buffalo (HP: 1000/1000)" if in_veh else "On Foot",
                    },
                    "nearby_police": [{"kind": "cruiser", "x": x - 40.0, "y": y, "z": z, "dist": 40.0, "in_sight": True}],
                    "active_objectives": [],
                }

            # Start escape demo manually via F9 command after telemetry establishes a valid session
            init_frame = adapter.transform(mk(-602.0, -1625.0, 27.0, in_veh=False, wanted=3)).model_dump(mode="json")
            analyzer._latest_frame = init_frame
            hint_start = analyzer.command("启动撤离")
            self.assertIsNotNone(hint_start)
            self.assertIn("已启动", hint_start.title)

            # Stage 1: after helicopter on catwalk (fixed route overrides generic evasion even with police nearby)
            f1 = adapter.transform(mk(-602.0, -1625.0, 27.0, in_veh=False, wanted=3))
            self.assertIn("穿过平台", f1.extensions["hud_objective_nav"]["label"])
            self.assertIn("跟随拉玛和斯崔奇", f1.extensions["guidance_direction"])
            self.assertEqual(f1.extensions["guidance_reminder_title"], "误入陷阱 · 立即撤离")

            # Stage 2: reach catwalk exit -> street pickup (stays on street_pickup while on foot)
            f2 = adapter.transform(mk(-592.8, -1642.5, 19.0, in_veh=False, wanted=3))
            self.assertIn("街口取车", f2.extensions["hud_objective_nav"]["label"])
            f2_wait = adapter.transform(mk(-598.5, -1676.0, 19.0, in_veh=False, wanted=3))
            self.assertIn("坐下三人", f2_wait.extensions["guidance_direction"])
            self.assertIn("已到街口", f2_wait.extensions["hud_objective_nav"]["sub"])

            # Stage 3: get in car -> advances to dirt road entry, then rail turn
            f3_dirt = adapter.transform(mk(-595.0, -1670.0, 19.0, in_veh=True, wanted=3))
            self.assertIn("土路", f3_dirt.extensions["hud_objective_nav"]["label"])
            self.assertIn("铁路隧道遮蔽路线", f3_dirt.extensions["guidance_direction"])

            f3_rail = adapter.transform(mk(-540.0, -1648.0, 19.0, in_veh=True, wanted=3))
            self.assertIn("铁路接入", f3_rail.extensions["hud_objective_nav"]["label"])

            # Stage 4: arrive rail join -> tunnel mouth
            f4 = adapter.transform(mk(-472.0, -1596.0, 22.0, in_veh=True, wanted=3))
            self.assertIn("隧道入口", f4.extensions["hud_objective_nav"]["label"])
            self.assertIn("驶入", f4.extensions["guidance_title"])

            # Stage 5a: inside tunnel moving toward wait spot -> "继续深入隧道"
            f5_deep = adapter.transform(mk(-430.0, -1555.0, 22.0, in_veh=True, wanted=3))
            self.assertIn("深入隧道", f5_deep.extensions["guidance_title"])

            # Stage 5b: arrive at tunnel wait spot while stars still active -> wait prompt
            f5_wait = adapter.transform(mk(-365.0, -1490.0, 22.0, in_veh=True, wanted=2, flashing=True))
            self.assertIn("停在这里", f5_wait.extensions["guidance_direction"])
            self.assertNotIn("消星成功", f5_wait.extensions["guidance_title"])

            # Stage 5c: stars actually reach 0 -> "消星成功"
            f_cleared = adapter.transform(mk(-365.0, -1490.0, 22.0, in_veh=True, wanted=0, flashing=False))
            self.assertIn("消星成功", f_cleared.extensions["guidance_title"])
            self.assertEqual(f_cleared.extensions["hud_objective_nav"]["tone"], "safe")

            # Test live F9 route recording + reload
            analyzer.tick(f3_rail.model_dump(mode="json"), None, busy=False, reading=False)
            self.assertIsNotNone(analyzer.command("开始录点"))
            rec_dirt = analyzer.command("录点 土路")
            self.assertIsNotNone(rec_dirt)
            self.assertIn("已记录第 1 个路点", rec_dirt.title)
            analyzer.tick(f4.model_dump(mode="json"), None, busy=False, reading=False)
            self.assertIn("已记录第 2 个路点", analyzer.command("录点 隧道").title)
            analyzer.tick(f5_wait.model_dump(mode="json"), None, busy=False, reading=False)
            self.assertIn("已记录第 3 个路点", analyzer.command("录点 等待").title)
            saved = analyzer.command("保存路线")
            self.assertIn("共保存 3 个路点", saved.body)
            self.assertTrue(route_path.is_file())
            # Restart with custom recorded route (test from >30m before recorded point 1)
            analyzer.command("启动撤离")
            f_custom = adapter.transform(mk(-590.0, -1660.0, 19.0, in_veh=True, wanted=3))
            self.assertIn("土路/铁路转弯点", f_custom.extensions["hud_objective_nav"]["label"])

    def test_hud_bottom_objective_nav_bar_and_compact_layout(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudOverlayWindow
        from core.models import HudHint

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        _ = app
        ui_theme = json.loads((GAME_DIR / "ui_theme.json").read_text(encoding="utf-8"))
        hud = HudOverlayWindow(games_dir=GAME_DIR.parent)
        hud.apply_theme("gta5", ui_theme, display_name="Grand Theft Auto V", secondary_action_label="任务/收集")
        hud.set_live_status("富兰克林 · 罗克福德山 · 步行 · 0星", accent_key="franklin")
        hud.render_hint(
            HudHint(
                game_id="gta5",
                hint_level="direction",
                title="节外生枝 · 潜行找园丁皮卡上屋檐",
                body="翻矮墙进院按 Ctrl 潜行，找到侧院低屋檐旁的园丁皮卡爬上车顶。",
                direction_deg=45.0,
            ),
            zone_label="罗克福德山",
        )
        hud.set_objective_nav(
            {
                "label": "园丁皮卡（爬车顶上屋檐）",
                "sub": "贴墙潜行绕到侧院皮卡旁，爬车顶再上低屋檐",
                "bearing_deg": 45.0,
                "distance_m": 22.4,
                "vertical": "上层",
                "tone": "warning",
            }
        )
        hud.reposition_to_target(rect_override=(0, 0, 1920, 1080))
        app.processEvents()
        self.assertTrue(hud._nav_bar.isVisible())
        self.assertTrue(hud._compass.isVisible())
        self.assertFalse(hud._nav_compass.isVisible())
        self.assertEqual(hud._compass._bearing_deg, 45.0)
        self.assertEqual(hud._nav_compass._bearing_deg, 45.0)
        self.assertIn("园丁皮卡", hud._nav_title_label.text())
        self.assertEqual(hud._nav_dist_label.text(), "22m")
        # Header badges and status bar must remain vertically compact (no vertical stretching bug)
        self.assertLessEqual(hud._tier_badge.height(), 32)
        self.assertLessEqual(hud._status_label.height(), 36)

        hud.set_objective_nav(None)
        app.processEvents()
        self.assertFalse(hud._nav_bar.isVisible())
        self.assertTrue(hud._compass.isVisible())
        self.assertEqual(hud._compass._bearing_deg, 45.0)
        hud.hide()

    def test_dual_panel_briefing_top_left_and_walkthrough_top_right(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)

        adapter = Gta5Adapter()
        mission_raw = dict(
            route_frame(),
            source_session="dual_s1",
            objective_text="在电脑上破解",
            is_cutscene_active=False,
            is_player_control_on=True,
            player_status={"hp": 80, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
        )
        mission_frame = adapter.transform(mission_raw).model_dump(mode="json")
        ctrl._on_telemetry(mission_frame)
        app.processEvents()

        # Left panel auto-shows gold/redline briefing with title, badge, and item count
        self.assertTrue(ctrl.collectibles_hud.isVisible())
        self.assertEqual(ctrl.collectibles_hud._title_badge.text(), "任务金牌与红线")
        self.assertTrue(ctrl.collectibles_hud._zone_badge.isVisible())
        self.assertTrue(ctrl.collectibles_hud._count_badge.isVisible())
        col_html = ctrl.collectibles_hud._list_label.text()
        self.assertIn("[金牌]", col_html)
        ctrl.collectibles_hud.render_briefing(
            "避免：不要被发现\n金牌：3 分钟内完成",
            badge_label="节外生枝",
            title="任务金牌与红线",
            footer_label="关闭 · 当前任务金牌要求",
            tag_styles=ctrl._hud_options("gta5").get("briefing_tag_tones"),
        )
        self.assertIn("[红线]", ctrl.collectibles_hud._list_label.text())
        self.assertIn("[金牌]", ctrl.collectibles_hud._list_label.text())
        ctrl._refresh_collectibles_hud()

        # Mission start stays on non-spoiler standby via structured kind="briefing", then 3 Alt+G presses cycle L1 -> L2 -> L3
        ctrl._on_ws_hud_hint(
            {
                "game_id": "gta5",
                "hint_level": "walkthrough",
                "title": "任意任务简报标题",
                "kind": "briefing",
                "body": mission_frame["extensions"]["mission_briefing"],
            }
        )
        app.processEvents()
        self.assertTrue(ctrl.hud.isVisible())
        self.assertIn("待命", ctrl.hud._title_label.text())
        self.assertFalse(ctrl.hud._nav_bar.isVisible())

        ctrl._handle_hotkey_action("progressive_guide")
        app.processEvents()
        self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
        self.assertFalse(ctrl.hud._nav_bar.isVisible())

        ctrl._handle_hotkey_action("progressive_guide")
        app.processEvents()
        self.assertEqual(ctrl.hud._tier_badge.text(), "L2 · 思路")
        self.assertFalse(ctrl.hud._nav_bar.isVisible())

        ctrl._handle_hotkey_action("progressive_guide")
        app.processEvents()
        self.assertEqual(ctrl.hud._tier_badge.text(), "L3 · 导航")
        self.assertIn("1.", ctrl.hud._body_label.text())
        self.assertTrue(ctrl.hud._nav_bar.isVisible())

        # Manual Num 2 dismisses left panel and respects the current scope
        ctrl._handle_hotkey_action("toggle_collectibles")
        app.processEvents()
        self.assertFalse(ctrl.collectibles_hud.isVisible())
        ctrl._on_telemetry(mission_frame)
        app.processEvents()
        self.assertFalse(ctrl.collectibles_hud.isVisible())

        # Re-open manually and then leave mission -> auto-hides when transitioning out
        ctrl._handle_hotkey_action("toggle_collectibles")
        ctrl._briefing_was_auto_shown = True
        self.assertTrue(ctrl.collectibles_hud.isVisible())
        freeroam_raw = {
            "source_session": "dual_s1",
            "is_mission_active": False,
            "active_mission_script": "freeroam",
            "protagonist": "Franklin",
            "location": {"x": 0.0, "y": -100.0, "z": 28.0, "zone_name": "Downtown"},
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0},
        }
        ctrl._on_telemetry(adapter.transform(freeroam_raw).model_dump(mode="json"))
        app.processEvents()
        self.assertFalse(ctrl.collectibles_hud.isVisible())

    def test_p0_01_protagonist_wanted_bars_tier_marks_and_briefing_reset(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import CollectiblesOverlayWindow, HudOverlayWindow
        from core.models import HudHint
        from core.poi_matcher import CollectibleNavSnapshot

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        _ = app
        adapter = Gta5Adapter()
        ui_theme = json.loads((GAME_DIR / "ui_theme.json").read_text(encoding="utf-8"))

        hud = HudOverlayWindow(games_dir=GAME_DIR.parent)
        hud.apply_theme("gta5", ui_theme, display_name="Grand Theft Auto V")
        manifest_hud = json.loads((GAME_DIR / "manifest.json").read_text(encoding="utf-8")).get("hud", {})
        from core.hud_status import read_hud_status
        dyn_keys = hud._theme.dynamic_accents.keys()
        self.assertTrue(hud._theme.flat_panel)
        self.assertEqual(hud._theme.left_rail_px, 4)
        self.assertEqual(hud._theme.top_accent_bar_px, 0)
        self.assertEqual(hud._theme.corner_radius_px, 0)
        self.assertEqual(hud._theme.badge_radius, 0)
        self.assertEqual(hud._theme.nav_radius_px, 0)
        self.assertEqual(hud._theme.collectibles_margin_top_px, 102)
        self.assertEqual(hud._theme.enter_ms, 140)
        self.assertEqual(hud._theme.fade_ms, 260)
        self.assertEqual(hud._theme.accent_transition_ms, 220)
        bg_c, fg_c = hud._theme.badge_colors()
        self.assertEqual(bg_c.name(), "#ffffff")
        self.assertEqual(fg_c.name(), "#101010")

        # Franklin -> Michael -> Trevor -> Wanted (blue rail + red stars/chips) -> Cleared
        for actor, expected_hex in (
            ("Franklin", "#5eb85c"),
            ("Michael", "#5ba4e5"),
            ("Trevor", "#ee8f3b"),
        ):
            raw = dict(route_frame(), protagonist=actor)
            raw["player_status"] = {**raw["player_status"], "wanted_level": 0}
            f = adapter.transform(raw)
            st = read_hud_status(manifest_hud, f.extensions, dyn_keys)
            hud.set_live_status(st["line"], accent_key=st["accent_key"], chips=st["chips"], signal_key=st["signal_key"])
            self.assertEqual(hud._theme.accent.name(), expected_hex)
            self.assertEqual(hud._theme.key_fill.name(), expected_hex)
            self.assertEqual(hud._theme.signal_color.name(), expected_hex)
            self.assertTrue(bool(hud._status_chips._chips))

        wanted_raw = dict(route_frame(), protagonist="Michael", is_mission_active=False, active_mission_script="")
        wanted_raw["player_status"] = {**wanted_raw["player_status"], "vehicle": "Buffalo", "stars_flashing": True, "in_police_sight": False}
        wanted_f = adapter.transform(wanted_raw)
        wanted_st = read_hud_status(manifest_hud, wanted_f.extensions, dyn_keys)
        hud.set_live_status(wanted_st["line"], accent_key=wanted_st["accent_key"], chips=wanted_st["chips"], signal_key=wanted_st["signal_key"])
        self.assertEqual(hud._dynamic_accent_key, "wanted")
        self.assertEqual(hud._theme.accent.name(), "#ef5350")
        self.assertEqual(hud._theme.signal_color.name(), "#5ba4e5")
        self.assertEqual(hud._theme.key_fill.name(), "#ef5350")
        self.assertTrue(any(c.get("pulse") for c in hud._status_chips._chips))
        self.assertTrue(any(c.get("meter") for c in hud._status_chips._chips))

        cleared_raw = dict(route_frame(), protagonist="Michael")
        cleared_raw["player_status"] = {**cleared_raw["player_status"], "wanted_level": 0}
        cleared_f = adapter.transform(cleared_raw)
        cleared_st = read_hud_status(manifest_hud, cleared_f.extensions, dyn_keys)
        hud.set_live_status(cleared_st["line"], accent_key=cleared_st["accent_key"], chips=cleared_st["chips"], signal_key=cleared_st["signal_key"])
        self.assertEqual(hud._theme.accent.name(), "#5ba4e5")
        self.assertEqual(hud._theme.signal_color.name(), "#5ba4e5")
        self.assertFalse(any(c.get("pulse") for c in hud._status_chips._chips))
        self.assertTrue(all(c["meter"]["value"] == 0 for c in hud._status_chips._chips if c.get("meter")))

        # Voice phase chip preserved alongside flat left-rail HUD
        hud.set_voice_phase("listening")
        self.assertEqual(hud._voice_chip.text(), "正在听")
        hud.set_voice_phase("playing")
        self.assertEqual(hud._voice_chip.text(), "播报中")
        hud.set_voice_phase(None)

        # Adapter L1 gold-only copy has no hardcoded Alt+G and evasion nav carries category_label
        from games.gta5.adapter import _format_l1_gold_only
        self.assertNotIn("Alt+G", _format_l1_gold_only("金牌：限时通关"))
        if isinstance(wanted_f.extensions.get("hud_objective_nav"), dict):
            self.assertEqual(wanted_f.extensions["hud_objective_nav"].get("category_label"), "避险")

        # Single-point distance color rule + category_label in nav title
        hud.set_objective_nav({"label": "安全目标", "bearing_deg": 0.0, "distance_m": 2.0, "tone": "accent", "category_label": "潜行"})
        self.assertIn("潜行", hud._nav_title_label.text())
        self.assertIn(hud._theme.safe.name(), hud._nav_dist_label.styleSheet())
        hud.set_objective_nav({"label": "危险目标", "bearing_deg": 0.0, "distance_m": 2.0, "tone": "danger", "category_label": "交战"})
        self.assertIn("交战", hud._nav_title_label.text())
        self.assertIn(hud._theme.danger.name(), hud._nav_dist_label.styleSheet())
        hud.hide()

        # Other games keep default non-flat behavior without left rail or 102px collectibles offset
        re4_theme = json.loads((GAME_DIR.parent / "re4_remake" / "ui_theme.json").read_text(encoding="utf-8"))
        hud.apply_theme("re4_remake", re4_theme, display_name="RE4")
        self.assertFalse(hud._theme.flat_panel)
        self.assertEqual(hud._theme.left_rail_px, 0)
        self.assertEqual(hud._theme.collectibles_margin_top_px, 16)
        hud.hide()

        # Left panel: briefing hanging-indent table + {toggle_key} + snapshot restore
        col = CollectiblesOverlayWindow(games_dir=GAME_DIR.parent)
        col.apply_theme("gta5", ui_theme)
        col.set_accent_colors("wanted", signal_key="michael")
        self.assertEqual(col._dynamic_accent_key, "wanted")
        self.assertEqual(col._theme.key_fill.name(), "#ef5350")
        self.assertEqual(col._theme.signal_color.name(), "#5ba4e5")
        self.assertEqual(col._theme.collectibles_margin_top_px, 102)
        col.render_briefing("金牌：快", badge_label="任务", title="任务金牌与红线", footer_label="{toggle_key} 关闭 · 当前任务金牌与红线")
        self.assertEqual(col._title_badge.text(), "任务金牌与红线")
        self.assertIn(col._bindings.toggle_collectibles, col._footer_label.text())
        self.assertNotIn("{toggle_key}", col._footer_label.text())
        self.assertIn("<table", col._list_label.text())
        empty_snap = CollectibleNavSnapshot(
            zone_id="DAVIS", zone_display_name="戴维斯", items=[], counters=[], total_remaining=0, zone_complete=False
        )
        col.render_snapshot(empty_snap)
        self.assertEqual(col._title_badge.text(), "全收集导航")
        self.assertIn(col._bindings.toggle_collectibles, col._footer_label.text())
        col.render_briefing("避免：受伤", badge_label="任务", title="任务金牌与红线", footer_label="旧简报页脚")
        col.render_snapshot(None)
        self.assertEqual(col._title_badge.text(), "全收集导航")
        self.assertIn(col._bindings.toggle_collectibles, col._footer_label.text())
        col.hide()


class GuideLauncherTests(unittest.TestCase):
    def test_capture_defaults_to_excluded_with_obs_opt_in(self):
        from core import hud_overlay
        from games.gta5.tools import launch_live_guide as launcher

        self.assertFalse(hud_overlay._INCLUDE_HUD_IN_CAPTURE)
        for args in (
            [],
            ["--auto-hide"],
            ["--include-in-capture"],
            ["--exclude-from-capture"],
            ["--include-in-capture", "--exclude-from-capture"],
            ["--no-hud"],
            ["--no-auto-analysis"],
            ["--screen-mode", "never"],
        ):
            with self.subTest(args=args), patch("sys.argv", ["guide", *args]), \
                    patch.object(launcher, "_health", return_value={}), \
                    patch.object(launcher, "_has_fresh_legacy_telemetry", return_value=False), \
                    patch.object(launcher, "_run_guide", return_value=0) as run:
                self.assertEqual(launcher.main(), 0)
                hud_args = run.call_args.args[2]
                if "--no-hud" in args:
                    self.assertIsNone(hud_args)
                else:
                    self.assertEqual(
                        "--include-in-capture" in hud_args,
                        ("--include-in-capture" in args and "--exclude-from-capture" not in args),
                    )
                    self.assertEqual("--auto-analysis" in hud_args, not {"--no-auto-analysis", "never"}.intersection(args))

    def test_watchdog_respects_clean_exit_and_limits_crash_retries(self):
        from contextlib import ExitStack
        from unittest.mock import Mock
        from games.gta5.tools import launch_live_guide as launcher

        for codes in ([0], [1, 0], [1, 1, 1]):
            with self.subTest(codes=codes), patch.object(launcher, "_record"), \
                    patch.object(launcher.subprocess, "Popen") as cli, \
                    patch.object(launcher, "_start") as start, ExitStack() as stack:
                terminal = cli.return_value
                terminal.poll.side_effect = [None] * len(codes) + [0]
                terminal.wait.return_value = 0
                start.side_effect = [Mock(pid=i, **{"poll.return_value": code}) for i, code in enumerate(codes)]
                self.assertEqual(launcher._run_guide(stack, ["cli"], ["--pinned"]), 0)
                self.assertEqual(start.call_count, len(codes))


class ProgressGuideTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from core.guide_agent import LlmGuideAgent
        from core.screen_capture import CapturedFrame

        self.adapter = Gta5Adapter()
        self.capture = Mock()
        self.capture.capture.return_value = CapturedFrame(ok=True, source="game_window", image_base64="test")
        client = Mock(is_configured=True, chat=AsyncMock(side_effect=RuntimeError("offline test")))
        self.engine = FileKnowledgeEngine()
        self.agent = LlmGuideAgent(self.engine, client, self.capture, adapters={"gta5": self.adapter})
        self.agent._log_correction = Mock()

    def frame(self, script, **kwargs):
        raw = dict(route_frame(script), player_status={"wanted_level": 0}, active_objectives=[])
        frame = self.adapter.transform({**raw, **kwargs})
        advisory = self.adapter.build_local_advisory(frame)
        if advisory:
            frame.extensions["local_advisory"] = advisory.model_dump(exclude_none=True)
        return frame

    async def test_no_blips_for_every_monitored_script_uses_one_auto_capture(self):
        from core.interfaces import GuideRequest

        mod = (GAME_DIR / "mod" / "GTAVTelemetryServer.cs").read_text(encoding="utf-8")
        table = mod.split("string[] KnownMissionScripts", 1)[1].split("};", 1)[0]
        scripts = re.findall(r'"([A-Za-z0-9_]+)"', table)
        self.assertGreaterEqual(len(scripts), 97)
        for script in scripts:
            with self.subTest(script=script):
                frame = self.frame(script)
                self.assertIsNone(frame.objective.current_id)
                self.assertIsNone(self.engine.build_context(frame)["active_story_node"])
                self.capture.capture.reset_mock()
                bundle = await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), frame)
                self.capture.capture.assert_called_once()
                self.assertFalse(self.capture.capture.call_args.kwargs["save"])
                self.assertEqual(bundle.screen_trigger_reason, "objective_pending")
                self.assertTrue(bundle.fallback_used)
                self.assertIn("待确认", bundle.tiers["direction"].hud_hint.title)

    async def test_confirmed_or_disabled_does_not_force_a_capture(self):
        from core.interfaces import GuideRequest

        frame = self.frame("agency_heist3b", objective_text="在电脑上破解")
        result = await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), frame)
        # Confirmed stage L1 stays spoiler-free (gold goals only), while L2/L3 reveal step details
        self.assertNotIn("下载进度", result.tiers["direction"].hud_hint.body)
        self.assertNotIn("地址与密码", result.tiers["direction"].hud_hint.body)
        self.assertIn("金牌", result.tiers["direction"].hud_hint.body)
        self.assertIn("下载进度", result.tiers["approach"].hud_hint.body)
        self.assertIn("下载完成", result.tiers["walkthrough"].hud_hint.body)
        pending = self.frame("agency_heist3b")
        await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步", screen_mode="never"), pending)
        self.agent.llm_client.is_configured = False
        await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), pending)
        self.capture.capture.assert_not_called()

    async def test_correction_survives_same_attempt_only(self):
        from core.interfaces import GuideRequest

        self.agent.llm_client.is_configured = False
        req = GuideRequest("gta5", "下一步", session_id="test", screen_mode="never")
        correction = GuideRequest("gta5", "下一步", player_correction="我在屋顶", session_id="test", screen_mode="never")
        for script, session in (("agency_heist3b", "a"), ("agency_heist3a", "a"), ("agency_heist3a", "b")):
            frame = self.frame(script, source_session=session)
            self.assertFalse((await self.agent.ask(req, frame)).correction_applied)
            await self.agent.ask(correction, frame)
            self.assertTrue((await self.agent.ask_progressive_bundle(req, frame)).correction_applied)
        self.frame(script, source_session=session, player_status={"is_dead": True, "hp": 0, "max_hp": 100})
        retry = self.frame(script, source_session=session, player_status={"hp": 100, "max_hp": 100})
        self.assertFalse((await self.agent.ask_progressive_bundle(req, retry)).correction_applied)

    async def test_failed_capture_does_not_infer_a_goal_from_route_cards(self):
        from core.interfaces import GuideRequest
        from core.screen_capture import CapturedFrame

        self.capture.capture.return_value = CapturedFrame(ok=False, source="unavailable")
        frame = self.frame("agency_heist3a")
        result = await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), frame)
        self.assertEqual(result.fallback_reason, "objective_pending")
        self.assertIn("待确认", result.tiers["direction"].hud_hint.title)
        self.agent.llm_client.chat.assert_not_awaited()

    async def test_correction_expiry_and_replacement_remove_old_history(self):
        from core.interfaces import GuideRequest
        from core.llm_client import LlmResponse

        frame = self.frame("agency_heist3b", source_session="a")
        chat = self.agent.llm_client.chat = AsyncMock(return_value=LlmResponse(
            content='{"title":"提示","body":"请继续"}', model="test", latency_ms=1,
        ))
        async def ask(question, correction=None):
            return await self.agent.ask(GuideRequest("gta5", question, player_correction=correction,
                                                     screen_mode="never"), frame)

        await ask("旧问题甲", "纠偏甲")
        self.assertTrue((await ask("继续")).correction_applied)
        self.assertIn("旧问题甲", str(chat.call_args.args[0]))
        await ask("新问题乙", "纠偏乙")
        self.assertNotIn("旧问题甲", str(chat.call_args.args[0]))
        self.assertIn("纠偏乙", str(chat.call_args.args[0]))
        with patch("core.guide_agent.time.monotonic", return_value=time.monotonic() + 301):
            self.assertFalse((await ask("之后呢")).correction_applied)
        self.assertNotIn("新问题乙", str(chat.call_args.args[0]))
        self.assertNotIn("纠偏乙", str(chat.call_args.args[0]))

    async def test_no_live_frame_quarantines_corrections_in_both_directions(self):
        from core.interfaces import GuideRequest

        self.agent.llm_client.is_configured = False
        frame = self.frame("agency_heist3b", source_session="a")
        question = GuideRequest("gta5", "下一步", screen_mode="never")
        correction = GuideRequest("gta5", "请纠偏", player_correction="我在屋顶", screen_mode="never")
        await self.agent.ask(correction, frame)
        self.assertFalse((await self.agent.ask(question, None)).correction_applied)
        await self.agent.ask(correction, None)
        self.assertFalse((await self.agent.ask_progressive_bundle(question, frame)).correction_applied)

    async def test_returning_to_same_scope_does_not_revive_any_client_or_bundle_cache(self):
        from core.interfaces import GuideRequest
        from core.llm_client import LlmResponse

        a = self.frame("agency_heist3b", source_session="first", objective_text="在电脑上破解")
        b = self.frame("agency_heist3b", source_session="second", objective_text="在电脑上破解")
        chat = self.agent.llm_client.chat = AsyncMock(return_value=LlmResponse(
            content='{"direction":{"title":"提示","body":"请继续"}}', model="test", latency_ms=1,
        ))
        for client in ("cli", "hud"):
            req = GuideRequest("gta5", "问旧进度", player_correction="旧纠偏", session_id=client, screen_mode="never")
            await self.agent.ask_progressive_bundle(req, a)
            await self.agent.ask_progressive_bundle(req, a)
        self.assertEqual(chat.await_count, 2)
        self.agent.observe_frame(b)
        self.agent.observe_frame(a)
        self.assertFalse(self.agent._bundle_cache)
        for client in ("cli", "hud"):
            req = GuideRequest("gta5", "新问题", session_id=client, screen_mode="never")
            self.assertFalse((await self.agent.ask_progressive_bundle(req, a)).correction_applied)
            self.assertNotIn("问旧进度", str(chat.call_args.args[0]))

    async def test_visual_candidates_scoped_by_route_and_truncated_json_retries_once(self):
        from core.interfaces import GuideRequest
        from core.llm_client import LlmResponse

        family3 = self.frame("family3")
        truncated = LlmResponse(content='{"target_poi_id":null,"direction":{"title":"追赶', model="test", latency_ms=1)
        complete = LlmResponse(
            content='{"direction":{"title":"追截教练车","body":"开皮卡追赶教练的房车。"},"approach":{"title":"思路","body":"紧跟上山。"},"walkthrough":{"title":"步骤","body":"1. 追上山腰别墅。"}}',
            model="test",
            latency_ms=2,
        )
        chat = self.agent.llm_client.chat = AsyncMock(side_effect=[truncated, complete])
        bundle = await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), family3)
        self.assertFalse(bundle.fallback_used)
        self.assertEqual(bundle.tiers["direction"].hud_hint.title, "追截教练车")
        self.assertEqual(chat.await_count, 2)
        self.assertGreaterEqual(chat.call_args_list[0].kwargs["max_tokens"], 4096)
        self.assertGreaterEqual(chat.call_args_list[1].kwargs["max_tokens"], 6144)
        prompt_text = str(chat.call_args_list[0].args[0])
        self.assertIn("[CANDIDATE STAGES FOR VISUAL MATCHING]", prompt_text)
        self.assertIn("marriage_counseling:chase_coach", prompt_text)
        self.assertIn("marriage_counseling:pull_house_and_escape", prompt_text)

        roof = self.frame("agency_heist3b")
        chat_roof = self.agent.llm_client.chat = AsyncMock(return_value=complete)
        await self.agent.ask_progressive_bundle(GuideRequest("gta5", "下一步"), roof)
        roof_prompt = str(chat_roof.call_args.args[0])
        self.assertIn("the_bureau_raid_roof_zh_1", roof_prompt)
        self.assertNotIn("the_bureau_raid_fire_crew_zh_1", roof_prompt)


class Gta5ServerTests(AioHTTPTestCase):
    async def get_application(self):
        return create_app()

    async def test_late_correction_and_delayed_answer_cannot_cross_save_boundary(self):
        from core.server import GUIDE_AGENT_KEY, HUB_KEY
        from core.llm_client import LlmResponse

        agent = self.app[GUIDE_AGENT_KEY]
        agent._log_correction = Mock()
        hub = self.app[HUB_KEY]
        publish = hub.publish_hud_hint = AsyncMock()

        async def load(save):
            raw = dict(route_frame("agency_heist3b"), source_session=save, objective_text="在电脑上破解")
            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id":"gta5", "raw":raw}) as reply:
                self.assertEqual(reply.status, 200)
            return hub.latest_frames["gta5"].extensions["guide_scope"]

        for path in ("ask", "progressive"):
            entered, release = asyncio.Event(), asyncio.Event()
            async def delayed(*args, **kwargs):
                entered.set()
                await release.wait()
                return LlmResponse(content='{"title":"旧回答","body":"旧内容"}', model="test", latency_ms=1)

            agent.llm_client = Mock(is_configured=True, chat=AsyncMock(side_effect=delayed))
            original = await load("a")
            payload = dict(game_id="gta5", question="旧问题", player_correction="旧纠偏", guide_scope=original,
                           screen_mode="never", push_to_hud=True)
            endpoint = "/api/v1/guide/" + path
            pending = asyncio.ensure_future(self.client.post(endpoint, json=payload))
            try:
                await asyncio.wait_for(entered.wait(), timeout=3)
                await load("b")
                publish.reset_mock()
                async with self.client.post(endpoint, json=payload) as rejected:
                    self.assertEqual(rejected.status, 409)
                self.assertEqual(agent.llm_client.chat.await_count, 1)
            finally:
                release.set()
            async with await pending as obsolete:
                self.assertEqual(obsolete.status, 409)
                self.assertEqual((await obsolete.json())["code"], "guide_context_changed")
            publish.assert_not_awaited()
            self.assertFalse(agent._bundle_cache)
            self.assertNotIn("gta5", agent._sessions)

    async def test_adapter_to_shared_server(self):
        frame = Gta5Adapter().transform(route_frame())
        async with self.client.post("/api/v1/telemetry", json=frame.model_dump(mode="json")) as reply:
            self.assertEqual(reply.status, 200)
        async with self.client.get("/api/v1/state/gta5") as reply:
            self.assertEqual(reply.status, 200)
            state = await reply.json()
        self.assertIn("突袭FIB", json.dumps(state, ensure_ascii=False))

    async def test_native_push_uses_local_advisory_and_schema_validation(self):
        raw = dict(route_frame(), transport="http_push")
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
            self.assertEqual(reply.status, 200)
        async with self.client.get("/api/v1/state/gta5") as reply:
            frame = validate_telemetry_dict(await reply.json())
        self.assertEqual(frame.source.transport, "http_push")
        self.assertEqual(frame.region.chapter, 5)
        self.assertTrue(frame.extensions["evasion_action"])
        self.assertTrue(frame.extensions["local_advisory"]["direction"])
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": []}) as reply:
            self.assertEqual(reply.status, 422)

    async def test_collection_refresh_and_save_reload(self):
        point = FileKnowledgeEngine().load_pack("gta5").pois[0]
        for session, ids in (("old", []), ("old", [point.poi_id]), ("new", [])):
            raw = dict(source_session=session, transport="http_push", story_completed=True,
                       location=point.position.model_dump(), is_mission_active=False,
                       collected_item_ids=ids, collection_status="complete")
            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
                self.assertEqual(reply.status, 200)
            async with self.client.get("/api/v1/state/gta5") as reply:
                frame = validate_telemetry_dict(await reply.json())
            self.assertEqual(frame.extensions["collection_status"], "complete")
            nearby = FileKnowledgeEngine().build_context(frame)["poi_match"]["nearby_pois"]
            self.assertEqual(point.poi_id in {item["poi_id"] for item in nearby}, not ids)

    async def test_f9_letter_location_answers(self):
        points = [p for p in FileKnowledgeEngine().load_pack("gta5").pois if p.category == "letter_scrap"]
        self.assertEqual(len({p.summary for p in points if p.summary}), 50)
        for guide in ("vandal", "gtamaster"):
            self.assertEqual({p.guide_numbers[guide] for p in points}, set(range(1, 51)))

        async def ask(point, question, height=None):
            loc = point.position.model_dump()
            if height is not None:
                loc["z"] = height
            raw = dict(location=loc, is_mission_active=False, active_mission_script="freeroam",
                       player_status={"wanted_level": 0}, collected_item_ids=[])
            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
                self.assertEqual(reply.status, 200)
            payload = dict(game_id="gta5", question=question, screen_mode="always", source="hud_quick_ask")
            async with self.client.post("/api/v1/guide/ask", json=payload) as reply:
                self.assertEqual(reply.status, 200)
                answer = await reply.json()
            self.assertEqual(answer["target_poi_id"], point.poi_id)
            self.assertEqual(answer["hud_hint"]["body"], point.summary)
            self.assertFalse(answer["used_screen"])
            return answer["hud_hint"]

        with patch("core.screen_capture.ScreenCaptureService.capture", side_effect=AssertionError("unexpected screenshot")):
            for point in points:
                with self.subTest(point=point.poi_id):
                    await ask(point, "附近的碎片到底在哪里？")
            self.assertIn("桥墩", (await ask(points[10], "这个点怎么找？"))["body"])
            self.assertIn("拱洞", (await ask(points[12], "我到了，怎么找不到？"))["body"])
            self.assertIn("上方", (await ask(points[13], "14号碎片在哪", 35))["title"])
            self.assertIn("碎石沟", (await ask(points[33], "在桥上还是桥下？"))["body"])

    async def test_stock_questions_without_capture(self):
        async def ask(question):
            payload = dict(game_id="gta5", question=question, screen_mode="always", source="hud_quick_ask")
            async with self.client.post("/api/v1/guide/ask", json=payload) as reply:
                self.assertEqual(reply.status, 200)
                answer = await reply.json()
            self.assertFalse(answer["used_screen"])
            self.assertEqual(answer["context_summary"]["source"], "local_knowledge")
            return answer["hud_hint"]["body"]

        with patch("core.screen_capture.ScreenCaptureService.capture", side_effect=AssertionError("screenshot")):
            for query, terms in [
                ("怎么炒股", ["大干一票", "分红", "另存"]),
                ("酒店暗杀买什么股", ["BET", "BIL", "BAWSAQ", "LCN"]),
                ("RWC", ["DEB", "RWC", "LCN"]),
                ("罪恶暗杀怎么投资", ["FRT", "FAC", "BAWSAQ"]),
                ("巴士暗杀怎么买", ["不要提前买", "VAP"]),
                ("工地暗杀股票", ["GCD", "LCN"]),
                ("股票卖点怎么看", ["回报率", "实时报价"]),
                ("BAWSAQ 打不开", ["LCN", "RWC"]),
                ("如何用手机买股票", ["投资组合", "主角"]),
            ]:
                body = await ask(query)
                for term in terms:
                    self.assertIn(term, body)
            for active in (True, False, False):
                raw = dict(route_frame("assassin_bus"), is_mission_active=active, player_status={"wanted_level": 0})
                async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
                    self.assertEqual(reply.status, 200)
                self.assertIn("VAP", await ask("现在买吗？" if active else "错过了还能补吗？"))

    async def test_native_briefing_once_after_cutscene(self):
        async with self.client.ws_connect("/ws/stream?game_id=gta5") as stream:
            messages = []
            for paused in (True, False, False, True, False):
                raw = dict(route_frame(), transport="http_push", is_cutscene_active=paused)
                async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
                    self.assertEqual(reply.status, 200)
                async with asyncio.timeout(3):
                    while True:
                        event = await stream.receive_json()
                        if event["type"] == "telemetry":
                            break
                        if event["type"] == "hud_hint":
                            messages.append(event["payload"]["title"])
            self.assertEqual(messages, ["任务红线与金牌"])

    async def test_file_bridge_publishes_briefing_and_clears_stale_objectives(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "telemetry.json"
            raw = dict(route_frame(), timestamp=time.time_ns() // 1_000_000)
            source.write_text(json.dumps(raw), encoding="utf-8")
            async with self.client.ws_connect("/ws/stream?game_id=gta5") as stream:
                bridge = asyncio.create_task(run_bridge(Gta5Adapter(source), str(self.client.make_url("/")), 0.02))
                try:
                    async with asyncio.timeout(5):
                        signals = {}
                        while not {"telemetry", "hud_hint"} <= signals.keys():
                            event = await stream.receive_json()
                            signals[event["type"]] = event["payload"]
                        self.assertEqual(signals["telemetry"]["objective"]["current_text"], "突袭FIB")
                        self.assertEqual(signals["telemetry"]["extensions"]["mission_approach"], "roof")
                        self.assertEqual(signals["hud_hint"]["title"], "任务红线与金牌")
                        self.assertIn("金牌", signals["hud_hint"]["body"])

                        raw["timestamp"] -= 10_000
                        source.write_text(json.dumps(raw), encoding="utf-8")
                        while True:
                            event = await stream.receive_json()
                            if event["type"] == "telemetry" and event["payload"]["extensions"].get("telemetry_stale"):
                                self.assertIsNone(event["payload"]["objective"])
                                break
                finally:
                    bridge.cancel()
                    with suppress(asyncio.CancelledError):
                        await bridge

    async def test_paused_same_scope_ask_succeeds_without_409(self):
        from core.server import GUIDE_AGENT_KEY, HUB_KEY
        from core.llm_client import LlmResponse

        agent = self.app[GUIDE_AGENT_KEY]
        hub = self.app[HUB_KEY]
        agent.llm_client = Mock(
            is_configured=True,
            chat=AsyncMock(return_value=LlmResponse(
                content='{"direction":{"title":"继续前进","body":"按指示绕到院子左侧。"}}',
                model="test",
                latency_ms=5,
            )),
        )

        raw = dict(route_frame("agency_heist3b"), source_session="savepause01", transport="http_push",
                   objective_text="在电脑上破解")
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
            self.assertEqual(reply.status, 200)
        scope = hub.latest_frames["gta5"].extensions["guide_scope"]

        # Simulate GTA V Pause Menu halting telemetry push for 10s when F9 takes focus
        hub._metrics["gta5"].last_received_mono -= 10.0

        for path in ("ask", "progressive"):
            payload = dict(
                game_id="gta5",
                question="下一步怎么进",
                guide_scope=scope,
                screen_mode="never",
                push_to_hud=False,
            )
            async with self.client.post(f"/api/v1/guide/{path}", json=payload) as reply:
                self.assertEqual(reply.status, 200)

        # Switching save scope while paused still rejects with 409
        stale_payload = dict(
            game_id="gta5",
            question="旧存档问题",
            guide_scope='["different_save",0,"agency_heist3b"]',
            screen_mode="never",
        )
        async with self.client.post("/api/v1/guide/ask", json=stale_payload) as rejected:
            self.assertEqual(rejected.status, 409)
            self.assertEqual((await rejected.json())["code"], "guide_context_changed")

    def test_long_stretch_wanted_stays_readonly_until_explicit_request_or_escape_route(self):
        session = "0123456789abcdef0123456789abcdef"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "waypoints"
            state_path = Path(tmp) / "state.json"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=state_path,
                waypoint_dir=wp_dir,
            )

            def mk_lamar(wanted: int, x: float = -590.0, y: float = -1640.0, z: float = 26.8) -> dict:
                return {
                    "timestamp": 1796990500000,
                    "source_session": session,
                    "waypoint_ready": True,
                    "is_mission_active": True,
                    "active_mission_script": "lamar1",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": x, "y": y, "z": z, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": wanted,
                        "in_police_sight": wanted > 0, "stars_flashing": False,
                        "vehicle": "Buffalo (HP: 900/1000)",
                    },
                    "nearby_police": [{"kind": "cruiser", "x": -520.0, "y": -1580.0, "z": 27.0, "dist": 92.0}] if wanted > 0 else [],
                    "active_objectives": [],
                }

            # Passive wanted telemetry stays silent (no auto evasion nav, no unrequested waypoint file)
            f1 = adapter.transform(mk_lamar(3))
            self.assertIsNone(f1.extensions.get("hud_objective_nav"))
            wp_file = wp_dir / f"sgg-waypoint-{session}.json"
            self.assertFalse(wp_file.exists())

            # Explicit user activation of fixed escape route writes authorized waypoint ONCE and does not repeat-overwrite
            from games.gta5.demo_routes import activate_long_stretch_escape
            activate_long_stretch_escape(state_path=state_path, source_session=session)
            adapter.transform(mk_lamar(3))
            self.assertTrue(wp_file.is_file())
            wp_payload = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertTrue(wp_payload["allow_mission"])
            self.assertTrue(wp_payload["explicit_request"])

            # Even if >15s elapses and game consumed or player moved waypoint, do not overwrite the same stage again
            wp_file.unlink()
            adapter._last_auto_evasion_wp = (
                adapter._last_auto_evasion_wp[0],
                adapter._last_auto_evasion_wp[1],
                adapter._last_auto_evasion_wp[2],
                adapter._last_auto_evasion_wp[3] - 60.0,
            )
            adapter.transform(mk_lamar(3, x=-592.0, y=-1642.0, z=26.8))
            self.assertFalse(wp_file.exists())

    def test_voice_telemetry_gaps_fixed_and_mission_briefing_preserved(self):
        from core.guide_agent import _summarize_voice_extensions

        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "waypoints"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
                waypoint_dir=wp_dir,
            )
            session = "abcdef0123456789abcdef0123456789"
            raw = {
                "timestamp": 1796990500000,
                "source_session": session,
                "waypoint_ready": True,
                "is_mission_active": True,
                "active_mission_script": "lamar1",
                "protagonist": "Franklin",
                "is_cutscene_active": False,
                "is_player_control_on": True,
                "location": {"x": -590.0, "y": -1640.0, "z": 26.8, "heading": 90.0, "zone_name": "La Puerta"},
                "player_status": {
                    "hp": 90, "max_hp": 100, "armor": 65, "money": 5000, "wanted_level": 0,
                    "in_combat": True, "is_in_cover": True, "is_shooting": False,
                    "current_weapon": "CarbineRifle",
                    "current_weapon_detail": {"name": "卡宾步枪", "ammo_loaded": 28, "ammo_max": 30, "ammo_in_case": 180, "ammo_total": 208},
                    "weapons": [
                        {"name": "卡宾步枪", "ammo_loaded": 28, "ammo_total": 208},
                        {"name": "粘弹", "ammo_loaded": None, "ammo_total": 5},
                    ],
                    "vehicle": "On Foot",
                },
                "active_objectives": [
                    {"role": "Destination_Route", "x": -620.0, "y": -1660.0, "z": 26.0, "distance_m": 36.0, "name": "撤离路口"}
                ],
            }
            frame = adapter.transform(raw)
            # Opening mission briefing uses structured kind="briefing"
            self.assertEqual(frame.extensions.get("guidance_reminder_title"), "任务红线与金牌")
            self.assertEqual(frame.extensions.get("guidance_reminder_kind"), "briefing")
            self.assertTrue(frame.extensions.get("guidance_reminder"))
            adv = adapter.build_local_advisory(frame)
            self.assertEqual(adv.reminder_kind, "briefing")

            # Voice telemetry completeness: session.in_combat, weapon/ammo (distinguishing loaded vs total), armor, progression_item_kinds
            self.assertTrue(frame.session.in_combat)
            voice_ext = _summarize_voice_extensions(frame.extensions)
            self.assertEqual(voice_ext["current_weapon"]["name"], "卡宾步枪")
            self.assertEqual(voice_ext["current_weapon"]["ammo_loaded"], 28)
            self.assertEqual(voice_ext["current_weapon"]["ammo_total"], 208)
            self.assertEqual(voice_ext["weapons"][0]["ammo_loaded"], 28)
            self.assertEqual(voice_ext["weapons"][0]["ammo_total"], 208)
            self.assertNotIn("ammo_loaded", voice_ext["weapons"][1])
            self.assertEqual(voice_ext["weapons"][1]["ammo_total"], 5)
            self.assertEqual(voice_ext["armor"], 65)
            self.assertIn("is_in_cover", voice_ext.get("active_player_states", []))
            pack = FileKnowledgeEngine().load_pack("gta5")
            self.assertEqual(pack.config.currency_names.get("cash"), "美元")
            self.assertIn("destination_route", pack.config.progression_item_kinds)

            # Direct shelter query answers immediately at 0ms using curated 3-spot routes and writes authorized allow_mission waypoint
            hint = adapter.answer_question("帮我找最近的藏身点", frame)
            self.assertIsNotNone(hint)
            self.assertIn("地铁隧道洞口", hint.title)
            wp_file = wp_dir / f"sgg-waypoint-{session}.json"
            self.assertTrue(wp_file.is_file())
            wp_data = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertTrue(wp_data["allow_mission"])
            self.assertTrue(wp_data["explicit_request"])

    def test_continuous_evasion_re_routes_waypoint_when_primary_compromised_and_supports_next_spot_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "waypoints"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=Path(tmp) / "state.json",
                waypoint_dir=wp_dir,
            )
            session = "f0e1d2c3b4a5968778695a4b3c2d1e0f"
            wp_file = wp_dir / f"sgg-waypoint-{session}.json"

            def mk_free_wanted(x: float, y: float, z: float, *, stars_flashing: bool = True, police: list[dict] | None = None) -> dict:
                return {
                    "timestamp": 1796990600000,
                    "source_session": session,
                    "waypoint_ready": True,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": x, "y": y, "z": z, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": 3,
                        "in_police_sight": not stars_flashing, "stars_flashing": stars_flashing,
                        "vehicle": "Buffalo (HP: 900/1000)",
                    },
                    "nearby_police": police or [],
                    "active_objectives": [],
                }

            # Passive wanted telemetry stays completely silent (no auto nav, no voice reminder, no unrequested waypoint file)
            f1 = adapter.transform(mk_free_wanted(-590.0, -1640.0, 27.0, stars_flashing=True))
            self.assertIsNone(f1.extensions.get("hud_objective_nav"))
            self.assertNotIn("voice_reminder", f1.extensions)
            self.assertFalse(wp_file.exists())

            f2 = adapter.transform(
                mk_free_wanted(
                    -670.0, -1700.0, 12.0,
                    stars_flashing=False,
                    police=[{"kind": "cruiser", "x": -678.0, "y": -1710.0, "z": 8.0, "dist": 10.0}],
                )
            )
            self.assertIsNone(f2.extensions.get("hud_objective_nav"))
            self.assertNotIn("voice_reminder", f2.extensions)
            self.assertFalse(wp_file.exists())

            # Explicit user request writes authorized waypoint, and consecutive "换一个躲避点" rotates through the 3 curated spots
            hint_first = adapter.answer_question("帮我找最近的藏身点", f2)
            self.assertIsNotNone(hint_first)
            self.assertTrue(wp_file.is_file())
            wp1 = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertTrue(wp1["explicit_request"])

            hint_next = adapter.answer_question("换一个躲避点", f2)
            self.assertIsNotNone(hint_next)
            self.assertNotEqual(hint_next.title, hint_first.title)
            wp2 = json.loads(wp_file.read_text(encoding="utf-8"))
            self.assertNotAlmostEqual(wp2["x"], wp1["x"], delta=10.0)

            hint_third = adapter.answer_question("再换一个躲避点", f2)
            self.assertIsNotNone(hint_third)
            self.assertNotIn(hint_third.title, {hint_first.title, hint_next.title})

    def test_three_tier_progressive_gating_armenian3_and_jewelry_setup1(self):
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        with tempfile.TemporaryDirectory() as tmp, patch("core.waypoint_picker.tempfile.gettempdir", return_value=tmp):
            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            # --- Part A: 《节外生枝》(armenian3) 3-tier progression ---
            adapter = Gta5Adapter()
            s_arm = "11223344556677889900aabbccddeeff"

            def mk_arm(x: float, y: float, z: float, *, interior_id: int = 0) -> dict:
                return {
                    "timestamp": 1796990700000,
                    "source_session": s_arm,
                    "waypoint_ready": True,
                    "is_mission_active": True,
                    "active_mission_script": "armenian3",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
                    "active_objectives": [],
                }

            # Before pressing Alt+G: nav & compass stay masked
            ctrl._on_telemetry(adapter.transform(mk_arm(-845.0, 159.0, 66.0)).model_dump(mode="json"))
            app.processEvents()
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(ctrl.hud._compass.isVisible())

            # 1st Alt+G -> L1 金牌 only (no solution spoilers, nav masked)
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
            l1_body = ctrl.hud._body_label.text()
            self.assertIn("金牌", l1_body)
            self.assertNotIn("矮墙", l1_body)
            self.assertNotIn("园丁皮卡", l1_body)
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(ctrl.hud._compass.isVisible())

            # Walk into yard -> stage context changes, sticky tier keeps L1 until 2nd Alt+G;
            # 2nd Alt+G -> L2 思路 (text route hints, nav still masked!)
            ctrl._on_telemetry(adapter.transform(mk_arm(-810.0, 167.0, 70.6)).model_dump(mode="json"))
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L2 · 思路")
            self.assertIn("园丁皮卡", ctrl.hud._body_label.text())
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(ctrl.hud._compass.isVisible())

            # 3rd Alt+G -> L3 导航 (unlocks compass & nav bar!)
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L3 · 导航")
            self.assertTrue(ctrl.hud._nav_bar.isVisible())
            self.assertTrue(ctrl.hud._compass.isVisible())
            self.assertIn("园丁皮卡", ctrl.hud._nav_title_label.text())

            # Moving onto low roof updates L3 pointer seamlessly without snapping back to L1
            ctrl._on_telemetry(adapter.transform(mk_arm(-800.5, 165.5, 74.0)).model_dump(mode="json"))
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L3 · 导航")
            self.assertIn("浴室窗", ctrl.hud._nav_title_label.text())

            # 4th Alt+G cycles back to L1 and hides pointer/nav again
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(ctrl.hud._compass.isVisible())

            # --- Part B: 《侦察珠宝店》(jewelry_setup1) 3-tier + L3 rooftop minimap waypoint ---
            s_jewel = "abcdef1234567890abcdef1234567890"
            wp_jewel = Path(tmp) / f"sgg-waypoint-{s_jewel}.json"
            adapter_j = Gta5Adapter(waypoint_dir=Path(tmp))

            def mk_jewel(x: float, y: float, z: float, *, interior_id: int = 0) -> dict:
                return {
                    "timestamp": 1796990800000,
                    "source_session": s_jewel,
                    "waypoint_ready": True,
                    "is_mission_active": True,
                    "active_mission_script": "jewelry_setup1",
                    "protagonist": "Michael",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
                    "active_objectives": [],
                }

            # Timing 1: outside store -> L1 gold goals only, no nav, no minimap waypoint
            ctrl._on_telemetry(adapter_j.transform(mk_jewel(-640.0, -242.0, 38.0)).model_dump(mode="json"))
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
            self.assertIn("8 分钟内完成", ctrl.hud._body_label.text())
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(wp_jewel.exists())

            # Timing 2: inside store -> 2nd Alt+G -> L2 text hints, no nav, no minimap waypoint
            ctrl._on_telemetry(adapter_j.transform(mk_jewel(-630.0, -234.0, 38.0, interior_id=140289)).model_dump(mode="json"))
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L2 · 思路")
            self.assertIn("警报键盘", ctrl.hud._body_label.text())
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            self.assertFalse(wp_jewel.exists())

            # Timing 3: outside store after photos -> 3rd Alt+G -> L3 stair walkthrough + compass + minimap waypoint
            ctrl._on_telemetry(adapter_j.transform(mk_jewel(-610.0, -265.0, 36.5, interior_id=0)).model_dump(mode="json"))
            app.processEvents()
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._tier_badge.text(), "L3 · 导航")
            self.assertIn("楼梯", ctrl.hud._body_label.text())
            self.assertTrue(ctrl.hud._nav_bar.isVisible())
            self.assertTrue(ctrl.hud._compass.isVisible())
            self.assertTrue(wp_jewel.is_file())
            wp_payload = json.loads(wp_jewel.read_text(encoding="utf-8"))
            self.assertTrue(wp_payload["allow_mission"])
            self.assertTrue(wp_payload["explicit_request"])
            self.assertAlmostEqual(wp_payload["x"], -593.59, delta=1.0)
            self.assertAlmostEqual(wp_payload["y"], -292.35, delta=1.0)

    def test_combat_tristate_ammo_unknowns_hud_switch_shelter_and_csharp_consumer_rules(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from games.gta5.auto_analysis import AutoAnalyzer

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        adapter = Gta5Adapter()
        base = {
            "timestamp": 1796990900000,
            "is_mission_active": False,
            "active_mission_script": "freeroam",
            "protagonist": "Franklin",
            "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0},
            "player_status": {"hp": 100, "max_hp": 100},
        }

        # 1) Pursuit or direct combat activates concise voice guidance.
        f_wanted_unknown = adapter.transform({
            **base,
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 3, "is_shooting": False},
        })
        self.assertIs(f_wanted_unknown.session.in_combat, True)

        f_wanted_false = adapter.transform({
            **base,
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 3, "in_combat": False, "is_shooting": False},
        })
        self.assertIs(f_wanted_false.session.in_combat, True)

        f_combat_true = adapter.transform({
            **base,
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "in_combat": True},
        })
        self.assertIs(f_combat_true.session.in_combat, True)

        # 2) Ammo read failure stays None (not 0) and distinguishes ammo_loaded vs ammo_total
        f_ammo_unknown = adapter.transform({
            **base,
            "player_status": {
                "hp": 100, "max_hp": 100, "wanted_level": 0,
                "current_weapon_detail": {"name": "卡宾步枪", "ammo_loaded": None, "ammo_max": 30, "ammo_in_case": None, "ammo_total": None},
                "weapons": [{"name": "卡宾步枪", "ammo_loaded": None, "ammo_total": None}],
            },
        })
        cw = f_ammo_unknown.extensions["current_weapon"]
        self.assertIsNone(cw["ammo_loaded"])
        self.assertIsNone(cw["ammo_in_case"])
        self.assertIsNone(cw["ammo_total"])
        self.assertEqual(cw["ammo_max"], 30)
        self.assertIsNone(f_ammo_unknown.extensions["weapons"][0]["ammo_loaded"])
        self.assertIsNone(f_ammo_unknown.extensions["weapons"][0]["ammo_total"])

        # 3) HUD & AutoAnalyzer do NOT locally intercept shelter / switch-shelter queries; they route to server/adapter
        with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            auto = AutoAnalyzer()
        auto._latest_frame = f_wanted_unknown.model_dump(mode="json")
        self.assertIsNone(auto.command("帮我找最近的藏身点"))
        self.assertIsNone(auto.command("换一个躲避点"))

        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), \
                patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
            ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True, auto_analysis=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)
        self.assertIsNone(ctrl._voice_command_hook("换一个躲避点"))
        with patch.object(ctrl, "_dispatch_ask") as dispatch_ask:
            ctrl._on_quick_ask_submitted("换一个躲避点", "direction", "", False)
            dispatch_ask.assert_called_once()
            self.assertEqual(dispatch_ask.call_args.kwargs["question"], "换一个躲避点")

        # 4) Structured briefing field & non-GTA game generic briefing (zero "金牌" hardcoding in core/)
        ctrl._on_telemetry(f_combat_true.model_dump(mode="json"))
        ctrl.collectibles_hud.hide()
        ctrl._on_ws_hud_hint({"game_id": "gta5", "title": "任务红线与金牌", "body": "普通提示"})
        self.assertFalse(ctrl.collectibles_hud.isVisible())

        re4_ctrl = HudAppController(app, "http://127.0.0.1:17899", "re4_remake", pinned=True)
        self.addCleanup(re4_ctrl.hud.hide)
        self.addCleanup(re4_ctrl.collectibles_hud.hide)
        re4_ctrl.collectibles_hud.render_briefing("目标：守住村庄广场\n注意：保留霰弹枪弹药", badge_label="村庄广场")
        self.assertEqual(re4_ctrl.collectibles_hud._title_badge.text(), "任务简报")
        self.assertEqual(re4_ctrl.collectibles_hud._count_badge.text(), "共 2 项")
        self.assertNotIn("金牌", re4_ctrl.collectibles_hud._title_badge.text())
        self.assertNotIn("金牌", re4_ctrl.collectibles_hud._count_badge.text())
        self.assertNotIn("金牌", re4_ctrl.collectibles_hud._footer_label.text())
        self.assertNotIn("金牌", re4_ctrl.collectibles_hud._list_label.text())

        # 5) C# source static contract inspection (note: NOT a substitute for .NET compilation/in-game execution)
        cs_text = (Path(__file__).resolve().parents[1] / "games" / "gta5" / "mod" / "GTAVTelemetryServer.cs").read_text(encoding="utf-8")
        self.assertIn("UpdateWaypoint(!isMissionActive && canControl, isMissionActive && canControl);", cs_text)
        self.assertNotIn("allowMissionWanted", cs_text)
        self.assertIn("bool freeRoamPermitted = freeRoam && explicitRequest;", cs_text)
        self.assertIn("bool missionPermitted = allowExplicitMission && allowMission && explicitRequest;", cs_text)
        self.assertIn('\\"waypoint\\": {47}', cs_text)
        self.assertIn("out bool? anyInSight", cs_text)
        self.assertIn("anyPoliceInSight = null;", cs_text)
        self.assertIn("int? inClip = null, maxClip = null, totalAmmo = null;", cs_text)
        self.assertIn("int? wTotal = null, wInClip = null;", cs_text)
        self.assertIn('\\"ammo_total\\":{2}', cs_text)

    def test_waypoint_non_authorized_queries_receipt_truthfulness_cross_session_cutscene_and_0star_switch(self) -> None:
        from games.gta5.demo_routes import activate_long_stretch_escape, read_control_state
        from games.gta5.evasion_copilot import EvasionSpot

        s1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        s2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            state_path = Path(tmp) / "escape_state.json"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=state_path,
                waypoint_dir=wp_dir,
            )

            def mk_frame(session: str, wanted: int = 3, *, cutscene: bool = False, receipt: str | None = None) -> dict:
                return {
                    "timestamp": 1796991000000,
                    "source_session": session,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": cutscene,
                    "is_player_control_on": not cutscene,
                    "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100, "max_hp": 100, "wanted_level": wanted,
                        "in_police_sight": wanted > 0, "stars_flashing": False,
                        "vehicle": "Buffalo (HP: 900/1000)",
                    },
                    "nearby_police": [],
                    "active_objectives": [],
                }

            f1 = adapter.transform(mk_frame(s1, wanted=3))
            wp_s1 = wp_dir / f"sgg-waypoint-{s1}.json"
            wp_s2 = wp_dir / f"sgg-waypoint-{s2}.json"

            # 1) Non-authorized / negated / cover-mechanic questions MUST NOT write waypoints
            for q in ("怎么使用掩体", "掩体怎么用", "不要设置躲避点", "别设置避险点", "不要设导航"):
                self.assertIsNone(adapter.answer_question(q, f1), f"Should not intercept {q!r}")
                self.assertFalse(wp_s1.exists(), f"Should not write waypoint for {q!r}")

            # 2) Explicit shelter request MUST NOT claim 已设地图导航 before receipt; updates accurately on rejected vs sent
            hint_req = adapter.answer_question("帮我找最近的藏身点", f1)
            self.assertIsNotNone(hint_req)
            self.assertNotIn("已在游戏地图标出", hint_req.body)
            self.assertNotIn("已设地图导航", hint_req.body)
            self.assertIn("已发送地图导航请求", hint_req.body)
            self.assertTrue(wp_s1.is_file())
            tok = json.loads(wp_s1.read_text(encoding="utf-8"))["id"]

            f_pending = adapter.transform(mk_frame(s1, wanted=3, receipt=None))
            self.assertNotIn("已设地图导航", f_pending.extensions["hud_objective_nav"]["sub"])
            self.assertIn("待确认", f_pending.extensions["hud_objective_nav"]["sub"])

            f_rejected = adapter.transform(mk_frame(s1, wanted=3, receipt=f"rejected:{tok}"))
            self.assertNotIn("已设地图导航", f_rejected.extensions["hud_objective_nav"]["sub"])
            self.assertIn("未生效", f_rejected.extensions["hud_objective_nav"]["sub"])

            sent_raw = mk_frame(s1, wanted=3, receipt=f"sent:{tok}")
            current_wp = json.loads(wp_s1.read_text(encoding="utf-8"))
            sent_raw["waypoint"] = {"x": current_wp["x"], "y": current_wp["y"], "z": 30.}
            f_sent = adapter.transform(sent_raw)
            self.assertIn("已设地图导航", f_sent.extensions["hud_objective_nav"]["sub"])

            # 3) Escape-route authorization clears on session switch AND cutscene so expired waypoints never replay
            wp_s1.unlink(missing_ok=True)
            activate_long_stretch_escape(state_path=state_path, source_session=s1)
            adapter.transform(mk_frame(s1, wanted=3))
            self.assertTrue(wp_s1.is_file())

            # Switching to a new save/session invalidates escape route & prevents writing waypoint for s2
            adapter.transform(mk_frame(s2, wanted=3))
            self.assertFalse(wp_s2.exists())
            self.assertFalse(adapter.escape_tracker.active)
            self.assertFalse(read_control_state(state_path).get("active"))

            # Re-activating on s2 then entering cutscene clears authorization so exiting cutscene does NOT write stale wp
            activate_long_stretch_escape(state_path=state_path, source_session=s2)
            adapter.transform(mk_frame(s2, wanted=3, cutscene=True))
            self.assertFalse(adapter.escape_tracker.active)
            self.assertFalse(read_control_state(state_path).get("active"))
            wp_s2.unlink(missing_ok=True)
            adapter.transform(mk_frame(s2, wanted=3, cutscene=False))
            self.assertFalse(wp_s2.exists())

            # 4) 0-star cross-frame switch preserves exclusion, single-spot exhaustion never re-selects, and session switch clears it
            two_routes_path = Path(tmp) / "two_routes.json"
            two_routes_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_a", "display_name": "测试点甲", "short_name": "测试点甲",
                        "stages": [{"id": "a1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "测试点甲", "sub": "甲", "hud_title": "测试点甲"}],
                    },
                    {
                        "route_id": "sp_b", "display_name": "测试点乙", "short_name": "测试点乙",
                        "stages": [{"id": "b1", "stage": 1, "x": -650.0, "y": -1700.0, "z": 20.0, "radius_m": 15.0, "label": "测试点乙", "sub": "乙", "hud_title": "测试点乙"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            adapter.curated_evasion.default_path = two_routes_path
            adapter.curated_evasion.custom_path = None
            adapter.curated_evasion.reset(clear_history=True)

            f_zero_1 = adapter.transform(mk_frame(s1, wanted=0))
            h_a = adapter.answer_question("帮我找最近的藏身点", f_zero_1)
            self.assertIn("测试点甲", h_a.title)

            # Another 0-star frame arrives -> must NOT wipe exclusion state before switching!
            f_zero_2 = adapter.transform(mk_frame(s1, wanted=0))
            h_b = adapter.answer_question("换一个躲避点", f_zero_2)
            self.assertIn("测试点乙", h_b.title)

            # Switching session clears exclusions cleanly back to nearest spot
            f_new_sess = adapter.transform(mk_frame(s2, wanted=0))
            h_reset = adapter.answer_question("帮我找最近的藏身点", f_new_sess)
            self.assertIn("测试点甲", h_reset.title)

            # Single-route config -> switching reports exhaustion and writes NO waypoint
            one_route_path = Path(tmp) / "one_route.json"
            one_route_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_only", "display_name": "测试孤点", "short_name": "测试孤点",
                        "stages": [{"id": "o1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "测试孤点", "sub": "孤", "hud_title": "测试孤点"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            adapter.curated_evasion.default_path = one_route_path
            adapter.curated_evasion.reset(clear_history=True)
            wp_s2.unlink(missing_ok=True)
            f_zero_3 = adapter.transform(mk_frame(s2, wanted=0))
            h_end = adapter.answer_question("再换一个躲避点", f_zero_3)
            self.assertIn("已遍历", h_end.title)
            self.assertFalse(wp_s2.exists())

    async def test_l1_no_spoiler_across_native_push_and_file_bridge_with_local_advisory(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        raw_armenian3 = {
            "timestamp": 1796991200000,
            "source_session": "cccccccccccccccccccccccccccccccc",
            "waypoint_ready": True,
            "transport": "http_push",
            "is_mission_active": True,
            "active_mission_script": "armenian3",
            "protagonist": "Franklin",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "interior_id": 0,
            "location": {"x": -845.0, "y": 159.0, "z": 66.0, "heading": 0.0, "zone_name": "Rockford Hills"},
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
            "active_objectives": [],
        }

        # Path 1: Native http_push through server.py (_adapt_telemetry -> injects local_advisory)
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw_armenian3}) as resp:
            self.assertEqual(resp.status, 200)
        async with self.client.get("/api/v1/state/gta5") as resp:
            native_frame = await resp.json()
        self.assertIn("local_advisory", native_frame["extensions"])
        self.assertNotIn("矮墙", native_frame["extensions"]["local_advisory"]["direction"])

        # Path 2: File-bridge path (adapter.transform + build_local_advisory -> POST /api/v1/telemetry)
        bridge_adapter = Gta5Adapter()
        bridge_frame_obj = bridge_adapter.transform(dict(raw_armenian3, source_session="dddddddddddddddddddddddddddddddd", transport="file_poll"))
        bridge_adv = bridge_adapter.build_local_advisory(bridge_frame_obj)
        self.assertIsNotNone(bridge_adv)
        bridge_frame_obj.extensions["local_advisory"] = bridge_adv.model_dump(exclude_none=True)
        async with self.client.post("/api/v1/telemetry", json=bridge_frame_obj.model_dump(mode="json")) as resp:
            self.assertEqual(resp.status, 200)
        async with self.client.get("/api/v1/state/gta5") as resp:
            bridge_frame = await resp.json()

        for label, frame_dict in (("native_http_push", native_frame), ("file_bridge", bridge_frame)):
            with self.subTest(path=label):
                with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                    ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
                self.addCleanup(ctrl.hud.hide)
                self.addCleanup(ctrl.collectibles_hud.hide)
                ctrl._on_telemetry(frame_dict)
                app.processEvents()

                # 1st Alt+G -> L1 gold goals only (MUST NOT leak 矮墙/园丁皮卡/翻墙 action spoilers!)
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
                self.assertEqual(ctrl.hud._tier_badge.text(), "L1 · 金牌")
                l1_text = ctrl.hud._body_label.text()
                self.assertIn("金牌", l1_text)
                self.assertNotIn("矮墙", l1_text)
                self.assertNotIn("园丁皮卡", l1_text)
                self.assertFalse(ctrl.hud._nav_bar.isVisible())

                # 2nd Alt+G -> L2 tactical approach (action hints revealed, nav still masked)
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
                self.assertEqual(ctrl.hud._tier_badge.text(), "L2 · 思路")
                self.assertIn("矮墙", ctrl.hud._body_label.text())
                self.assertFalse(ctrl.hud._nav_bar.isVisible())

                # 3rd Alt+G -> L3 numbered walkthrough + nav unlocked
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
                self.assertEqual(ctrl.hud._tier_badge.text(), "L3 · 导航")
                self.assertTrue(ctrl.hud._nav_bar.isVisible())

    def test_round3_positive_waypoint_auth_waypoint_ready_missing_pose_and_session_bound_escape(self) -> None:
        from games.gta5.auto_analysis import AutoAnalyzer
        from games.gta5.demo_routes import (
            LongStretchEscapeTracker,
            activate_long_stretch_escape,
            read_control_state,
            write_control_state,
        )
        from games.gta5.evasion_copilot import EvasionSpot

        s1 = "1234567890abcdef1234567890abcdef"
        s2 = "fedcba0987654321fedcba0987654321"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            state_path = Path(tmp) / "escape_state.json"
            adapter = Gta5Adapter(
                escape_route_path=Path(tmp) / "route.json",
                escape_state_path=state_path,
                waypoint_dir=wp_dir,
            )

            def mk_raw(sid: str, *, waypoint_ready: bool = True, heading: float | None = 90.0) -> dict:
                loc: dict = {"x": -590.0, "y": -1640.0, "z": 27.0, "zone_name": "La Puerta"}
                if heading is not None:
                    loc["heading"] = heading
                return {
                    "timestamp": 1796993000000,
                    "source_session": sid,
                    "waypoint_ready": waypoint_ready,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": loc,
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 3, "vehicle": "Buffalo (HP: 900/1000)"},
                    "nearby_police": [],
                    "active_objectives": [],
                }

            f_ready = adapter.transform(mk_raw(s1, waypoint_ready=True))
            wp_s1 = wp_dir / f"sgg-waypoint-{s1}.json"

            # Gap 1a: Positive authorization only — non-command / meta / negated / collectible questions MUST NOT write waypoints
            for q in ("躲避点是什么", "怎么设置导航", "我不想换一个躲避点", "下一个收集点在哪里"):
                self.assertIsNone(adapter.answer_question(q, f_ready), f"Must not intercept {q!r}")
                self.assertFalse(wp_s1.exists(), f"Must not write waypoint for {q!r}")

            # Gap 1b: Without waypoint_ready=True, even an explicit shelter request MUST NOT write a waypoint file
            f_not_ready = adapter.transform(mk_raw(s1, waypoint_ready=False))
            hint_nr = adapter.answer_question("帮我找最近的藏身点", f_not_ready)
            self.assertIsNotNone(hint_nr)
            self.assertFalse(wp_s1.exists())
            self.assertNotIn("已发送地图导航请求", hint_nr.body)

            # Gap 5: Missing frame or missing heading -> report insufficient data, MUST NOT consume candidates or falsely say exhausted
            two_routes_path = Path(tmp) / "r3_two_routes.json"
            two_routes_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_a", "display_name": "测试点甲", "short_name": "测试点甲",
                        "stages": [{"id": "a1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "测试点甲", "sub": "甲", "hud_title": "测试点甲"}],
                    },
                    {
                        "route_id": "sp_b", "display_name": "测试点乙", "short_name": "测试点乙",
                        "stages": [{"id": "b1", "stage": 1, "x": -650.0, "y": -1700.0, "z": 20.0, "radius_m": 15.0, "label": "测试点乙", "sub": "乙", "hud_title": "测试点乙"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            adapter.curated_evasion.default_path = two_routes_path
            adapter.curated_evasion.custom_path = None
            adapter.curated_evasion.reset(clear_history=True)

            h_first = adapter.answer_question("帮我找最近的藏身点", f_ready)
            self.assertIn("测试点甲", h_first.title)
            wp_s1.unlink(missing_ok=True)

            h_none = adapter.answer_question("换一个躲避点", None)
            self.assertIsNotNone(h_none)
            self.assertIn("不足", h_none.title)
            self.assertNotIn("已遍历", h_none.title)
            self.assertFalse(wp_s1.exists())
            self.assertEqual(adapter._manual_excluded_spot_ids, set())

            f_no_heading = adapter.transform(mk_raw(s1, waypoint_ready=True, heading=None))
            h_no_hdg = adapter.answer_question("换一个躲避点", f_no_heading)
            self.assertIsNotNone(h_no_hdg)
            self.assertIn("不足", h_no_hdg.title)
            self.assertNotIn("已遍历", h_no_hdg.title)
            self.assertFalse(wp_s1.exists())
            self.assertEqual(adapter._manual_excluded_spot_ids, set())

            # Gap 2b: AutoAnalyzer & demo_routes reject missing frame/session, and legacy sessionless file MUST NOT bind to new session
            with patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient") as mock_llm:
                mock_llm.return_value.is_configured = False
                auto = AutoAnalyzer(escape_route_path=Path(tmp) / "route.json", escape_state_path=state_path)
            h_no_frame = auto.command("启动撤离")
            self.assertIn("无法启动", h_no_frame.title)
            self.assertFalse(read_control_state(state_path).get("active"))

            auto._latest_frame = {"game_id": "gta5", "extensions": {}}
            h_no_sess = auto.command("启动撤离")
            self.assertIn("无法启动", h_no_sess.title)
            self.assertFalse(read_control_state(state_path).get("active"))

            with self.assertRaises(ValueError):
                activate_long_stretch_escape(state_path=state_path, source_session=None)

            # Legacy sessionless active file on disk MUST be rejected and deactivated, NEVER bound to s2
            write_control_state({"active": True, "route_id": "long_stretch_escape", "activation_id": "legacy"}, path=state_path)
            tracker = LongStretchEscapeTracker(route_path=Path(tmp) / "route.json", state_path=state_path)
            tracker.sync_external_control(current_session=s2)
            self.assertFalse(tracker.active)
            self.assertFalse(read_control_state(state_path).get("active"))

    async def test_round3_dual_adapter_file_bridge_syncs_session_receipt_and_token_ownership(self) -> None:
        from core.interfaces import guide_scope
        from core.server import GUIDE_AGENT_KEY, HUB_KEY
        from games.gta5.evasion_copilot import EvasionSpot

        s1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        s2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            bridge_adapter = Gta5Adapter(waypoint_dir=wp_dir)
            server_adapter = self.app[GUIDE_AGENT_KEY].adapters["gta5"]
            self.assertIsNot(bridge_adapter, server_adapter)
            old_wp_dir = server_adapter._waypoint_dir
            server_adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, server_adapter, "_waypoint_dir", old_wp_dir)

            two_routes_path = Path(tmp) / "r3_dual_two.json"
            two_routes_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_a", "display_name": "双实例甲", "short_name": "双实例甲",
                        "stages": [{"id": "a1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "双实例甲", "sub": "甲", "hud_title": "双实例甲"}],
                    },
                    {
                        "route_id": "sp_b", "display_name": "双实例乙", "short_name": "双实例乙",
                        "stages": [{"id": "b1", "stage": 1, "x": -650.0, "y": -1700.0, "z": 20.0, "radius_m": 15.0, "label": "双实例乙", "sub": "乙", "hud_title": "双实例乙"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            old_default = server_adapter.curated_evasion.default_path
            old_custom = server_adapter.curated_evasion.custom_path
            server_adapter.curated_evasion.default_path = two_routes_path
            server_adapter.curated_evasion.custom_path = None
            server_adapter.curated_evasion.reset(clear_history=True)
            self.addCleanup(server_adapter.curated_evasion.reset, clear_history=True)
            self.addCleanup(setattr, server_adapter.curated_evasion, "custom_path", old_custom)
            self.addCleanup(setattr, server_adapter.curated_evasion, "default_path", old_default)

            def mk_raw(sid: str, *, receipt: str | None = None) -> dict:
                return {
                    "timestamp": 1796994000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "Buffalo (HP: 900/1000)"},
                    "nearby_police": [],
                    "active_objectives": [],
                }

            async def post_via_file_bridge(raw: dict) -> str | None:
                frame = bridge_adapter.transform(raw)
                adv = bridge_adapter.build_local_advisory(frame)
                if adv is not None:
                    frame.extensions["local_advisory"] = adv.model_dump(exclude_none=True)
                async with self.client.post("/api/v1/telemetry", json=frame.model_dump(mode="json")) as r:
                    self.assertEqual(r.status, 200)
                return guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            scope_s1 = await post_via_file_bridge(mk_raw(s1))
            async with self.client.post("/api/v1/guide/ask", json={"game_id": "gta5", "question": "帮我找最近的藏身点", "screen_mode": "never", "guide_scope": scope_s1}) as r:
                ans_a = await r.json()
            self.assertIn("双实例甲", ans_a["hud_hint"]["title"])

            async with self.client.post("/api/v1/guide/ask", json={"game_id": "gta5", "question": "换一个躲避点", "screen_mode": "never", "guide_scope": scope_s1}) as r:
                ans_b = await r.json()
            self.assertIn("双实例乙", ans_b["hud_hint"]["title"])
            tok_b = json.loads((wp_dir / f"sgg-waypoint-{s1}.json").read_text(encoding="utf-8"))["id"]

            # Foreign token receipt on s1 MUST NOT confirm server_adapter's tok_b
            await post_via_file_bridge(mk_raw(s1, receipt="sent:00000000000000000000000000000000"))
            self.assertIsNone(server_adapter._confirmed_wp_token)

            # Matching token receipt on s1 DOES confirm server_adapter's tok_b
            await post_via_file_bridge(mk_raw(s1, receipt=f"sent:{tok_b}"))
            self.assertEqual(server_adapter._confirmed_wp_token, tok_b)

            # File bridge switches to new save s2 -> server_adapter MUST reset exclusions and token ownership!
            scope_s2 = await post_via_file_bridge(mk_raw(s2, receipt=f"sent:{tok_b}"))
            self.assertEqual(server_adapter._manual_excluded_spot_ids, set())
            self.assertIsNone(server_adapter._confirmed_wp_token)
            async with self.client.post("/api/v1/guide/ask", json={"game_id": "gta5", "question": "帮我找最近的藏身点", "screen_mode": "never", "guide_scope": scope_s2}) as r:
                ans_s2 = await r.json()
            self.assertIn("双实例甲", ans_s2["hud_hint"]["title"])

    def test_round3_hud_l3_tier_waypoint_token_dedupe_and_user_retry_only(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        sid = "abcdef1234567890abcdef1234567890"
        with tempfile.TemporaryDirectory() as tmp, patch("core.waypoint_picker.tempfile.gettempdir", return_value=tmp):
            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            adapter = Gta5Adapter(waypoint_dir=Path(tmp))
            wp_file = Path(tmp) / f"sgg-waypoint-{sid}.json"

            def mk_jewel_stairs(*, receipt: str | None = None, interior_id: int = 0, x: float = -610.0, y: float = -265.0, z: float = 36.5) -> dict:
                raw = {
                    "timestamp": 1796995000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": True,
                    "active_mission_script": "jewelry_setup1",
                    "protagonist": "Michael",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
                    "active_objectives": [],
                }
                return adapter.transform(raw).model_dump(mode="json")

            # Enter mission outside store, visit store interior, then step outside to trigger rooftop stairs L3 waypoint
            ctrl._on_telemetry(mk_jewel_stairs(interior_id=0, x=-640.0, y=-242.0, z=38.0))
            ctrl._on_telemetry(mk_jewel_stairs(interior_id=140289, x=-630.0, y=-234.0, z=38.0))
            # Advance Alt+G to L3 -> writes waypoint with token t1
            ctrl._on_telemetry(mk_jewel_stairs())
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertTrue(wp_file.is_file())
            t1 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertEqual(ctrl._tier_wp_token, t1)

            # Pending dedupe: telemetry refresh MUST NOT rewrite
            wp_file.unlink()
            ctrl._on_telemetry(mk_jewel_stairs())
            self.assertFalse(wp_file.exists())

            # Rejection: telemetry refresh MUST NOT auto-rewrite!
            ctrl._on_telemetry(mk_jewel_stairs(receipt=f"rejected:{t1}"))
            self.assertFalse(wp_file.exists())
            ctrl._on_telemetry(mk_jewel_stairs())
            self.assertFalse(wp_file.exists())

            # User explicitly cycles Alt+G (L1 -> L2 -> L3) -> retries with new token t2!
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertTrue(wp_file.is_file())
            t2 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertNotEqual(t2, t1)

            # Timeout on t2: telemetry refresh MUST NOT auto-rewrite!
            wp_file.unlink()
            ctrl._tier_waypoint_timeout(t2)
            ctrl._on_telemetry(mk_jewel_stairs())
            self.assertFalse(wp_file.exists())

            # User explicitly retries L3 -> writes t3; confirmed receipt dedupes further retries
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertTrue(wp_file.is_file())
            t3 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertNotEqual(t3, t2)
            wp_file.unlink()
            ctrl._on_telemetry(mk_jewel_stairs(receipt=f"sent:{t3}"))
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertFalse(wp_file.exists())

    async def test_round4_readonly_shelter_queries_vs_explicit_waypoint_commands(self) -> None:
        from core.server import GUIDE_AGENT_KEY, HUB_KEY
        from core.interfaces import guide_scope
        from games.gta5.evasion_copilot import EvasionSpot

        sid = "33333333333333333333333333333333"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            server_adapter = self.app[GUIDE_AGENT_KEY].adapters["gta5"]
            old_wp_dir = server_adapter._waypoint_dir
            server_adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, server_adapter, "_waypoint_dir", old_wp_dir)

            two_routes_path = Path(tmp) / "r4_two.json"
            two_routes_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_a", "display_name": "测试首点", "short_name": "测试首点",
                        "stages": [{"id": "a1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "测试首点", "sub": "首", "hud_title": "测试首点"}],
                    },
                    {
                        "route_id": "sp_b", "display_name": "测试备选点", "short_name": "测试备选点",
                        "stages": [{"id": "b1", "stage": 1, "x": -650.0, "y": -1700.0, "z": 20.0, "radius_m": 15.0, "label": "测试备选点", "sub": "备", "hud_title": "测试备选点"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            old_default = server_adapter.curated_evasion.default_path
            old_custom = server_adapter.curated_evasion.custom_path
            server_adapter.curated_evasion.default_path = two_routes_path
            server_adapter.curated_evasion.custom_path = None
            server_adapter.curated_evasion.reset(clear_history=True)
            self.addCleanup(server_adapter.curated_evasion.reset, clear_history=True)
            self.addCleanup(setattr, server_adapter.curated_evasion, "custom_path", old_custom)
            self.addCleanup(setattr, server_adapter.curated_evasion, "default_path", old_default)

            raw = {
                "timestamp": 1796997000000,
                "source_session": sid,
                "waypoint_ready": True,
                "is_mission_active": False,
                "active_mission_script": "freeroam",
                "protagonist": "Franklin",
                "is_cutscene_active": False,
                "is_player_control_on": True,
                "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 3, "vehicle": "Buffalo (HP: 900/1000)"},
                "nearby_police": [],
                "active_objectives": [],
            }
            wp_path = wp_dir / f"sgg-waypoint-{sid}.json"

            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as r:
                self.assertEqual(r.status, 200)
            live_scope = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            # Read-only queries MUST return guidance WITHOUT writing waypoints or activating curated evasion
            for ro_q in ("请问去哪躲", "最近藏身点在哪", "备选点"):
                async with self.client.post(
                    "/api/v1/guide/ask",
                    json={"game_id": "gta5", "question": ro_q, "screen_mode": "never", "guide_scope": live_scope},
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    data = await resp.json()
                self.assertFalse(wp_path.exists(), f"Read-only query {ro_q!r} must NOT write waypoint")
                self.assertNotIn("已发送地图导航请求", data["hud_hint"]["body"])
                self.assertFalse(server_adapter.curated_evasion.active)
                self.assertEqual(server_adapter._manual_excluded_spot_ids, set())
                self.assertIsNone(server_adapter._manual_shelter_override)
                if ro_q == "备选点":
                    self.assertIn("测试备选点", data["hud_hint"]["title"] + data["hud_hint"]["body"])
                else:
                    self.assertIn("测试首点", data["hud_hint"]["title"] + data["hud_hint"]["body"])

            # Explicit waypoint-write commands with valid guide_scope DO write authorized waypoints
            for exp_q, expected_spot in (
                ("帮我导航到最近藏身点", "测试首点"),
                ("设避险导航", "测试首点"),
                ("换一个躲避点", "测试备选点"),
            ):
                wp_path.unlink(missing_ok=True)
                async with self.client.post(
                    "/api/v1/guide/ask",
                    json={"game_id": "gta5", "question": exp_q, "screen_mode": "never", "guide_scope": live_scope},
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    data = await resp.json()
                self.assertIn(expected_spot, data["hud_hint"]["title"])
                self.assertTrue(wp_path.is_file(), f"Explicit command {exp_q!r} must write waypoint")
                wp_data = json.loads(wp_path.read_text(encoding="utf-8"))
                self.assertTrue(wp_data["explicit_request"])
                self.assertTrue(wp_data["allow_mission"])

    async def test_round4_dual_adapter_wanted_manual_switch_updates_hud_display_and_receipts(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.interfaces import guide_scope
        from core.server import GUIDE_AGENT_KEY, HUB_KEY
        from games.gta5.evasion_copilot import EvasionSpot

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        sid = "44444444444444444444444444444444"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            bridge_adapter = Gta5Adapter(waypoint_dir=wp_dir)
            server_adapter = self.app[GUIDE_AGENT_KEY].adapters["gta5"]
            self.assertIsNot(bridge_adapter, server_adapter)
            old_wp_dir = server_adapter._waypoint_dir
            server_adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, server_adapter, "_waypoint_dir", old_wp_dir)

            two_routes_path = Path(tmp) / "r4_dual_two.json"
            two_routes_path.write_text(json.dumps({
                "schema_version": "1.0",
                "routes": [
                    {
                        "route_id": "sp_a", "display_name": "双实例甲", "short_name": "双实例甲",
                        "stages": [{"id": "a1", "stage": 1, "x": -595.0, "y": -1645.0, "z": 20.0, "radius_m": 15.0, "label": "双实例甲", "sub": "甲", "hud_title": "双实例甲"}],
                    },
                    {
                        "route_id": "sp_b", "display_name": "双实例乙", "short_name": "双实例乙",
                        "stages": [{"id": "b1", "stage": 1, "x": -650.0, "y": -1700.0, "z": 20.0, "radius_m": 15.0, "label": "双实例乙", "sub": "乙", "hud_title": "双实例乙"}],
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            old_default = server_adapter.curated_evasion.default_path
            old_custom = server_adapter.curated_evasion.custom_path
            server_adapter.curated_evasion.default_path = two_routes_path
            server_adapter.curated_evasion.custom_path = None
            server_adapter.curated_evasion.reset(clear_history=True)
            self.addCleanup(server_adapter.curated_evasion.reset, clear_history=True)
            self.addCleanup(setattr, server_adapter.curated_evasion, "custom_path", old_custom)
            self.addCleanup(setattr, server_adapter.curated_evasion, "default_path", old_default)

            def mk_wanted_raw(*, receipt: str | None = None) -> dict:
                return {
                    "timestamp": 1796998000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100,
                        "max_hp": 100,
                        "wanted_level": 3,
                        "in_police_sight": True,
                        "stars_flashing": False,
                        "vehicle": "Buffalo (HP: 900/1000)",
                    },
                    "nearby_police": [],
                    "active_objectives": [],
                }

            async def bridge_push_and_get_state(*, receipt: str | None = None) -> dict:
                raw = mk_wanted_raw(receipt=receipt)
                if receipt and receipt.startswith("sent:"):
                    target = json.loads((wp_dir / f"sgg-waypoint-{sid}.json").read_text(encoding="utf-8"))
                    raw["waypoint"] = {"x": target["x"], "y": target["y"], "z": 20.}
                frame = bridge_adapter.transform(raw)
                adv = bridge_adapter.build_local_advisory(frame)
                if adv is not None:
                    frame.extensions["local_advisory"] = adv.model_dump(exclude_none=True)
                async with self.client.post("/api/v1/telemetry", json=frame.model_dump(mode="json")) as r:
                    self.assertEqual(r.status, 200)
                async with self.client.get("/api/v1/state/gta5") as r:
                    self.assertEqual(r.status, 200)
                    return await r.json()

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            state0 = await bridge_push_and_get_state()
            ctrl._on_telemetry(state0)
            app.processEvents()
            live_scope = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            # First pick spot A then manually switch to spot B via server
            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "帮我导航到最近藏身点", "screen_mode": "never", "guide_scope": live_scope},
            ) as r:
                self.assertEqual(r.status, 200)
            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "换一个躲避点", "screen_mode": "never", "guide_scope": live_scope},
            ) as r:
                self.assertEqual(r.status, 200)
                ans_b = await r.json()
            self.assertIn("双实例乙", ans_b["hud_hint"]["title"])
            tok_b = json.loads((wp_dir / f"sgg-waypoint-{sid}.json").read_text(encoding="utf-8"))["id"]

            # Bridge pushes next wanted frame (pending receipt) -> HUD must display 双实例乙 + 待确认!
            state_pending = await bridge_push_and_get_state(receipt=None)
            ctrl._on_telemetry(state_pending)
            app.processEvents()
            self.assertIn("双实例乙", ctrl.hud._nav_title_label.text())
            self.assertIn("待确认", ctrl.hud._nav_sub_label.text())
            self.assertNotIn("已设地图导航", ctrl.hud._nav_sub_label.text())

            # Bridge pushes wanted frame with rejected:<tok_b> -> HUD must display 未生效 (NOT 已设地图导航)
            state_rej = await bridge_push_and_get_state(receipt=f"rejected:{tok_b}")
            ctrl._on_telemetry(state_rej)
            app.processEvents()
            self.assertIn("双实例乙", ctrl.hud._nav_title_label.text())
            self.assertIn("未生效", ctrl.hud._nav_sub_label.text())
            self.assertNotIn("已设地图导航", ctrl.hud._nav_sub_label.text())

            # Bridge pushes wanted frame with sent:<tok_b> -> HUD must display 已设地图导航
            state_sent = await bridge_push_and_get_state(receipt=f"sent:{tok_b}")
            ctrl._on_telemetry(state_sent)
            app.processEvents()
            self.assertIn("双实例乙", ctrl.hud._nav_title_label.text())
            self.assertIn("已设地图导航", ctrl.hud._nav_sub_label.text())

    def test_round4_hud_l3_receipt_oneshot_consumption_no_l1_l2_overwrite_and_no_sent_spam(self) -> None:
        import contextlib
        import io
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        sid = "55555555555555555555555555555555"
        with tempfile.TemporaryDirectory() as tmp, patch("core.waypoint_picker.tempfile.gettempdir", return_value=tmp):
            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            adapter = Gta5Adapter(waypoint_dir=Path(tmp))
            wp_file = Path(tmp) / f"sgg-waypoint-{sid}.json"

            def mk_jewel(*, receipt: str | None = None, interior_id: int = 0, x: float = -610.0, y: float = -265.0, z: float = 36.5) -> dict:
                raw = {
                    "timestamp": 1796999000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": True,
                    "active_mission_script": "jewelry_setup1",
                    "protagonist": "Michael",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
                    "active_objectives": [],
                }
                return adapter.transform(raw).model_dump(mode="json")

            ctrl._on_telemetry(mk_jewel(interior_id=0, x=-640.0, y=-242.0, z=38.0))
            ctrl._on_telemetry(mk_jewel(interior_id=140289, x=-630.0, y=-234.0, z=38.0))
            ctrl._on_telemetry(mk_jewel())

            # Advance to L3 -> writes t1
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertTrue(wp_file.is_file())
            t1 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]

            # First rejected:<t1> shows notice once
            ctrl._on_telemetry(mk_jewel(receipt=f"rejected:{t1}"))
            app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), "地图导航")

            # User switches to L1 -> consecutive sticky rejected:<t1> frames MUST NOT overwrite L1!
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            l1_title = ctrl.hud._title_label.text()
            self.assertNotEqual(l1_title, "地图导航")
            for _ in range(3):
                ctrl._on_telemetry(mk_jewel(receipt=f"rejected:{t1}"))
                app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), l1_title)

            # User switches to L2 -> consecutive sticky rejected:<t1> frames MUST NOT overwrite L2!
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            l2_title = ctrl.hud._title_label.text()
            self.assertNotEqual(l2_title, "地图导航")
            for _ in range(2):
                ctrl._on_telemetry(mk_jewel(receipt=f"rejected:{t1}"))
                app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), l2_title)

            # User actively retries L3 -> writes new token t2
            wp_file.unlink()
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertTrue(wp_file.is_file())
            t2 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertNotEqual(t2, t1)

            # Foreign session carrying sent:<t2> MUST NOT consume s1's pending token
            ctrl._waypoint_reply(f"sent:{t2}", session="66666666666666666666666666666666")
            self.assertEqual(ctrl._tier_wp_status, "pending")
            self.assertEqual(ctrl._tier_wp_token, t2)

            # Consecutive sticky sent:<t2> frames on matching session MUST log tier_waypoint=sent ONLY ONCE
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                for _ in range(3):
                    ctrl._on_telemetry(mk_jewel(receipt=f"sent:{t2}"))
                    app.processEvents()
            self.assertEqual(buf.getvalue().count("tier_waypoint=sent"), 1)
            self.assertEqual(ctrl._tier_wp_status, "confirmed")

    async def test_round5_dual_adapter_file_bridge_first_switch_excludes_displayed_la_puerta_metro(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.interfaces import guide_scope
        from core.server import GUIDE_AGENT_KEY, HUB_KEY

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        s1 = "66666666666666666666666666666666"
        s2 = "77777777777777777777777777777777"

        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            bridge_adapter = Gta5Adapter(waypoint_dir=wp_dir)
            server_adapter = self.app[GUIDE_AGENT_KEY].adapters["gta5"]
            self.assertIsNot(bridge_adapter, server_adapter)
            old_wp_dir = server_adapter._waypoint_dir
            server_adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, server_adapter, "_waypoint_dir", old_wp_dir)

            def mk_wanted_raw(sid: str, *, receipt: str | None = None) -> dict:
                return {
                    "timestamp": 1797001000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {
                        "hp": 100,
                        "max_hp": 100,
                        "wanted_level": 3,
                        "in_police_sight": True,
                        "stars_flashing": False,
                        "vehicle": "Buffalo (HP: 900/1000)",
                    },
                    "nearby_police": [],
                    "active_objectives": [],
                }

            async def push_bridge_frame(sid: str, *, receipt: str | None = None, strip_spot_id: bool = False) -> dict:
                frame = bridge_adapter.transform(mk_wanted_raw(sid, receipt=receipt))
                adv = bridge_adapter.build_local_advisory(frame)
                if adv is not None:
                    frame.extensions["local_advisory"] = adv.model_dump(exclude_none=True)
                payload = frame.model_dump(mode="json")
                if strip_spot_id:
                    payload["extensions"].pop("evasion_recommended_spot_id", None)
                    nav = payload["extensions"].get("hud_objective_nav")
                    if isinstance(nav, dict):
                        nav.pop("spot_id", None)
                async with self.client.post("/api/v1/telemetry", json=payload) as r:
                    self.assertEqual(r.status, 200)
                async with self.client.get("/api/v1/state/gta5") as r:
                    self.assertEqual(r.status, 200)
                    return await r.json()

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            # Frame 1 via file-bridge: passive wanted MUST stay silent (no auto nav bar/compass)
            state1 = await push_bridge_frame(s1)
            ctrl._on_telemetry(state1)
            app.processEvents()
            self.assertIsNone(state1["extensions"].get("hud_objective_nav"))
            self.assertFalse(ctrl.hud._nav_bar.isVisible())
            scope_s1 = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            # Explicit activation picks nearest curated spot (地铁隧道洞口), then "换一个躲避点" switches away!
            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "帮我消星", "screen_mode": "never", "guide_scope": scope_s1},
            ) as r:
                self.assertEqual(r.status, 200)
                ans0 = await r.json()
            self.assertIn("地铁隧道洞口", ans0["hud_hint"]["title"])

            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "换一个躲避点", "screen_mode": "never", "guide_scope": scope_s1},
            ) as r:
                self.assertEqual(r.status, 200)
                ans1 = await r.json()
            new_title = ans1["hud_hint"]["title"]
            self.assertNotIn("地铁隧道洞口", new_title)
            self.assertTrue((wp_dir / f"sgg-waypoint-{s1}.json").is_file())

            # Next bridge frame updates HUD to the new spot + 待确认
            state2 = await push_bridge_frame(s1)
            ctrl._on_telemetry(state2)
            app.processEvents()
            self.assertNotIn("地铁隧道洞口", ctrl.hud._nav_title_label.text())
            self.assertIn("待确认", ctrl.hud._nav_sub_label.text())

            # On new session s2, passive frame is silent again; direct "换一个躲避点" skips nearest curated spot!
            state_s2 = await push_bridge_frame(s2, strip_spot_id=True)
            ctrl._on_telemetry(state_s2)
            app.processEvents()
            self.assertIsNone(state_s2["extensions"].get("hud_objective_nav"))
            scope_s2 = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "换一个躲避点", "screen_mode": "never", "guide_scope": scope_s2},
            ) as r:
                self.assertEqual(r.status, 200)
                ans_s2 = await r.json()
            self.assertNotIn("地铁隧道洞口", ans_s2["hud_hint"]["title"])

    def test_round5_hud_l3_reject_on_l1_and_timeout_on_l2_preserve_current_tier_and_retry(self) -> None:
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        sid = "88888888888888888888888888888888"
        with tempfile.TemporaryDirectory() as tmp, patch("core.waypoint_picker.tempfile.gettempdir", return_value=tmp):
            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)

            adapter = Gta5Adapter(waypoint_dir=Path(tmp))
            wp_file = Path(tmp) / f"sgg-waypoint-{sid}.json"

            def mk_jewel(*, receipt: str | None = None, interior_id: int = 0, x: float = -610.0, y: float = -265.0, z: float = 36.5) -> dict:
                raw = {
                    "timestamp": 1797002000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "waypoint_receipt": receipt,
                    "is_mission_active": True,
                    "active_mission_script": "jewelry_setup1",
                    "protagonist": "Michael",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "interior_id": interior_id,
                    "location": {"x": x, "y": y, "z": z, "heading": 0.0, "zone_name": "Rockford Hills"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
                    "active_objectives": [],
                }
                return adapter.transform(raw).model_dump(mode="json")

            ctrl._on_telemetry(mk_jewel(interior_id=0, x=-640.0, y=-242.0, z=38.0))
            ctrl._on_telemetry(mk_jewel(interior_id=140289, x=-630.0, y=-234.0, z=38.0))
            ctrl._on_telemetry(mk_jewel())

            # Advance to L3 -> writes t1
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertTrue(wp_file.is_file())
            t1 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]

            # Case A: Switch back to L1 BEFORE first rejected:<t1> arrives
            wp_file.unlink()
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            l1_title = ctrl.hud._title_label.text()
            self.assertNotEqual(l1_title, "地图导航")

            ctrl._on_telemetry(mk_jewel(receipt=f"rejected:{t1}"))
            app.processEvents()
            self.assertEqual(ctrl._tier_wp_status, "rejected")
            self.assertIsNone(ctrl._tier_wp_token)
            self.assertEqual(ctrl.hud._title_label.text(), l1_title)
            self.assertFalse(wp_file.exists())

            # Passive telemetry does NOT auto-rewrite; user cycling L2 -> L3 actively retries with new token t2
            ctrl._on_telemetry(mk_jewel(receipt=f"rejected:{t1}"))
            app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), l1_title)
            self.assertFalse(wp_file.exists())

            ctrl._handle_hotkey_action("progressive_guide")  # L2
            ctrl._handle_hotkey_action("progressive_guide")  # L3 retry
            app.processEvents()
            self.assertTrue(wp_file.is_file())
            t2 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertNotEqual(t2, t1)

            # Case B: Switch to L1 -> L2 BEFORE timeout on t2 fires
            wp_file.unlink()
            ctrl._handle_hotkey_action("progressive_guide")  # L1
            ctrl._handle_hotkey_action("progressive_guide")  # L2
            app.processEvents()
            l2_title = ctrl.hud._title_label.text()
            self.assertNotEqual(l2_title, "地图导航")

            ctrl._tier_waypoint_timeout(t2)
            app.processEvents()
            self.assertEqual(ctrl._tier_wp_status, "timeout")
            self.assertIsNone(ctrl._tier_wp_token)
            self.assertEqual(ctrl.hud._title_label.text(), l2_title)
            self.assertFalse(wp_file.exists())

            # Passive telemetry does NOT auto-rewrite; user pressing Alt+G to L3 actively retries with new token t3
            ctrl._on_telemetry(mk_jewel())
            app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), l2_title)
            self.assertFalse(wp_file.exists())

            ctrl._handle_hotkey_action("progressive_guide")  # L3 retry
            app.processEvents()
            self.assertTrue(wp_file.is_file())
            t3 = json.loads(wp_file.read_text(encoding="utf-8"))["id"]
            self.assertNotEqual(t3, t2)

            # Confirmed receipt on t3 still dedupes further L3 cycles
            wp_file.unlink()
            ctrl._on_telemetry(mk_jewel(receipt=f"sent:{t3}"))
            app.processEvents()
            self.assertEqual(ctrl._tier_wp_status, "confirmed")
            for _ in range(3):
                ctrl._handle_hotkey_action("progressive_guide")
                app.processEvents()
            self.assertFalse(wp_file.exists())

    async def test_cp1252_and_utf8_stdout_logging_preserves_api_200_hud_chinese_and_non_encoding_errors(self) -> None:
        import contextlib
        import io
        import os
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.interfaces import guide_scope, safe_print
        from core.server import HUB_KEY

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
        sid = "99999999999999999999999999999999"

        raw_wanted = {
            "timestamp": 1797003000000,
            "source_session": sid,
            "waypoint_ready": True,
            "is_mission_active": False,
            "active_mission_script": "freeroam",
            "protagonist": "Franklin",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
            "player_status": {
                "hp": 100,
                "max_hp": 100,
                "wanted_level": 3,
                "in_police_sight": True,
                "stars_flashing": False,
                "vehicle": "Buffalo (HP: 900/1000)",
            },
            "nearby_police": [],
            "active_objectives": [],
        }

        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw_wanted}) as r:
            self.assertEqual(r.status, 200)
        live_scope = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

        adapter_j = Gta5Adapter()
        raw_jewel = {
            "timestamp": 1797003001000,
            "source_session": sid,
            "waypoint_ready": True,
            "is_mission_active": True,
            "active_mission_script": "jewelry_setup1",
            "protagonist": "Michael",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "interior_id": 0,
            "location": {"x": -640.0, "y": -242.0, "z": 38.0, "heading": 0.0, "zone_name": "Rockford Hills"},
            "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 0, "vehicle": "On Foot"},
            "active_objectives": [],
        }
        frame_jewel = adapter_j.transform(raw_jewel).model_dump(mode="json")

        # 1) Strict cp1252 stdout: API returns 200 with intact Chinese, HUD renders intact Chinese, no UnicodeEncodeError
        cp1252_raw = io.BytesIO()
        cp1252_out = io.TextIOWrapper(cp1252_raw, encoding="cp1252", errors="strict")
        with contextlib.redirect_stdout(cp1252_out):
            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "最近藏身点在哪", "screen_mode": "never", "guide_scope": live_scope},
            ) as resp:
                self.assertEqual(resp.status, 200)
                ask_data = await resp.json()
            self.assertIn("最近藏身点", ask_data["hud_hint"]["title"])
            self.assertIn("地铁隧道洞口", ask_data["hud_hint"]["title"] + ask_data["hud_hint"]["body"])

            async with self.client.post(
                "/api/v1/guide/log",
                json={"game_id": "gta5", "hint_level": "direction", "title": "侦察珠宝店 · 金牌目标", "body": "保留中文原文"},
            ) as log_resp:
                self.assertEqual(log_resp.status, 200)

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)
            ctrl._on_telemetry(frame_jewel)
            ctrl._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl.hud._title_label.text(), "侦察珠宝店 · 金牌目标")

            ctrl._on_ask_finished(ask_data)
            app.processEvents()
            self.assertIn("最近藏身点", ctrl.hud._title_label.text())
            cp1252_out.flush()

        cp1252_text = cp1252_raw.getvalue().decode("cp1252")
        self.assertIn("[guide]", cp1252_text)
        self.assertIn("[guide_log]", cp1252_text)
        self.assertIn("[hud] cache_switch", cp1252_text)
        self.assertIn("[hud] ask_finished", cp1252_text)

        # 2) Strict UTF-8 stdout: preserves verbatim Chinese in logs as well as API and HUD
        utf8_raw = io.BytesIO()
        utf8_out = io.TextIOWrapper(utf8_raw, encoding="utf-8", errors="strict")
        with contextlib.redirect_stdout(utf8_out):
            async with self.client.post(
                "/api/v1/guide/ask",
                json={"game_id": "gta5", "question": "最近藏身点在哪", "screen_mode": "never", "guide_scope": live_scope},
            ) as resp:
                self.assertEqual(resp.status, 200)
                ask_utf8 = await resp.json()
            self.assertIn("地铁隧道洞口", ask_utf8["hud_hint"]["title"])

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
                ctrl_u8 = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
            self.addCleanup(ctrl_u8.hud.hide)
            self.addCleanup(ctrl_u8.collectibles_hud.hide)
            ctrl_u8._on_telemetry(frame_jewel)
            ctrl_u8._handle_hotkey_action("progressive_guide")
            app.processEvents()
            self.assertEqual(ctrl_u8.hud._title_label.text(), "侦察珠宝店 · 金牌目标")
            utf8_out.flush()

        utf8_text = utf8_raw.getvalue().decode("utf-8")
        self.assertIn("地铁隧道洞口", utf8_text)
        self.assertIn("侦察珠宝店 · 金牌目标", utf8_text)

        # 3) Non-encoding exceptions (e.g. OSError) MUST still propagate visibly
        class _BrokenStream:
            encoding = "cp1252"

            def write(self, _s: str) -> int:
                raise OSError("broken stdout")

            def flush(self) -> None:
                pass

        with self.assertRaises(OSError):
            safe_print("测试异常透传", file=_BrokenStream(), flush=True)
