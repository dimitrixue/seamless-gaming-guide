from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from core.advisory import build_local_advisory
from core.guide_agent import LlmGuideAgent
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.models import validate_telemetry_dict
from core.poi_matcher import build_collectible_navigation, resolve_anchor_state
from core.server import create_app
from games.slime_rancher2.adapter import SlimeRancher2Adapter
from games.slime_rancher2.bridge import read_snapshot, record_observations, stream
from games.slime_rancher2.tools.export_knowledge import export
from games.slime_rancher2.survey import live_position

ROOT = Path(__file__).resolve().parents[1]
GAME = ROOT / "games" / "slime_rancher2"


def raw_frame():
    raw = json.loads((GAME / "sample_pod_snapshot.json").read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc).isoformat()
    raw.update(capturedAtUtc=now, modVersion="0.5.0")
    raw["treasurePods"]["capturedAtUtc"] = now
    raw["treasurePods"]["items"][0]["opened"] = False
    return raw


class TestUnifiedSR2(unittest.IsolatedAsyncioTestCase):
    def test_contract_region_entities_and_no_cross_region_leak(self):
        raw = raw_frame()
        frame = SlimeRancher2Adapter().transform(raw)
        validate_telemetry_dict(frame.model_dump())
        self.assertEqual(frame.region.zone_id, "conservatory")
        self.assertEqual(frame.region.chapter, 1)
        self.assertTrue(frame.capabilities.region)
        self.assertTrue(frame.capabilities.entities)
        self.assertEqual(len(frame.entities.nearby_interactables), 2)
        self.assertNotIn("treasure_pods", frame.extensions)
        self.assertNotIn(raw["saveId"], json.dumps(frame.model_dump()))
        raw["scene"]["name"] = "environmentGorge"
        self.assertEqual(SlimeRancher2Adapter().transform(raw).entities.nearby_interactables, [])
        raw["treasurePods"]["capturedAtUtc"] = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
        frame = SlimeRancher2Adapter().transform(raw)
        self.assertFalse(frame.capabilities.entities)
        self.assertIsNone(frame.entities)
        raw["scene"]["name"] = "unknown-scene"
        frame = SlimeRancher2Adapter().transform(raw)
        self.assertFalse(frame.capabilities.region)
        self.assertIsNone(frame.region)

    async def test_standard_gateway_local_bundle_and_opened_filter(self):
        with TemporaryDirectory() as folder:
            app = create_app(discovery_dir=Path(folder) / "discovery")
            raw = raw_frame()
            adapter = SlimeRancher2Adapter()
            frame = adapter.transform(raw)
            async with TestClient(TestServer(app)) as client:
                async with client.post("/api/v1/telemetry", json=frame.model_dump(mode="json")) as response:
                    self.assertEqual(response.status, 200)
                async with client.get("/api/v1/state/slime_rancher2") as response:
                    self.assertEqual((await response.json())["region"]["zone_id"], "conservatory")
                port = client.make_url("/").port
                self.assertEqual(await asyncio.to_thread(live_position, port, "conservatory"),
                                 frame.pose.position.model_dump())
                async with client.post("/api/v1/guide/progressive", json={"game_id": "slime_rancher2", "question": "附近藏宝球", "screen_mode": "never"}) as response:
                    self.assertEqual(response.status, 200)
                    result = await response.json()
                    bundle = result
                    self.assertEqual(bundle["llm_metrics"]["source"], "local_advisory")
                    self.assertNotIn("奖励", bundle["tiers"]["direction"]["hud_hint"]["body"])
                    self.assertIn("{{loc:", bundle["tiers"]["approach"]["body_template"])
                async with client.get("/sr2/pods") as response:
                    self.assertEqual(response.status, 404)
                async with client.get("/health") as response:
                    self.assertTrue((await response.json())["connected_games"]["slime_rancher2"]["connected"])

            local = build_local_advisory(frame)
            self.assertIsNotNone(local)
            anchor = next(iter(local.spatial_anchors.values()))
            state = resolve_anchor_state(anchor, frame)
            self.assertEqual(state["bearing_deg"] % 45, 0)
            self.assertIsNone(build_local_advisory(frame, "天气怎么变化"))
            raw["treasurePods"]["items"][0]["opened"] = True
            raw["treasurePods"]["items"][1]["opened"] = True
            opened = adapter.transform(raw)
            self.assertIsNone(build_local_advisory(opened))
            self.assertEqual(resolve_anchor_state(anchor, opened)["status"], "collected")
            missing = frame.model_copy(deep=True)
            missing.entities.nearby_interactables = []
            self.assertEqual(resolve_anchor_state(anchor, missing)["status"], "unknown")
            nav = build_collectible_navigation(opened, collectible_kinds=["treasure_pod"])
            self.assertEqual(nav.total_remaining, 0)
            ctx = FileKnowledgeEngine().build_context(opened)
            self.assertFalse(any(p["category"] == "treasure_pod" for p in ctx["poi_match"]["nearby_pois"]))

    async def test_file_ipc_push_and_discovery_save_isolation(self):
        raw = raw_frame()
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            path = folder / "snapshot.json"
            path.write_text(json.dumps(raw), encoding="utf-8")
            app = create_app(discovery_dir=folder / "discovery")
            stop = asyncio.Event()
            async with TestClient(TestServer(app)) as client:
                with patch("games.slime_rancher2.bridge.RUNTIME", folder):
                    task = asyncio.create_task(stream(path, str(client.make_url("")), stop=stop))
                    try:
                        for _ in range(30):
                            async with client.get("/api/v1/state/slime_rancher2") as response:
                                if response.status == 200:
                                    break
                            await asyncio.sleep(0.05)
                        else:
                            self.fail("File IPC did not reach shared telemetry gateway")
                    finally:
                        stop.set()
                        await task
            observations = folder / "sr2-pod-observations.sqlite3"
            record_observations(raw, observations)
            raw["saveId"] = "other-save"
            raw["treasurePods"]["saveId"] = "other-save"
            record_observations(raw, observations)
            connection = sqlite3.connect(observations)
            try:
                self.assertEqual(connection.execute("SELECT COUNT(DISTINCT save_key) FROM observations").fetchone()[0], 2)
            finally:
                connection.close()

    def test_standard_knowledge_export_and_anti_spoiler_gate(self):
        engine = FileKnowledgeEngine()
        pack = engine.load_pack("slime_rancher2")
        self.assertEqual(len(pack.pois), 46)
        self.assertEqual(len(pack.cards), 12)
        self.assertEqual({n.preferred_zone_ids[0] for n in pack.story_nodes},
                         {"rainbow-fields", "ember-valley", "starlight-strand", "powderfall-bluffs", "grey-labyrinth"})
        self.assertEqual({enemy.enemy_id for enemy in pack.enemies}, {"tarr", "feral"})
        frame = SlimeRancher2Adapter().transform(raw_frame())
        result = engine.build_context(frame, query="太阳树液", hint_level="walkthrough")
        self.assertFalse(any(card["card_id"] == "sun-sap" for card in result["matched_cards"]))
        frame.region = None
        self.assertEqual(engine.build_context(frame, query="太阳树液")["matched_cards"], [])
        for card in pack.cards:
            for text in card.hints.model_dump().values():
                self.assertFalse(any(word in text for word in ("左转", "右转", "左手边", "右手边", "正前方", "身后")))
        with TemporaryDirectory() as folder:
            destination = Path(folder)
            export(destination)
            for name in ("config", "cards", "pois", "enemies", "story_graph"):
                self.assertEqual(json.loads((destination / (name + ".json")).read_text(encoding="utf-8")),
                                 json.loads((GAME / "knowledge" / (name + ".json")).read_text(encoding="utf-8")))


    def test_camera_vitals_and_local_threats(self):
        raw = raw_frame()
        adapter = SlimeRancher2Adapter()
        legacy = adapter.transform(raw)
        self.assertFalse(legacy.capabilities.vitals or legacy.capabilities.camera)
        raw["player"].update(cameraYaw=90, yaw=0, vitals={"health": 70, "maxHealth": 100,
                                                       "energy": 30, "maxEnergy": 150})
        frame = adapter.transform(raw)
        self.assertTrue(frame.capabilities.camera and frame.capabilities.vitals)
        self.assertEqual(frame.pose.camera.yaw_deg, 90)
        self.assertEqual(frame.vitals.health_ratio, .7)
        self.assertEqual(frame.vitals.extra["energy"], 30)
        self.assertIn("清水", build_local_advisory(frame, "焦油怪怎么办").tiers["approach"].body)
        self.assertIn("食物", build_local_advisory(frame, "狂暴史莱姆").tiers["approach"].body)
        self.assertIsNone(build_local_advisory(frame, "爆炸戈多吃什么"))
        frame.region.zone_id = "ember-valley"
        frame.region.chapter = 2
        self.assertIn("肉", build_local_advisory(frame, "爆炸戈多吃什么").tiers["approach"].body)
        self.assertIsNone(build_local_advisory(frame, "蝴蝶戈多吃什么"))
        raw["player"].update(cameraYaw=361, vitals={"health": 77, "maxHealth": 0})
        invalid = adapter.transform(raw)
        self.assertFalse(invalid.capabilities.camera or invalid.capabilities.vitals)

    def test_offline_frames_and_invalid_input(self):
        for fixture in ("conservatory", "ember-valley"):
            data = json.loads((GAME / "fixtures" / (fixture + ".v1.json")).read_text(encoding="utf-8"))
            frame = validate_telemetry_dict(data)
            self.assertEqual(frame.region.zone_id, fixture)
            self.assertTrue(frame.entities.nearby_interactables)
            self.assertTrue(frame.extensions["synthetic_fixture"])
            self.assertNotIn("save_key", frame.extensions)
            self.assertNotIn("context_epoch", frame.extensions)
            self.assertIsNone(build_local_advisory(frame))
        raw = raw_frame()
        raw["player"]["position"] = dict(x=0, y=0, z=0)
        self.assertFalse(SlimeRancher2Adapter().transform(raw).capabilities.position)
        with TemporaryDirectory() as folder:
            path = Path(folder) / "bad.json"
            for payload in (b"[]", b"{}", b" " * 262145):
                path.write_bytes(payload)
                with self.assertRaises(ValueError):
                    read_snapshot(path)

    async def test_voice_jetpack_uses_wiki_and_labels_offline_results(self):
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        request = GuideRequest("slime_rancher2", "喷气背包需要什么材料", voice=True)
        page = b"""<h3>Jetpack</h3><table class="wikitable">
            <tr><td>Phosphor Plort</td><td>7</td></tr>
            <tr><td>Radiant Ore</td><td>8</td></tr>
            <tr><td>Newbucks</td><td>500</td></tr></table>"""
        with patch.object(agent.guide_search, "wiki_page", AsyncMock(
            side_effect=[(page, False), (page, True), (None, False)]
        )) as fetch:
            async def reply():
                return [event async for event in agent.ask_voice_stream(request, None)]

            live = await reply()
            self.assertIn("7个荧光史莱姆结晶、8块辐光矿和500新币", live[0]["text_delta"])
            self.assertIn("Wiki 在线核对", live[-1]["complete"]["display_text"])
            source = live[-1]["complete"]["source_ref"]
            fetch.assert_awaited_once_with("slime_rancher2", source)
            self.assertIn("Wiki 缓存", (await reply())[-1]["complete"]["display_text"])
            offline = (await reply())[-1]["complete"]
            self.assertIn("联网未核实", offline["display_text"])
            self.assertIsNone(offline["source_ref"])

            request.question = "背包需要那些材料"
            self.assertIn("没听清装备的全名", (await reply())[0]["text_delta"])
            request.question = "喷气背包需要什么材料，只给方向"
            self.assertEqual((await reply())[-1]["complete"]["hint_level"], "direction")
            self.assertEqual(fetch.await_count, 3)

    async def test_typed_jetpack_direction_sets_both_hint_levels(self):
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        request = GuideRequest("slime_rancher2", "喷气背包需要什么材料，只给方向",
                               voice=False, hint_level="approach", screen_mode="never")
        with patch.object(agent.guide_search, "wiki_page", AsyncMock()) as fetch:
            result = await agent.ask(request, None)
        self.assertEqual(result.hint_level, "direction")
        self.assertEqual(result.hud_hint.hint_level, "direction")
        self.assertNotIn("450", result.hud_hint.body)
        fetch.assert_not_awaited()

    async def test_local_recipe_and_switching_saves(self):
        raw = raw_frame()
        raw["inventory"] = {"available": True, "slots": [
            {"index": 0, "itemId": "RadiantOre", "count": 4, "capacity": 20}]}
        raw["currencies"] = {"available": True, "newbucks": 326}
        frame = SlimeRancher2Adapter().transform(raw)
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        req = GuideRequest(frame.game_id, "喷气背包怎么做", hint_level="walkthrough", screen_mode="never")
        answer = await agent.ask(req, frame)
        self.assertIn("辐光矿 4/5", answer.hud_hint.body)
        self.assertIn("Newbucks 326/450", answer.hud_hint.body)
        self.assertIn("待当前版本核对", answer.hud_hint.body)
        self.assertNotIn("4/5", build_local_advisory(frame, req.question).tiers["direction"].body)
        self.assertIsNone(build_local_advisory(frame, "太阳树液"))
        agent._active_corrections[frame.game_id] = "旧存档纠偏"
        frame.extensions["context_epoch"] = "next"
        self.assertEqual((await agent.ask(req, frame)).llm_metrics["source"], "local_advisory")
        self.assertNotIn(frame.game_id, agent._active_corrections)

    def test_offscreen_game_hud(self):
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            from core import hud_overlay as ui
            app = ui.QApplication.instance() or ui.QApplication([])
            with (patch.object(ui.HudAppController, "_setup_tray"),
                  patch.object(ui.Win32HotkeyManager, "reload", return_value={}),
                  patch.object(ui, "_set_win32_clickthrough"),
                  patch.object(ui, "find_game_window_rect", return_value=None)):
                ctl = ui.HudAppController(app, "http://127.0.0.1:17890", "slime_rancher2")
                try:
                    raw = raw_frame()
                    adapter = SlimeRancher2Adapter()
                    ctl._on_telemetry(adapter.transform(raw).model_dump(mode="json"))
                    self.assertFalse(ctl.quick_ask._screen_chk.isChecked())
                    for _ in range(3):
                        ctl._handle_hotkey_action("toggle_collectibles")
                        self.assertTrue(ctl.collectibles_hud.isVisible())
                        self.assertEqual(ctl._compute_collectibles_snapshot().total_remaining, 2)
                        ctl._handle_hotkey_action("toggle_collectibles")
                        self.assertFalse(ctl.collectibles_hud.isVisible())
                    ctl._handle_hotkey_action("progressive_guide")
                    bundle = ctl._cached_bundle
                    self.assertFalse(ctl._request_in_flight)
                    self.assertEqual(ctl.hud._compass._bearing_deg % 45, 0)
                    ctl._handle_hotkey_action("progressive_guide")
                    self.assertNotIn("{{loc:", ctl.hud._body_label.text())
                    self.assertNotIn("奖励", ctl.hud._body_label.text())
                    ctl._handle_hotkey_action("progressive_guide")
                    precise = ctl.hud._compass._bearing_deg
                    self.assertNotEqual(precise % 45, 0)
                    raw["player"]["yaw"] = 90
                    ctl._on_telemetry(adapter.transform(raw).model_dump(mode="json"))
                    self.assertAlmostEqual(precise - ctl.hud._compass._bearing_deg, 90, places=1)
                    raw["saveId"] = raw["treasurePods"]["saveId"] = "different"
                    ctl._on_telemetry(adapter.transform(raw).model_dump(mode="json"))
                    self.assertIsNone(ctl._cached_bundle)
                    self.assertFalse(ctl.hud.isVisible())
                    ctl._handle_hotkey_action("toggle_collectibles")
                    ctl._expire_frame()
                    self.assertIsNone(ctl._compute_collectibles_snapshot())
                    self.assertEqual(ctl.collectibles_hud._count_badge.text(), "等待遥测")
                finally:
                    ctl.shutdown()
                    app.removeNativeEventFilter(ctl.hotkey_mgr)


    def test_labyrinth_and_missing_entities(self):
        raw = raw_frame()
        raw["scene"]["name"] = "coreSceneLabyrinth"
        raw["player"]["position"] = dict(x=100, y=20, z=100)
        raw["treasurePods"]["items"].extend(
            {"gameId": f"synthetic-{i}", "position": dict(x=110+i, y=20, z=100), "opened": False}
            for i in range(4)
        )
        frame = SlimeRancher2Adapter().transform(raw)
        self.assertEqual(len(frame.entities.nearby_interactables), 4)
        local = build_local_advisory(frame)
        anchor = next(iter(local.spatial_anchors.values()))
        self.assertEqual(anchor.entity_id, "synthetic-0")
        frame.entities = None
        frame.capabilities.entities = False
        self.assertEqual(resolve_anchor_state(anchor, frame)["status"], "unknown")
        self.assertIsNone(build_local_advisory(frame))

    def test_ember_valley_navigation_from_deidentified_sample(self):
        data = json.loads((GAME / "fixtures/ember-valley.v1.json").read_text(encoding="utf-8"))
        frame = validate_telemetry_dict(data)
        frame.timestamp = datetime.now(timezone.utc).isoformat()
        local = build_local_advisory(frame)
        self.assertEqual(local.tiers["direction"].title, "灰烬山谷藏宝球 24")
        self.assertIsNone(local.tiers["direction"].direction_deg)
        self.assertNotIn("{{loc:", local.tiers["walkthrough"].body)
        self.assertIn("上", local.tiers["walkthrough"].body)
        self.assertNotIn("爆炸", build_local_advisory(frame, "石像门").tiers["walkthrough"].body)
        self.assertIn("爆炸", build_local_advisory(frame, "三座石像的石像门").tiers["walkthrough"].body)
