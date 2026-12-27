from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from jsonschema import ValidationError as JsonSchemaValidationError

from core.adapter_base import discover_manifests, discover_poll_adapters
from core.models import (
    CoordSystem,
    Vec3,
    compute_relative_bearing_deg,
    validate_telemetry_dict,
)
from core.server import create_app
from games.bannerlord2.adapter import Bannerlord2Adapter
from games.gta5.adapter import Gta5Adapter
from games.re4_remake.adapter import Re4RemakeAdapter, _push_loop
from games.re4_remake.tools.launch_live_guide import _describe_telemetry_source
from games.slime_rancher2.adapter import SlimeRancher2Adapter
from tests.http_case import HttpTestCase

LIVE_RE4_TELEMETRY = Path(r"E:\RE\RE4\reframework\data\telemetry_state.json")


class TestUnifiedSchemasAndAdapters(unittest.TestCase):
    def test_discover_all_four_games(self) -> None:
        discovered = discover_manifests()
        self.assertEqual(
            set(discovered.keys()),
            {"re4_remake", "gta5", "bannerlord2", "slime_rancher2"},
        )
        for game_id, info in discovered.items():
            self.assertIsNotNone(info["ui_theme"], f"{game_id} missing ui_theme.json")
            self.assertIn("palette", info["ui_theme"])
            self.assertIn("coord_system", info["manifest"])

    def test_re4_adapter_fixture_and_live_snapshot(self) -> None:
        sample = {
            "timestamp": "2026-11-27T14:49:20Z",
            "stage_id": "40200",
            "stage_name": "st40_200",
            "position": {"x": -30.7, "y": 0.02, "z": 8.18},
            "heading_yaw_deg": 114.3,
            "camera": {
                "position": {"x": -31.8, "y": 1.9, "z": 9.3},
                "yaw_deg": -57.8,
                "pitch_deg": -14.3,
                "is_event_camera": False,
            },
            "health": 707,
            "max_health": 1260,
            "health_ratio": 0.561111,
            "money_ptas": 500,
            "spinel_count": 0,
            "campaign": {
                "campaign_mode": "main",
                "chapter_id": 21100,
                "chapter_name": "cp10_chp1_1",
                "chapter_number": 1,
                "difficulty_label": "标准",
                "save_count": 2,
            },
            "objective": {"purpose_id": 1103, "purpose_text": "前往湖畔"},
            "map_state": {"map_scene_name": "MapScene01", "player_floor_id": 0, "location_id": 40000},
            "player_state": {"is_battle": False, "in_safe_room": False},
            "game_state": {"is_combat_state": False, "is_playing_event": False},
            "nearby_enemies": [
                {
                    "kind_id": 200000,
                    "kind_name": "ch1_c0z0",
                    "position": {"x": -10.2, "y": 0.0, "z": 8.0},
                    "distance": 20.5,
                    "health": 540,
                    "max_health": 540,
                    "is_dead": False,
                    "is_alert": False,
                }
            ],
            "world_items": {
                "stage_uncollected_count": 1,
                "nearby_items": [
                    {
                        "item_id": 119286400,
                        "name": "银质代币",
                        "count": 1,
                        "stage_id": 40200,
                        "position": {"x": -15.4, "y": 5.0, "z": -2.1},
                        "distance": 17.4,
                    }
                ],
            },
        }
        frame = Re4RemakeAdapter().transform(sample)
        self.assertEqual(frame.game_id, "re4_remake")
        self.assertEqual(frame.region.chapter, 1)
        self.assertEqual(frame.objective.current_text, "前往湖畔")
        self.assertEqual(frame.pose.coord_system.up_axis, "y")
        self.assertEqual(frame.economy.currencies["ptas"], 500.0)
        self.assertEqual(len(frame.entities.nearby_hostiles), 1)
        self.assertEqual(len(frame.entities.nearby_interactables), 1)

        if LIVE_RE4_TELEMETRY.is_file():
            live_adapter = Re4RemakeAdapter(source_path=LIVE_RE4_TELEMETRY)
            raw_live = live_adapter.read_raw()
            self.assertIsNotNone(raw_live)
            live_frame = live_adapter.transform(raw_live)
            self.assertEqual(live_frame.game_id, "re4_remake")
            self.assertEqual(
                live_frame.capabilities.position,
                live_frame.pose.position is not None,
            )

    def test_invalid_coordinates_and_ghost_partner(self) -> None:
        raw = {
            "position": {"x": True, "y": 0, "z": float("inf")},
            "partner": {"found": True, "position": {"x": 0, "y": 0, "z": 0}},
            "nearby_enemies": 4,
            "world_items": {"nearby_items": 10},
        }
        frame = Re4RemakeAdapter().transform(raw)
        self.assertFalse(frame.capabilities.position)
        self.assertEqual(frame.entities.allies, [])
        self.assertEqual(frame.entities.nearby_interactables, [])

    def test_collectibles_without_enemies_or_world_items(self) -> None:
        frame = Re4RemakeAdapter().transform({"collectibles": {
            "stage_remaining_blue_coins": [{"id": 1, "detected": False}],
            "stage_remaining_castellans": [{"id": 2, "detected": True}],
        }})
        self.assertTrue(frame.capabilities.entities)
        items = frame.entities.nearby_interactables
        self.assertEqual([i.kind for i in items], ["blue_medallion", "clockwork_castellan"])
        self.assertEqual([i.detected for i in items], [False, True])

    def test_launcher_labels_stale_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text('{"position":{"x":1,"y":2,"z":3}}', encoding="utf-8")
            self.assertIn("已就绪", _describe_telemetry_source(path))
            os.utime(path, (1, 1))
            self.assertIn("历史快照", _describe_telemetry_source(path))

    def test_heterogeneous_scaffolds_pass_schema(self) -> None:
        gta_frame = Gta5Adapter().transform(
            {
                "position": {"x": 210.5, "y": -840.2, "z": 30.1},
                "heading_yaw_deg": 45.0,
                "health": 180,
                "max_health": 200,
                "armor": 50,
                "cash": 12500,
                "zone_name": "Legion Square",
                "wanted_level": 2,
                "in_vehicle": True,
                "vehicle_name": "Kuruma",
            }
        )
        self.assertEqual(gta_frame.pose.coord_system.up_axis, "z")
        self.assertEqual(gta_frame.extensions["wanted_level"], 2)

        mb_frame = Bannerlord2Adapter().transform(
            {
                "mode": "campaign_map",
                "campaign_day": 42,
                "settlement_name": "Poros",
                "position": {"x": 380.0, "y": 290.0, "z": 12.0},
                "denars": 14800,
                "influence": 75,
                "party_size": 68,
            }
        )
        self.assertEqual(mb_frame.session.mode, "campaign_map")
        self.assertEqual(mb_frame.economy.currencies["denars"], 14800.0)
        self.assertEqual(mb_frame.extensions["party_size"], 68)

        sr_frame = SlimeRancher2Adapter().transform({})
        self.assertFalse(sr_frame.capabilities.position)
        self.assertTrue(sr_frame.capabilities.screen_capture)

    def test_invalid_payload_rejected(self) -> None:
        with self.assertRaises(JsonSchemaValidationError):
            validate_telemetry_dict(
                {
                    "schema_version": "2.0",
                    "game_id": "re4_remake",
                    "timestamp": "2026-11-27T14:50:00Z",
                }
            )
        with self.assertRaises(JsonSchemaValidationError):
            validate_telemetry_dict(
                {
                    "schema_version": "1.0",
                    "game_id": "re4_remake",
                    "timestamp": "2026-11-27T14:50:00Z",
                    "unexpected_root_field": 123,
                }
            )

    def test_relative_bearing_y_up_and_z_up(self) -> None:
        # RE Engine: Y-up right-handed, north_+z -> right side is -X (+90 deg), left side is +X (-90 deg)
        y_up_rh = CoordSystem(up_axis="y", handedness="right", unit="meter", yaw_zero="north_+z")
        self.assertAlmostEqual(
            compute_relative_bearing_deg(Vec3(x=0, y=0, z=0), 0.0, Vec3(x=-10, y=0, z=0), y_up_rh),
            90.0,
            places=3,
        )
        self.assertAlmostEqual(
            compute_relative_bearing_deg(Vec3(x=0, y=0, z=0), 0.0, Vec3(x=10, y=0, z=0), y_up_rh),
            -90.0,
            places=3,
        )
        # Verified live RE4 Village Square geometry: W-870 house is right-front (~+54 deg)
        w870_bearing = compute_relative_bearing_deg(
            Vec3(x=19.859, y=0.568, z=1.470),
            -90.03,
            Vec3(x=3.458, y=4.784, z=-21.439),
            y_up_rh,
        )
        self.assertGreater(w870_bearing, 50.0)
        self.assertLess(w870_bearing, 58.0)

        # Unity: Y-up left-handed, north_+z -> right side is +X (+90 deg)
        y_up_lh = CoordSystem(up_axis="y", handedness="left", unit="meter", yaw_zero="north_+z")
        self.assertAlmostEqual(
            compute_relative_bearing_deg(Vec3(x=0, y=0, z=0), 0.0, Vec3(x=10, y=0, z=0), y_up_lh),
            90.0,
            places=3,
        )

        # RAGE / TaleWorlds: Z-up right-handed, north_+y -> ahead is +Y (0 deg), right is +X (+90 deg)
        z_up = CoordSystem(up_axis="z", handedness="right", unit="meter", yaw_zero="north_+y")
        self.assertAlmostEqual(
            compute_relative_bearing_deg(Vec3(x=0, y=0, z=0), 0.0, Vec3(x=0, y=10, z=0), z_up),
            0.0,
            places=3,
        )
        self.assertAlmostEqual(
            compute_relative_bearing_deg(Vec3(x=0, y=0, z=0), 0.0, Vec3(x=10, y=0, z=0), z_up),
            90.0,
            places=3,
        )


class TestBridgeDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_subsecond_changes_retries_and_identical_frames(self) -> None:
        first = {"timestamp": "2026-11-28T12:00:00Z", "position": {"x": 1, "y": 0, "z": 0}}
        moved = {**first, "position": {"x": 2, "y": 0, "z": 0}}
        frames = iter([first, first, first, moved, moved, {"health": 7}])
        received = []

        async def receive(request):
            data = await request.json()
            position = data["pose"]["position"]
            received.append(position["x"] if position else None)
            return web.json_response({}, status=503 if len(received) == 1 else 200)

        def read_next():
            frame = next(frames, None)
            if frame is None:
                raise asyncio.CancelledError
            return frame

        app = web.Application()
        app.router.add_post("/api/v1/telemetry", receive)
        async with TestServer(app) as server:
            with patch.object(Re4RemakeAdapter, "read_raw", side_effect=read_next), self.assertRaises(asyncio.CancelledError):
                await _push_loop(Path("unused"), str(server.make_url("/")), 0.001)
        self.assertEqual(received, [1, 1, 2, None])


class TestUnifiedServerEndpoints(HttpTestCase):
    async def get_application(self):
        return create_app()

    async def test_bad_guide_payloads_return_client_errors(self) -> None:
        for route in ("query", "ask", "progressive"):
            response = await self.client.post(f"/api/v1/guide/{route}", json=[])
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "payload_must_be_object")

    async def test_http_and_ws_end_to_end(self) -> None:
        games_resp = await self.client.get("/api/v1/games")
        self.assertEqual(games_resp.status, 200)
        games_body = await games_resp.json()
        self.assertEqual(
            set(games_body["games"].keys()),
            {"re4_remake", "gta5", "bannerlord2", "slime_rancher2"},
        )

        schema_resp = await self.client.get("/api/v1/schema")
        self.assertEqual(schema_resp.status, 200)
        schema_body = await schema_resp.json()
        self.assertEqual(schema_body["title"], "SeamlessGamingGuideTelemetryFrame")

        async with self.client.ws_connect("/ws/stream") as stream_ws:
            frame1 = {
                "schema_version": "1.0",
                "game_id": "gta5",
                "timestamp": "2026-11-27T14:50:00Z",
                "region": {"zone_name": "Vinewood"},
                "objective": {"current_text": "Meet Lester"},
                "session": {"in_combat": False},
                "vitals": {"health": 100, "max_health": 100, "health_ratio": 1.0},
            }
            post_resp = await self.client.post("/api/v1/telemetry", json=frame1)
            self.assertEqual(post_resp.status, 200)
            post_data = await post_resp.json()
            self.assertTrue(post_data["ok"])
            self.assertEqual(post_data["events_emitted"], 1)  # GAME_CONNECTED

            msg1 = await stream_ws.receive_json()
            msg2 = await stream_ws.receive_json()
            self.assertEqual({msg1["type"], msg2["type"]}, {"telemetry", "event"})

            frame2 = {
                "schema_version": "1.0",
                "game_id": "gta5",
                "timestamp": "2026-11-27T14:50:02Z",
                "region": {"zone_name": "Del Perro"},
                "objective": {"current_text": "Escape the police"},
                "session": {"in_combat": True},
                "vitals": {"health": 20, "max_health": 100, "health_ratio": 0.2},
            }
            post_resp2 = await self.client.post("/api/v1/telemetry", json=frame2)
            self.assertEqual(post_resp2.status, 200)
            post_data2 = await post_resp2.json()
            self.assertEqual(post_data2["events_emitted"], 4)  # REGION, OBJECTIVE, COMBAT, LOW_HEALTH

            hint_resp = await self.client.post(
                "/api/v1/hud/hint",
                json={
                    "game_id": "gta5",
                    "hint_level": "direction",
                    "title": "摆脱通缉",
                    "body": "向西南地铁隧道入口方向驶入可快速消星。",
                    "direction_deg": -120.0,
                    "ttl_sec": 5.0,
                },
            )
            self.assertEqual(hint_resp.status, 200)

        async with self.client.ws_connect("/ws/ingest") as ingest_ws:
            sr_frame = SlimeRancher2Adapter().transform({"day": 3}).model_dump(mode="json")
            await ingest_ws.send_json(sr_frame)
            ack = await ingest_ws.receive_json()
            self.assertTrue(ack["ok"])
            self.assertEqual(ack["game_id"], "slime_rancher2")

        state_resp = await self.client.get("/api/v1/state")
        self.assertEqual(state_resp.status, 200)
        state_data = await state_resp.json()
        self.assertEqual(state_data["active_game_id"], "slime_rancher2")
        self.assertIn("gta5", state_data["games"])

        events_resp = await self.client.get("/api/v1/events?game_id=gta5&limit=10")
        self.assertEqual(events_resp.status, 200)
        events_data = await events_resp.json()
        event_types = [e["type"] for e in events_data["events"]]
        self.assertIn("LOW_HEALTH", event_types)
        self.assertIn("COMBAT_ENTERED", event_types)

        health_resp = await self.client.get("/health")
        self.assertEqual(health_resp.status, 200)
        health_data = await health_resp.json()
        self.assertIn("gta5", health_data["connected_games"])
        self.assertIn("slime_rancher2", health_data["connected_games"])


