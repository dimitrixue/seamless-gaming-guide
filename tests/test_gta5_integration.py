import asyncio
from contextlib import suppress
import json
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch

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

    def test_story_retrieval_and_route_cards_for_generic_question(self):
        engine = FileKnowledgeEngine()
        adapter = Gta5Adapter()
        for script in ("prologue1", "armenian1", "armenian3", "family1", "agency_heist3b",
                       "finale_heist2a", "docks_heista", "docks_heistb"):
            with self.subTest(script=script):
                raw = dict(route_frame(script), active_objectives=[], player_status={"wanted_level": 0})
                frame = adapter.transform(raw)
                ctx = engine.build_context(frame, "怎么过？")
                self.assertIsNotNone(ctx["active_story_node"])
                cards = {c["card_id"] for c in ctx["matched_cards"]}
                self.assertEqual("sticky_pc" in cards, script == "docks_heista")
                if script == "armenian3":
                    self.assertIn("complications_window", cards)
                    self.assertIsNone(frame.extensions["objective_stage"])
                if script == "agency_heist3b":
                    self.assertIn("roof_parachute", cards)
                    self.assertNotIn("bureau_mop", cards)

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
        self.assertTrue(frame.objective.current_id.startswith("the_bureau_raid_roof_"))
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


class Gta5ServerTests(AioHTTPTestCase):
    async def get_application(self):
        return create_app()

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
