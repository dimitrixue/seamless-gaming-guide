from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from core.guide_ingestor import (
    ChapterSourceSpec,
    FetchedDocument,
    GuideSourceEntry,
    SourceManifest,
    _clean_html_to_text,
    _join_docs_text_by_group,
    align_and_validate_chapter_draft,
    apply_ingested_drafts,
    fetch_source_document,
    ingest_chapters,
    write_ingestion_outputs,
)
from core.knowledge import FileKnowledgeEngine, KnowledgeCard, StoryNode
from tests.test_guide_agent_and_vlm import _FakeLlmClient


class TestGuideIngestor(unittest.TestCase):
    def test_fetch_source_document_local_html_and_cache(self) -> None:
        html = """
        <html>
          <head><title>Test</title><script>var bad=1;</script></head>
          <body>
            <nav>导航菜单</nav>
            <div class="news_warp_center">
              <p>前往教堂并穿越采石场获取小艇燃料。</p>
              <div class="page"><a>上一页</a><a>1</a><a>下一页</a></div>
            </div>
            <footer>版权信息</footer>
          </body>
        </html>
        """
        with tempfile.TemporaryDirectory() as td:
            html_path = Path(td) / "ch3.html"
            html_path.write_text(html, encoding="utf-8")
            doc = asyncio.run(
                fetch_source_document(
                    GuideSourceEntry(
                        name="本地测试页",
                        local_file=str(html_path),
                        lang="zh",
                        selector=".news_warp_center",
                    )
                )
            )
        self.assertTrue(doc.ok)
        self.assertIn("前往教堂并穿越采石场获取小艇燃料", doc.text)
        self.assertNotIn("导航菜单", doc.text)
        self.assertNotIn("版权信息", doc.text)
        self.assertNotIn("var bad", doc.text)
        self.assertNotIn("上一页", doc.text)

    def test_clean_gamersky_noise_and_fair_group_budget_split(self) -> None:
        html = """
        <div class="Mid2L_con">
          <div class="gs_ccs_solve">导航目录</div>
          <p>展开</p>
          <p>第12页：第3章-集会厅</p>
          <p>打掉集会厅吊灯拿紫馨石。</p>
          <p>本文由游民星空制作发布，未经允许禁止转载。</p>
          <div class="page_css"><a>下一页</a></div>
        </div>
        """
        cleaned = _clean_html_to_text(html, selector=".Mid2L_con")
        self.assertIn("打掉集会厅吊灯拿紫馨石", cleaned)
        self.assertNotIn("导航目录", cleaned)
        self.assertNotIn("本文由游民星空制作发布", cleaned)
        self.assertNotIn("展开", cleaned)
        self.assertNotIn("下一页", cleaned)

        docs = [
            FetchedDocument(name="3DM_P1", url="https://www.3dmgame.com/p1", source_group="3dm", ok=True, text="A" * 5000),
            FetchedDocument(name="3DM_P2", url="https://www.3dmgame.com/p2", source_group="3dm", ok=True, text="B" * 5000),
            FetchedDocument(name="GS_P1", url="https://www.gamersky.com/g1", source_group="gamersky", ok=True, text="C" * 5000),
            FetchedDocument(name="GS_P2", url="https://www.gamersky.com/g2", source_group="gamersky", ok=True, text="D" * 5000),
        ]
        joined = _join_docs_text_by_group(docs, "PRIMARY", 2000)
        self.assertIn("[PRIMARY:3dm | 3DM_P1", joined)
        self.assertIn("[PRIMARY:3dm | 3DM_P2", joined)
        self.assertIn("[PRIMARY:gamersky | GS_P1", joined)
        self.assertIn("[PRIMARY:gamersky | GS_P2", joined)

    def test_align_filters_hallucinated_ids_and_captures_conflicts(self) -> None:
        catalog_index = {
            "game_id": "demo_game",
            "zone_group_divisor": 100,
            "zones_by_id": {
                "45200": {"zone_id": "45200", "display_name": "教堂墓地"},
                "45400": {"zone_id": "45400", "display_name": "渔场"},
            },
            "chapters": {
                "3": {
                    "chapter": 3,
                    "skeleton_objectives": [
                        {"objective_id": 1301, "title": "前往教堂", "preferred_zone_ids": ["45200"]}
                    ],
                    "zones": [{"zone_id": "45200", "display_name": "教堂墓地"}],
                    "pois": [{"poi_id": "warp_ch03_45200_01", "name": "教堂墓地", "zone_id": "45200"}],
                }
            },
        }
        raw_draft = {
            "story_nodes": [
                {
                    "objective_id": 1301,
                    "title": "第 3 章 · 前往教堂",
                    "preferred_zone_ids": ["45200", "999999"],
                    "recommended_poi_ids": ["warp_ch03_45200_01", "fake_poi_id"],
                    "hints": {
                        "direction": "穿过墓地走向教堂正门。",
                        "approach": "绕过教堂右侧小路前往采石场。",
                        "walkthrough": "1. 穿过墓地。\n2. 检查教堂正门。",
                    },
                    "missables": ["搜刮墓地乌鸦"],
                    "verification_status": "verified",
                    "verification_note": "中英两源一致",
                },
                {
                    "objective_id": 8888,
                    "title": "幻觉目标",
                    "hints": {"direction": "a", "approach": "b", "walkthrough": "c"},
                },
            ],
            "cards": [
                {
                    "card_id": "quarry_puzzle",
                    "card_type": "puzzle",
                    "title": "采石场机关谜题",
                    "zone_ids": ["45400", "88888"],
                    "tags": ["谜题"],
                    "hints": {
                        "direction": "留意黄漆符号。",
                        "approach": "对照墙面图案输入密码。",
                        "walkthrough": "1. 观察墙面。\n2. 输入机关。",
                    },
                    "verification_status": "conflict",
                }
            ],
            "conflicts": [
                {
                    "target": "quarry_puzzle",
                    "primary_claim": "顺时针转2次",
                    "verify_claim": "左转1次上转1次",
                    "resolution_note": "请人工核对专家/普通难度差异",
                }
            ],
        }
        docs_zh = [FetchedDocument(name="zh", url="https://example.zh/3", lang="zh", ok=True, text="ok")]
        docs_en = [FetchedDocument(name="en", url="https://example.en/3", lang="en", ok=True, text="ok")]

        aligned = align_and_validate_chapter_draft(
            game_id="demo_game",
            chapter=3,
            raw_draft=raw_draft,
            chapter_index=catalog_index["chapters"]["3"],
            catalog_index=catalog_index,
            existing_pack=None,
            primary_docs=docs_zh,
            verify_docs=docs_en,
        )
        self.assertEqual(len(aligned["story_nodes"]), 1)
        node = StoryNode.model_validate(aligned["story_nodes"][0])
        self.assertEqual(node.node_id, "demo_game_ch3_1301")
        self.assertEqual(node.preferred_zone_ids, ["45200"])
        self.assertEqual(node.allowed_zone_groups, [452])
        self.assertEqual(node.recommended_poi_ids, ["warp_ch03_45200_01"])
        self.assertIn("https://example.zh/3", node.source_ref or "")
        self.assertIn("https://example.en/3", node.source_ref or "")

        self.assertEqual(len(aligned["cards"]), 1)
        card = KnowledgeCard.model_validate(aligned["cards"][0])
        self.assertEqual(card.card_id, "demo_game_ch3_quarry_puzzle")
        self.assertEqual(card.zone_ids, ["45400"])
        self.assertGreaterEqual(len(aligned["conflicts"]), 1)

    def test_end_to_end_ingest_and_safe_apply(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            tmp_games = tmp / "games"
            shutil.copytree(repo_root / "games" / "re4_remake", tmp_games / "re4_remake")
            kdir = tmp_games / "re4_remake" / "knowledge"
            story_before = json.loads((kdir / "story_graph.json").read_text(encoding="utf-8"))
            cards_before = json.loads((kdir / "cards.json").read_text(encoding="utf-8"))

            zh_html = tmp / "ch3_zh.html"
            en_html = tmp / "ch3_en.html"
            zh_html.write_text("<div class='news_warp_center'>第三章前往教堂和渔场拿燃料。</div>", encoding="utf-8")
            en_html.write_text("<div class='entry-content'>Head for the church and get boat fuel.</div>", encoding="utf-8")

            manifest = SourceManifest(
                game_id="re4_remake",
                primary_language="zh",
                chapters=[
                    ChapterSourceSpec(
                        chapter=3,
                        primary_sources=[GuideSourceEntry(name="zh3", local_file=str(zh_html), lang="zh")],
                        verify_sources=[GuideSourceEntry(name="en3", local_file=str(en_html), lang="en")],
                    )
                ],
            )
            catalog_index = {
                "game_id": "re4_remake",
                "zone_group_divisor": 100,
                "zones_by_id": {"45200": {"zone_id": "45200", "display_name": "教堂墓地"}},
                "chapters": {
                    "3": {
                        "chapter": 3,
                        "skeleton_objectives": [
                            {"objective_id": 1301, "title": "前往教堂", "preferred_zone_ids": ["45200"]}
                        ],
                        "zones": [{"zone_id": "45200", "display_name": "教堂墓地"}],
                        "pois": [],
                    }
                },
                "items": [],
                "quests": [],
            }
            llm = _FakeLlmClient(
                [
                    {
                        "story_nodes": [
                            {
                                "objective_id": 1301,
                                "title": "第 3 章 · 穿过墓地前往教堂",
                                "preferred_zone_ids": ["45200"],
                                "recommended_poi_ids": [],
                                "hints": {
                                    "direction": "沿墓地石径前往教堂正门。",
                                    "approach": "教堂正门上锁后改走右侧采石场路线。",
                                    "walkthrough": "1. 穿过墓地。\n2. 调查教堂大门后右转前往采石场。",
                                },
                                "missables": ["打破蓝色徽章2"],
                                "verification_status": "verified",
                                "verification_note": "两源一致",
                            }
                        ],
                        "cards": [
                            {
                                "card_id": "verified_card",
                                "card_type": "tactic",
                                "title": "墓地走位建议",
                                "zone_ids": ["45200"],
                                "tags": ["墓地"],
                                "hints": {"direction": "贴右走。", "approach": "躲开捕兽夹。", "walkthrough": "1. 贴右快速通过。"},
                                "verification_status": "verified",
                            },
                            {
                                "card_id": "conflict_card",
                                "card_type": "puzzle",
                                "title": "冲突卡片不应自动合入",
                                "zone_ids": ["45200"],
                                "tags": ["冲突"],
                                "hints": {"direction": "d", "approach": "a", "walkthrough": "1. w"},
                                "verification_status": "conflict",
                            },
                        ],
                        "conflicts": [],
                    }
                ]
            )
            pack = FileKnowledgeEngine(games_dir=tmp_games).load_pack("re4_remake")
            result = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm,  # type: ignore[arg-type]
                    chapters=[3],
                    existing_pack=pack,
                    cache_dir=tmp / "cache",
                )
            )
            out_dir = tmp / "ingested"
            written = write_ingestion_outputs(result, out_dir)
            for p in written.values():
                self.assertTrue(p.exists())

            applied = apply_ingested_drafts(out_dir, kdir, include_conflicts=False)
            self.assertEqual(applied, {"added_story_nodes": 1, "added_cards": 1})

            story_after = json.loads((kdir / "story_graph.json").read_text(encoding="utf-8"))
            cards_after = json.loads((kdir / "cards.json").read_text(encoding="utf-8"))
            self.assertEqual(len(story_after), len(story_before) + 1)
            self.assertEqual(len(cards_after), len(cards_before) + 1)
            self.assertNotIn("re4_remake_ch3_conflict_card", {c["card_id"] for c in cards_after})


if __name__ == "__main__":
    unittest.main()