class TestAutoPollAdapters(unittest.IsolatedAsyncioTestCase):
    def test_discover_poll_adapters_finds_re4_file_bridge(self) -> None:
        discovered = discover_poll_adapters()
        self.assertIn("re4_remake", discovered)
        adapter, interval = discovered["re4_remake"]
        self.assertIsInstance(adapter, Re4RemakeAdapter)
        self.assertAlmostEqual(interval, 0.25)

    def test_re4_poll_raw_enforces_freshness_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "telemetry_state.json"
            payload = {"timestamp": "2026-12-26T15:00:00Z", "stage_id": 40200, "health": 1000, "max_health": 1000}
            src.write_text(json.dumps(payload), encoding="utf-8")
            old = time.time() - 30.0
            os.utime(src, (old, old))

            adapter = Re4RemakeAdapter(source_path=src, stale_after_sec=5.0)
            self.assertIsNone(adapter.poll_raw())

            now = time.time()
            os.utime(src, (now, now))
            first = adapter.poll_raw()
            self.assertIsNotNone(first)
            self.assertEqual(first["stage_id"], 40200)
            self.assertIsNone(adapter.poll_raw())

            updated = {**payload, "timestamp": "2026-12-26T15:00:02Z", "health": 900}
            src.write_text(json.dumps(updated), encoding="utf-8")
            os.utime(src, (now + 1.0, now + 1.0))
            second = adapter.poll_raw()
            self.assertIsNotNone(second)
            self.assertEqual(second["health"], 900)

    async def test_poll_ownership_health(self):
        from core.http_client import client_session
        for external, expected in [((), True), (("re4_remake",), False)]:
            app = create_app(enable_poll_adapters=True, external_poll_games=external)
            async with TestServer(app) as server, client_session() as session:
                async with session.get(server.make_url("/health")) as resp:
                    health = await resp.json()
                    self.assertEqual("re4_remake" in health["poll_games"], expected)
                    self.assertEqual(health["external_poll_games"], list(external))

    async def test_server_auto_polls_re4_file_bridge_on_startup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            src = Path(tmpdir) / "telemetry_state.json"
            src.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-12-26T15:00:00Z",
                        "stage_id": 40200,
                        "stage_name": "st40_200",
                        "position": {"x": 1.0, "y": 2.0, "z": 3.0},
                        "health": 1200,
                        "max_health": 1200,
                        "health_ratio": 1.0,
                    }
                ),
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"RE4_TELEMETRY_SOURCE": str(src)}):
                app = create_app(enable_poll_adapters=True)
                async with TestServer(app) as server:
                    from aiohttp import ClientSession

                    async with ClientSession() as session:
                        deadline = time.monotonic() + 3.0
                        state_data = {}
                        while time.monotonic() < deadline:
                            async with session.get(server.make_url("/api/v1/state")) as resp:
                                state_data = await resp.json()
                            if state_data.get("active_game_id") == "re4_remake":
                                break
                            await asyncio.sleep(0.05)
                        self.assertEqual(state_data.get("active_game_id"), "re4_remake")
                        self.assertEqual(
                            state_data["active_state"]["region"]["zone_id"],
                            "40200",
                        )


if __name__ == "__main__":
    unittest.main()
