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

    def test_missing_data_stays_unknown_and_wheel_ids_round_trip(self):
        adapter = Gta5Adapter()
        raw = {"is_mission_active": False, "location": {"zone_code": "PBOX"},
               "player_status": {"wanted_level": 0, "burst_wheel_ids": [0, 4]},
               "waypoint": {"x": 1, "y": 2}}
        frame = adapter.transform(raw)
        self.assertTrue(frame.capabilities.region)
        self.assertFalse(frame.capabilities.position)
        self.assertFalse(frame.capabilities.vitals)
        self.assertIsNone(frame.session.in_combat)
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
                   for p in sorted((GAME_DIR / "fixtures").glob("*.json"))]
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


class GuideLauncherTests(unittest.TestCase):
    def test_capture_defaults_to_visible_with_opt_out(self):
        from games.gta5.tools import launch_live_guide as launcher

        for args in ([], ["--auto-hide"], ["--exclude-from-capture"], ["--no-hud"],
                     ["--no-auto-analysis"], ["--screen-mode", "never"]):
            with self.subTest(args=args), patch("sys.argv", ["guide", *args]), \
                    patch.object(launcher, "_health", return_value={}), \
                    patch.object(launcher, "_has_fresh_legacy_telemetry", return_value=False), \
                    patch.object(launcher, "_run_guide", return_value=0) as run:
                self.assertEqual(launcher.main(), 0)
                hud_args = run.call_args.args[2]
                if "--no-hud" in args:
                    self.assertIsNone(hud_args)
                else:
                    self.assertEqual("--include-in-capture" in hud_args, "--exclude-from-capture" not in args)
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
        self.assertIn("等待下载", result.tiers["direction"].hud_hint.body)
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
