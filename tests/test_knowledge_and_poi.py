from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core.guide_agent import LlmGuideAgent
from core.interfaces import DEFAULT_GUIDE_QUESTION, DEFAULT_PROGRESSIVE_QUESTION
from core.knowledge import FileKnowledgeEngine, infer_queried_item_kinds
from core.models import TelemetryFrame
from core.poi_matcher import (
    PoiEntry,
    bearing_to_direction_label,
    build_supply_navigation,
    match_pois,
    vertical_delta_to_label,
    zones_match,
)
from core.server import create_app
from games.re4_remake.adapter import Re4RemakeAdapter, _classify_re4_item_kind
from games.re4_remake.tools.record_poi import record_poi, save_snapshot
from tests.http_case import HttpTestCase


def _village_square_raw() -> dict:
    return {
        "timestamp": "2026-11-27T15:00:04Z",
        "stage_id": "40200",
        "stage_name": "st40_200",
        "position": {"x": -29.293, "y": 0.028, "z": 7.186},
        "heading_yaw_deg": 123.57,
        "camera": {
            "position": {"x": -30.411, "y": 1.775, "z": 8.357},
            "yaw_deg": -56.15,
            "pitch_deg": -8.85,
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
                "position": {"x": -11.51, "y": -0.04, "z": 1.62},
                "distance": 18.63,
                "health": 540,
                "max_health": 540,
                "is_dead": False,
                "is_alert": False,
            }
        ],
        "world_items": {
            "stage_uncollected_count": 2,
            "nearby_items": [
                {
                    "item_id": 119286400,
                    "name": "银质代币",
                    "count": 1,
                    "stage_id": 40200,
                    "position": {"x": -15.382, "y": 5.01, "z": -2.071},
                    "distance": 17.44,
                },
                {
                    "item_id": 274995456,
                    "name": "W-870",
                    "count": 1,
                    "stage_id": 40210,
                    "position": {"x": 3.458, "y": 4.784, "z": -21.439},
                    "distance": 43.76,
                },
                {
                    "item_id": 120816000,
                    "name": "跨区干扰物品",
                    "count": 1,
                    "stage_id": 60102,
                    "position": {"x": -29.0, "y": 0.0, "z": 7.0},
                    "distance": 0.35,
                },
            ],
        },
    }


