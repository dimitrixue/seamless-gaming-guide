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
        self.assertEqual(frame.objective.current_id, "the_bureau_raid")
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
        legacy = Gta5Adapter(source=GAME_DIR / "samples" / "legacy_frame.json")
        sample = legacy.transform(legacy.read_raw())
        self.assertEqual(sample.game_id, "gta5")
        self.assertIsNone(sample.extensions["is_cutscene_active"])
        self.assertIsNone(sample.objective)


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
