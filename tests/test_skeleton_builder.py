from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from core.knowledge import FileKnowledgeEngine, StoryNode
from core.models import Vec3
from core.skeleton import (
    SkeletonInput,
    SkeletonObjective,
    SkeletonPoi,
    SkeletonZone,
    apply_safe_skeleton_to_pack,
    build_knowledge_skeleton,
    write_skeleton_outputs,
)
from games.re4_remake.tools.import_skeleton import (
    DEFAULT_CATALOG_PATH,
    DEFAULT_WARP_PATH,
    build_re4_skeleton_input,
    parse_re4_warp_csv,
)


class TestSkeletonBuilder(unittest.TestCase):
    def test_parse_re4_warp_csv_dirty_lines_and_unsafe_tag(self) -> None:
        sample = "\n".join(
            [
                "40501,-256.873,4.977,27.562,chap 1",
                "46110,403.528,-7.501,-135.741 lav objectiv 2 farthest ",
                "51503,-8.986,26.868,-47.192 after bindery enigme",
                "69100,-217.682,54.945,-204.928, last boss arena ( don't use)",
                "40200,-12.773,-0.058,4.024",
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            warp_file = Path(td) / "warp.csv"
            warp_file.write_text(sample, encoding="utf-8")
            rows = parse_re4_warp_csv(warp_file)

        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["chapter"], 1)
        self.assertEqual(rows[1]["stage_id"], "46110")
        self.assertAlmostEqual(rows[1]["z"], -135.741)
        self.assertEqual(rows[1]["clean_label"], "lav objectiv 2 farthest")
        self.assertEqual(rows[1]["chapter"], 4)

        self.assertEqual(rows[2]["stage_id"], "51503")
        self.assertAlmostEqual(rows[2]["z"], -47.192)
        self.assertEqual(rows[2]["clean_label"], "after bindery enigme")
        self.assertEqual(rows[2]["chapter"], 8)

        self.assertTrue(rows[3]["unsafe_warp"])
        self.assertEqual(rows[3]["clean_label"], "last boss arena")
        self.assertEqual(rows[3]["chapter"], 16)

    def test_build_skeleton_preserves_manual_pack_and_apply_safe_only_touches_config_and_pois(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        src_re4 = repo_root / "games" / "re4_remake"
        with tempfile.TemporaryDirectory() as td:
            tmp_games = Path(td) / "games"
            tmp_re4 = tmp_games / "re4_remake"
            shutil.copytree(src_re4, tmp_re4)
            kdir = tmp_re4 / "knowledge"
            # Strip Chapter 8 from the temp copy so 3201 acts as an unmapped skeleton objective
            filtered_stories = [
                n
                for n in json.loads((kdir / "story_graph.json").read_text(encoding="utf-8"))
                if n.get("chapter") != 8
            ]
            (kdir / "story_graph.json").write_text(
                json.dumps(filtered_stories, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            story_before = (kdir / "story_graph.json").read_text(encoding="utf-8")
            cards_before = (kdir / "cards.json").read_text(encoding="utf-8")
            enemies_before = (kdir / "enemies.json").read_text(encoding="utf-8")

            engine = FileKnowledgeEngine(games_dir=tmp_games)
            existing_pack = engine.load_pack("re4_remake")
            existing_zone_count = len(existing_pack.config.zone_names)
            existing_poi_count = len(existing_pack.pois)
            first_poi = existing_pack.pois[0]

            skel_input = SkeletonInput(
                game_id="re4_remake",
                zone_group_divisor=100,
                objectives=[
                    # Already covered in pack (Ch1 1104) -> must NOT duplicate
                    SkeletonObjective(
                        objective_id=1104,
                        chapter=1,
                        title="抵御围攻",
                        preferred_zone_ids=["40200"],
                    ),
                    # Unmapped chapter 8 objective -> must produce valid StoryNode skeleton
                    SkeletonObjective(
                        objective_id=3201,
                        chapter=8,
                        title="寻找阿什莉",
                        preferred_zone_ids=["99901"],
                    ),
                ],
                zones=[
                    # Already exists -> must preserve existing display_name
                    SkeletonZone(zone_id="40200", display_name="不应覆盖的名字", chapter=1),
                    # Revisited existing zone in Chapter 8 -> must appear under Chapter 8 in catalog_index
                    SkeletonZone(zone_id="40200", display_name="不应覆盖的名字", chapter=8),
                    # New -> must be added
                    SkeletonZone(zone_id="99901", display_name="测试新区域", chapter=8),
                ],
                pois=[
                    # Within 6m of existing first_poi in same zone -> must be deduped away
                    SkeletonPoi(
                        poi_id="dup_near_first",
                        name="重复点位",
                        category="landmark",
                        chapter=first_poi.chapter,
                        zone_id=first_poi.zone_id,
                        position=Vec3(
                            x=first_poi.position.x + 1.0,
                            y=first_poi.position.y,
                            z=first_poi.position.z,
                        ),
                    ),
                    # Far new POI -> must be added
                    SkeletonPoi(
                        poi_id="new_test_zone_poi",
                        name="测试新区域入口",
                        category="landmark",
                        chapter=8,
                        zone_id="99901",
                        position=Vec3(x=999.0, y=10.0, z=999.0),
                    ),
                ],
            )
            result = build_knowledge_skeleton(skel_input, existing_pack=existing_pack, dedup_radius_m=6.0)

            self.assertEqual(result["merged_zone_names"]["40200"], existing_pack.config.zone_names["40200"])
            self.assertEqual(result["new_zone_names"], {"99901": "测试新区域"})
            self.assertEqual([p["poi_id"] for p in result["new_pois"]], ["new_test_zone_poi"])
            self.assertEqual(len(result["story_nodes_skeleton"]), 1)
            sk_node = StoryNode.model_validate(result["story_nodes_skeleton"][0])
            self.assertEqual(sk_node.chapter, 8)
            self.assertEqual(sk_node.objective_ids, [3201])
            self.assertIn("new_test_zone_poi", sk_node.recommended_poi_ids)

            out_dir = Path(td) / "out"
            written = write_skeleton_outputs(result, out_dir)
            for p in written.values():
                self.assertTrue(p.exists())

            applied = apply_safe_skeleton_to_pack(result, kdir)
            self.assertEqual(applied, {"added_zone_names": 1, "added_pois": 1})

            reloaded = FileKnowledgeEngine(games_dir=tmp_games).load_pack("re4_remake")
            self.assertEqual(len(reloaded.config.zone_names), existing_zone_count + 1)
            self.assertEqual(len(reloaded.pois), existing_poi_count + 1)
            ch8_zones = {z["zone_id"] for z in result["catalog_index"]["chapters"]["8"]["zones"]}
            self.assertIn("40200", ch8_zones)
            self.assertIn("99901", ch8_zones)
            self.assertEqual((kdir / "story_graph.json").read_text(encoding="utf-8"), story_before)
            self.assertEqual((kdir / "cards.json").read_text(encoding="utf-8"), cards_before)
            self.assertEqual((kdir / "enemies.json").read_text(encoding="utf-8"), enemies_before)

    def test_real_re4_catalog_and_warp_build_all_16_chapters(self) -> None:
        if not DEFAULT_CATALOG_PATH.exists() or not DEFAULT_WARP_PATH.exists():
            self.skipTest("RE4 catalog/warp local files not present")
        engine = FileKnowledgeEngine()
        pack = engine.load_pack("re4_remake")
        skel_input = build_re4_skeleton_input(DEFAULT_CATALOG_PATH, DEFAULT_WARP_PATH)
        result = build_knowledge_skeleton(skel_input, existing_pack=pack)

        s = result["summary"]
        self.assertEqual(s["chapters_covered"], 16)
        self.assertEqual(s["catalog_objectives_total"], 60)
        self.assertGreaterEqual(s["existing_story_nodes"], 60)
        self.assertEqual(s["skeleton_nodes_new"], 0)
        self.assertGreaterEqual(s["merged_zone_names"], 130)
        self.assertGreaterEqual(s["merged_pois"], 170)
        for node_raw in result["story_nodes_skeleton"]:
            StoryNode.model_validate(node_raw)
        idx = result["catalog_index"]
        self.assertEqual(sorted(int(k) for k in idx["chapters"].keys()), list(range(1, 17)))
        self.assertGreater(len(idx["items"]), 200)
        self.assertGreater(len(idx["enemies"]), 50)
        self.assertGreater(len(idx["quests"]), 50)


if __name__ == "__main__":
    unittest.main()