class TestPoiMatcherAndKnowledge(unittest.TestCase):
    def test_repeated_live_drops_have_independent_anchors(self):
        from core.guide_agent import _collect_spatial_anchors
        from core.poi_matcher import resolve_anchor_state
        raw = _village_square_raw()
        raw["world_items"]["nearby_items"] = [
            {"item_id": 114400000, "name": "绿色草药", "stage_id": 40200, "distance": x,
             "position": {"x": x, "y": 0, "z": 1}} for x in (12, 4, 8)
        ]
        frame = Re4RemakeAdapter().transform(raw)
        ctx = FileKnowledgeEngine().build_context(frame, query="哪里有药品")
        drops = [p for p in ctx["query_matched_pois"] if p["name"] == "绿色草药"]
        self.assertEqual([p["distance_m"] for p in drops], [4, 8, 12])
        anchors = _collect_spatial_anchors(ctx, frame, progression_kinds={"healing"})
        self.assertEqual(len({d["poi_id"] for d in drops}), 3)
        for drop in drops:
            anchor = anchors[drop["poi_id"]]
            self.assertEqual(anchor.entity_id, 114400000)
            self.assertEqual(anchor.position.x, drop["position"]["x"])
        frame.entities.nearby_interactables[0].status = "collected"
        states = [resolve_anchor_state(anchors[d["poi_id"]], frame)["status"] for d in drops]
        self.assertEqual([s == "collected" for s in states], [False, False, True])

    def test_pause_menu_empty_inventory_does_not_prove_completion(self):
        from core.poi_matcher import completed_item_ids
        raw = _village_square_raw()
        raw.update(game_state={"pause_menu_lock": True}, inventory=[], weapons=[],
                   equipped_weapons=[{"ammo_id": 112800000}], health_ratio=0.9)
        raw["world_items"]["nearby_items"] = raw["world_items"]["nearby_items"][:1]
        frame = Re4RemakeAdapter().transform(raw)
        pack = FileKnowledgeEngine().load_pack(frame.game_id)
        self.assertTrue(frame.extensions["inventory_unavailable"])
        self.assertEqual(frame.extensions["urgent_supply_item_ids"], [])
        self.assertEqual(frame.extensions["low_supply_kinds"], [])
        self.assertNotIn("274995456", completed_item_ids(frame, pack.pickups, pack.config.zone_group_divisor))

    def test_completed_pickup_filters_all_tiers_without_mutating_pack(self):
        raw = _village_square_raw()
        raw["objective"]["purpose_id"] = 1105
        engine = FileKnowledgeEngine()
        adapter = Re4RemakeAdapter()
        gun = {"item_id": 274995456, "name": "W-870"}
        owned = adapter.transform(dict(raw, inventory=[gun], weapons=[gun], equipped_weapons=[gun]))
        self.assertEqual(owned.extensions["owned_item_ids"], ["274995456"])
        self.assertEqual(owned.extensions["owned_item_names"], ["W-870"])
        self.assertEqual(owned.extensions["weapons"], [gun])
        missing = adapter.transform(raw)
        missing.entities.nearby_interactables = missing.entities.nearby_interactables[:1]
        for frame in (owned, missing, adapter.transform(raw).model_copy(update={"extensions": {
                "collected_item_ids": ["274995456"]}}), adapter.transform(raw).model_copy(update={
                    "extensions": {"owned_item_names": ["w-870"]}})):
            for level in ("direction", "approach", "walkthrough"):
                ctx = engine.build_context(frame, hint_level=level)
                self.assertEqual(ctx["active_story_node"]["node_id"], "re4_ch1_1105_village_cleanup")
                self.assertNotEqual(ctx["suggested_target_poi_id"], "poi_ch1_w870_house")
                self.assertNotIn("poi_ch1_w870_house", str(ctx["poi_match"]))
                self.assertNotIn("w870_shotgun_village", str(ctx["matched_cards"]))
                tier = LlmGuideAgent.local_tier(frame.game_id, level, ctx)
                self.assertNotIn("W-870", tier.model_dump_json())
                self.assertIn("井", tier.hud_hint.body)
        # An empty or unrelated area report cannot establish completion.
        for stage in (None, 49900):
            frame = adapter.transform(raw)
            frame.entities.nearby_interactables = frame.entities.nearby_interactables[:1] if stage else []
            if stage:
                frame.entities.nearby_interactables[0].stage_id = stage
            self.assertIn("W-870", engine.build_context(frame)["active_story_node"]["hints"]["direction"])
        self.assertIn("W-870", engine.build_context(adapter.transform(raw))["active_story_node"]["hints"]["direction"])

    def setUp(self) -> None:
        self.engine = FileKnowledgeEngine()
        self.frame: TelemetryFrame = Re4RemakeAdapter().transform(_village_square_raw())

    def test_generic_objective_prompt_does_not_select_unrelated_quest(self) -> None:
        frame = Re4RemakeAdapter().transform({
            "campaign": {"chapter_number": 6}, "stage_id": "47410",
            "objective": {"purpose_id": 2304, "purpose_text": "逃离屠宰场"},
            "quest_progress": {"orders": [{"quest_id": 10002, "phase_name": "InProgress"}]},
        })
        for query in ("", "当前目标是什么？", DEFAULT_GUIDE_QUESTION, DEFAULT_PROGRESSIVE_QUESTION):
            ctx = self.engine.build_context(frame, query=query)
            self.assertEqual(ctx["suggested_hud_hint"]["title"], "屠宰场脱出")
        specific = self.engine.build_context(frame, query="渔场蝰蛇补刷点")
        self.assertEqual(specific["suggested_hud_hint"]["title"], "渔场蝰蛇补刷点")

    def test_direction_labels_and_camera_normalization(self) -> None:
        self.assertEqual(bearing_to_direction_label(0.0), "正前方")
        self.assertEqual(bearing_to_direction_label(35.2), "右前方")
        self.assertEqual(bearing_to_direction_label(-90.0), "左侧")
        self.assertEqual(bearing_to_direction_label(135.0), "右后方")
        self.assertEqual(bearing_to_direction_label(-140.0), "左后方")
        self.assertEqual(bearing_to_direction_label(175.0), "正后方")
        for deg in (-179, -135, -90, -45, 0, 45, 90, 135, 179):
            self.assertNotIn("°", bearing_to_direction_label(float(deg)))

        from core.models import CoordSystem, Vec3

        y_up = CoordSystem(up_axis="y", handedness="right", unit="meter", yaw_zero="north_+z")
        self.assertEqual(vertical_delta_to_label(Vec3(x=0, y=1.0, z=0), Vec3(x=0, y=4.0, z=0), y_up), "上方")
        self.assertEqual(vertical_delta_to_label(Vec3(x=0, y=4.0, z=0), Vec3(x=0, y=1.0, z=0), y_up), "下方")
        self.assertIsNone(vertical_delta_to_label(Vec3(x=0, y=1.0, z=0), Vec3(x=0, y=1.5, z=0), y_up))

        # Raw camera yaw -56.15 (-Z forward) -> +123.85 world yaw (+Z forward)
        self.assertAlmostEqual(self.frame.pose.camera.yaw_deg, 123.85, places=2)

    def test_zone_group_filtering_blocks_cross_region_items(self) -> None:
        self.assertTrue(zones_match("40200", 40210, 100))
        self.assertFalse(zones_match("40200", 60102, 100))

        pois = [
            PoiEntry(
                poi_id="p1",
                name="同区目标",
                zone_id=40210,
                chapter=1,
                position={"x": -15.382, "y": 5.01, "z": -2.071},
            ),
            PoiEntry(
                poi_id="p2",
                name="孤岛干扰点",
                zone_id=60102,
                chapter=1,
                position={"x": -29.0, "y": 0.0, "z": 7.0},
            ),
        ]
        res = match_pois(self.frame, pois, zone_group_divisor=100)
        self.assertEqual([p.poi_id for p in res.nearby_pois], ["p1"])
        self.assertEqual(res.nearby_pois[0].direction_label, "正前方")
        # Live cross-region item 60102 must also be filtered out
        live_names = [p.name for p in res.nearby_live_interactables]
        self.assertIn("银质代币", live_names)
        self.assertNotIn("跨区干扰物品", live_names)

    def test_anti_spoiler_gate_and_progressive_hints(self) -> None:
        # Querying Chapter 2 content while in Chapter 1 MUST NOT return Chapter 2 cards
        ctx_dir = self.engine.build_context(self.frame, query="废弃工厂", hint_level="direction")
        card_ids = [c["card_id"] for c in ctx_dir["matched_cards"]]
        self.assertNotIn("re4_remake_ch2_factory_stealth_knife", card_ids)

        # Progressive levels: direction must not expose walkthrough
        node_hints = ctx_dir["active_story_node"]["hints"]
        self.assertIn("direction", node_hints)
        self.assertNotIn("approach", node_hints)
        self.assertNotIn("walkthrough", node_hints)
        self.assertIsNone(ctx_dir["active_story_node"]["source_ref"])

        ctx_walk = self.engine.build_context(self.frame, query="霰弹枪在哪", hint_level="walkthrough")
        self.assertEqual(ctx_walk["matched_cards"][0]["card_id"], "re4_remake_ch1_w870_shotgun_village")
        self.assertIn("walkthrough", ctx_walk["matched_cards"][0]["hints"])
        self.assertIsNotNone(ctx_walk["matched_cards"][0]["source_ref"])
        self.assertEqual(ctx_walk["suggested_hud_hint"]["title"], "W-870霰弹枪")
        self.assertIsNotNone(ctx_walk["suggested_hud_hint"]["direction_deg"])

    def test_necklace_query_and_recorder_tool(self) -> None:
        ctx = self.engine.build_context(self.frame, query="项链怎么拿", hint_level="approach")
        self.assertEqual(ctx["matched_cards"][0]["card_id"], "re4_remake_ch1_village_east_necklace")
        self.assertIn("approach", ctx["matched_cards"][0]["hints"])
        self.assertNotIn("walkthrough", ctx["matched_cards"][0]["hints"])

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            draft = tmp / "pois_draft.json"
            entry = record_poi(
                frame=self.frame.model_dump(mode="json"),
                name="测试打点",
                category="puzzle",
                radius=5.0,
                output_path=draft,
            )
            self.assertEqual(entry.zone_id, 40200)
            saved = json.loads(draft.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 1)
            snap = save_snapshot(self.frame.model_dump(mode="json"), "ch1_test", tmp)
            self.assertTrue(snap.is_file())

    def test_melee_knife_and_launcher_supply_priority_order(self) -> None:
        self.assertEqual(_classify_re4_item_kind(276438656), "melee_weapon")  # 菜刀
        self.assertEqual(_classify_re4_item_kind(276440256), "melee_weapon")  # 靴刀
        self.assertEqual(_classify_re4_item_kind(276435456), "melee_weapon")  # 格斗匕首
        self.assertEqual(_classify_re4_item_kind(276437056), "melee_weapon")  # 战斗匕首
        self.assertEqual(_classify_re4_item_kind(276275456), "weapon")        # 火箭发射器

        raw = _village_square_raw()
        raw["world_items"] = {
            "nearby_items": [
                {
                    "item_id": 112800000,
                    "name": "手枪弹药",
                    "stage_id": 40200,
                    "distance": 1.0,
                    "position": {"x": -29.0, "y": 0.0, "z": 8.0},
                },
                {
                    "item_id": 120830400,
                    "name": "红宝石",
                    "stage_id": 40200,
                    "distance": 2.0,
                    "position": {"x": -28.0, "y": 0.0, "z": 8.0},
                },
                {
                    "item_id": 276438656,
                    "name": "菜刀",
                    "stage_id": 40200,
                    "distance": 9.0,
                    "position": {"x": -22.0, "y": 0.0, "z": 12.0},
                },
                {
                    "item_id": 274995456,
                    "name": "W-870",
                    "stage_id": 40200,
                    "distance": 14.0,
                    "position": {"x": -18.0, "y": 0.0, "z": 16.0},
                },
            ],
        }
        frame = Re4RemakeAdapter().transform(raw)
        cfg = self.engine.load_pack("re4_remake").config
        nav = build_supply_navigation(
            frame,
            supply_kinds=cfg.supply_kinds,
            kind_labels=cfg.collectible_kind_labels,
            zone_names=cfg.zone_names,
            zone_group_divisor=cfg.zone_group_divisor,
            valuable_kinds=cfg.valuable_kinds,
            priority_kinds=cfg.priority_supply_kinds,
        )
        ordered_names = [it.name for it in nav.items]
        self.assertEqual(ordered_names[:3], ["W-870", "菜刀", "红宝石"])
        self.assertEqual(nav.items[1].kind, "melee_weapon")
        self.assertEqual(nav.items[1].kind_label, "近战")

    def test_infer_queried_item_kinds_and_healing_live_priority(self) -> None:
        cfg = self.engine.load_pack("re4_remake").config
        self.assertEqual(infer_queried_item_kinds("哪里有药品", cfg), {"healing"})
        self.assertEqual(infer_queried_item_kinds("附近哪里有药", cfg), {"healing"})
        self.assertEqual(infer_queried_item_kinds("快没血了怎么回血", cfg), {"healing"})
        self.assertEqual(infer_queried_item_kinds("哪里有弹药", cfg), {"ammo"})
        self.assertEqual(infer_queried_item_kinds("哪里有火药", cfg), {"resource"})
        self.assertEqual(infer_queried_item_kinds("接下来怎么走？", cfg), set())
        self.assertEqual(infer_queried_item_kinds(DEFAULT_GUIDE_QUESTION, cfg), set())

        # Even with 14 closer non-healing drops, asking "哪里有药品" must keep healing items ahead of limit=12
        raw = _village_square_raw()
        filler_ammo = [
            {
                "item_id": 112800000 + i,
                "name": f"手枪弹药{i}",
                "count": 5,
                "stage_id": 40200,
                "distance": 2.0 + i * 0.5,
                "position": {"x": -28.0 + i * 0.2, "y": 0.0, "z": 8.0},
            }
            for i in range(14)
        ]
        raw["world_items"] = {
            "stage_uncollected_count": 16,
            "nearby_items": [
                *filler_ammo,
                {
                    "item_id": 114401600,
                    "name": "红色草药",
                    "count": 1,
                    "stage_id": 40200,
                    "distance": 16.5,
                    "position": {"x": -20.0, "y": 1.0, "z": 16.0},
                },
                {
                    "item_id": 114416000,
                    "name": "急救喷雾",
                    "count": 1,
                    "stage_id": 40210,
                    "distance": 19.9,
                    "position": {"x": 5.5, "y": 0.6, "z": -20.7},
                },
            ],
        }
        frame = Re4RemakeAdapter().transform(raw)
        ctx = self.engine.build_context(frame, query="哪里有药品", hint_level="approach")
        self.assertEqual(ctx["queried_item_kinds"], ["healing"])
        matched_names = [p["name"] for p in ctx["query_matched_pois"]]
        self.assertIn("红色草药", matched_names)
        self.assertIn("急救喷雾", matched_names)
        spray = next(p for p in ctx["query_matched_pois"] if p["name"] == "急救喷雾")
        self.assertIn("位于村庄双层屋", spray.get("summary") or "")

        ctx_generic = self.engine.build_context(frame, query="接下来怎么走？", hint_level="approach")
        self.assertEqual(ctx_generic["queried_item_kinds"], [])
        self.assertEqual(ctx_generic["query_matched_pois"], [])


class TestKnowledgeServerEndpoints(HttpTestCase):
    async def get_application(self):
        return create_app()

    async def test_context_and_guide_query_http_ws(self) -> None:
        frame_dict = Re4RemakeAdapter().transform(_village_square_raw()).model_dump(mode="json")
        post_resp = await self.client.post("/api/v1/telemetry", json=frame_dict)
        self.assertEqual(post_resp.status, 200)

        ctx_resp = await self.client.get("/api/v1/context/re4_remake?hint_level=direction")
        self.assertEqual(ctx_resp.status, 200)
        ctx_body = await ctx_resp.json()
        self.assertEqual(ctx_body["zone_display_name"], "村庄广场")
        self.assertEqual(ctx_body["active_story_node"]["node_id"], "re4_remake_ch1_1103_village_square")

        async with self.client.ws_connect("/ws/stream") as ws:
            initial = await ws.receive_json()
            self.assertEqual(initial["type"], "telemetry")

            query_resp = await self.client.post(
                "/api/v1/guide/query",
                json={
                    "game_id": "re4_remake",
                    "query": "霰弹枪在哪",
                    "hint_level": "approach",
                    "push_to_hud": True,
                },
            )
            self.assertEqual(query_resp.status, 200)
            query_body = await query_resp.json()
            self.assertEqual(query_body["matched_cards"][0]["card_id"], "re4_remake_ch1_w870_shotgun_village")

            ws_msg = await ws.receive_json()
            self.assertEqual(ws_msg["type"], "hud_hint")
            self.assertEqual(ws_msg["payload"]["hint_level"], "approach")


if __name__ == "__main__":
    unittest.main()
