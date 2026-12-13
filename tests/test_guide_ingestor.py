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
    audit_chapter_coverage,
    fetch_source_document,
    ingest_chapters,
    render_pack_comparison_markdown,
    validate_progressive_diversity,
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
            story_before = [
                n
                for n in json.loads((kdir / "story_graph.json").read_text(encoding="utf-8"))
                if n.get("chapter") != 3
            ]
            (kdir / "story_graph.json").write_text(json.dumps(story_before, ensure_ascii=False, indent=2), encoding="utf-8")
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
                                "title": "穿过墓地前往教堂",
                                "preferred_zone_ids": ["45200"],
                                "recommended_poi_ids": [],
                                "hints": {
                                    "direction": "沿墓地石径向北穿过林间空地前往教堂正门。",
                                    "approach": "教堂正门上锁后先调查大门，随后改走右侧采石场路线绕行寻找燃料。",
                                    "walkthrough": "1. 穿过墓地注意乌鸦与陷阱。\n2. 调查教堂大门后右转前往采石场。",
                                },
                                "missables": ["打破蓝色徽章"],
                                "verification_status": "verified",
                                "verification_note": "三源一致",
                            }
                        ],
                        "conflicts": [],
                    },
                    {
                        "cards": [
                            {
                                "card_id": "verified_card",
                                "card_type": "tactic",
                                "title": "墓地双屋走位策略",
                                "zone_ids": ["45200"],
                                "tags": ["墓地"],
                                "hints": {
                                    "direction": "进入墓地主路后优先留意右侧石碑与房屋掩体。",
                                    "approach": "利用石碑视野遮挡远程敌人，绕避脚下捕兽夹后迅速穿出墓地区。",
                                    "walkthrough": "1. 贴右侧石墙前行。\n2. 拆掉或绕开草丛捕兽夹后直行。",
                                },
                                "verification_status": "verified",
                            },
                            {
                                "card_id": "conflict_card",
                                "card_type": "puzzle",
                                "title": "冲突卡片不应自动合入",
                                "zone_ids": ["45200"],
                                "tags": ["冲突"],
                                "hints": {
                                    "direction": "观察门侧壁画提示的旋转方向后决定转盘位置。",
                                    "approach": "对照墙面图案左右微调，先确定顶部基准图案后再锁定其余刻度。",
                                    "walkthrough": "1. 查看壁画。\n2. 旋转机关对准符号。",
                                },
                                "verification_status": "conflict",
                            },
                        ],
                        "conflicts": [],
                    },
                    {"cards": [], "conflicts": []},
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
            written = write_ingestion_outputs(result, out_dir, existing_pack=pack)
            self.assertIn("comparison", written)
            for p in written.values():
                self.assertTrue(p.exists())

            applied = apply_ingested_drafts(out_dir, kdir, include_conflicts=False)
            self.assertEqual(applied, {"added_story_nodes": 1, "added_cards": 1})

            story_after = json.loads((kdir / "story_graph.json").read_text(encoding="utf-8"))
            cards_after = json.loads((kdir / "cards.json").read_text(encoding="utf-8"))
            self.assertEqual(len(story_after), len(story_before) + 1)
            self.assertEqual(len(cards_after), len(cards_before) + 1)
            self.assertNotIn("re4_remake_ch3_conflict_card", {c["card_id"] for c in cards_after})

    def test_validate_progressive_diversity_and_pass3_repair(self) -> None:
        v1 = validate_progressive_diversity(
            "村长宅邸阁楼机关",
            {
                "direction": "村长宅邸阁楼机关",
                "approach": "村长宅邸阁楼机关",
                "walkthrough": "去二楼开机关",
            },
        )
        self.assertIn("direction_equals_title", v1)
        self.assertIn("approach_equals_title", v1)
        self.assertIn("walkthrough_missing_steps", v1)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "ch5.html"
            src.write_text("<div class='news_warp_center'>村长宅邸二楼阁楼有隐藏通道。</div>", encoding="utf-8")
            manifest = SourceManifest(
                game_id="demo_game",
                audit_keywords={"collectible": ["不存在的特殊词"]},
                chapters=[
                    ChapterSourceSpec(
                        chapter=5,
                        primary_sources=[GuideSourceEntry(name="p5", local_file=str(src))],
                        verify_sources=[],
                    )
                ],
            )
            catalog_index = {
                "game_id": "demo_game",
                "zone_group_divisor": 100,
                "zones_by_id": {"44110": {"zone_id": "44110", "display_name": "村长宅邸"}},
                "chapters": {
                    "5": {
                        "chapter": 5,
                        "skeleton_objectives": [{"objective_id": 2202, "title": "撤离", "preferred_zone_ids": ["44110"]}],
                        "zones": [{"zone_id": "44110", "display_name": "村长宅邸"}],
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
                                "objective_id": 2202,
                                "title": "撤离村长宅邸",
                                "preferred_zone_ids": ["44110"],
                                "hints": {
                                    "direction": "从二楼离开卧室前先环顾周边墙壁与高处。",
                                    "approach": "注意墙面可互动的装饰机关开启阁楼暗梯，收集完毕再下楼撤离。",
                                    "walkthrough": "1. 调查二楼墙面。\n2. 爬上阁楼搜刮后从正门离开。",
                                },
                                "verification_status": "verified",
                            }
                        ]
                    },
                    {"cards": []},
                    {
                        "cards": [
                            {
                                "card_id": "attic_secret",
                                "card_type": "collectible",
                                "title": "村长宅邸阁楼机关与防漏",
                                "zone_ids": ["44110"],
                                "hints": {
                                    "direction": "村长宅邸阁楼机关与防漏",
                                    "approach": "",
                                    "walkthrough": "1. 二楼互动相框开阁楼。\n2. 贴左墙找木箱后收藏品。",
                                },
                                "verification_status": "verified",
                            }
                        ]
                    },
                    # Pass 3B repair response
                    {
                        "repaired_items": [
                            {
                                "id": "demo_game_ch5_attic_secret",
                                "hints": {
                                    "direction": "上二楼卧室先留意墙边歪斜相框，开启隐藏上层通道需要同伴协作。",
                                    "approach": "相框暗格可打开天花板活板门，托举同伴放下木梯后注意木箱后方死角与可蹲伏洞口。",
                                    "walkthrough": "1. 调查二楼卧室歪斜相框开启活板门。\n2. 托举同伴放下木梯后爬入阁楼搜刮木箱后隐藏点位。",
                                },
                            }
                        ]
                    },
                ]
            )
            res = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm,  # type: ignore[arg-type]
                    chapters=[5],
                )
            )
            self.assertEqual(len(llm.calls), 4)
            rep = res["chapter_reports"][0]
            self.assertGreaterEqual(rep["diversity_initial_issues"], 1)
            self.assertEqual(rep["diversity_remaining_issues"], 0)
            card = res["cards_draft"][0]
            self.assertNotEqual(card["hints"]["direction"], card["title"])
            self.assertEqual(validate_progressive_diversity(card["title"], card["hints"]), [])

    def test_multipass_merge_quest_enemy_alignment_and_coverage_supplement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "ch4.html"
            src.write_text(
                "<div class='news_warp_center'>湖畔有蓝色徽章悬赏和发条城主人偶，山洞有巨人Boss，祭坛藏有免费红9手枪与六角石板谜题。</div>",
                encoding="utf-8",
            )
            manifest = SourceManifest(
                game_id="demo_game",
                audit_keywords={
                    "castellan": ["发条城主人偶", "城主人偶"],
                    "quest": ["蓝色徽章", "悬赏"],
                    "weapon": ["手枪", "免费"],
                },
                chapters=[
                    ChapterSourceSpec(
                        chapter=4,
                        primary_sources=[GuideSourceEntry(name="p4", local_file=str(src))],
                        verify_sources=[],
                    )
                ],
            )
            catalog_index = {
                "game_id": "demo_game",
                "zone_group_divisor": 100,
                "zones_by_id": {"45100": {"zone_id": "45100", "display_name": "大湖"}},
                "chapters": {
                    "4": {
                        "chapter": 4,
                        "skeleton_objectives": [{"objective_id": 2101, "title": "探索大湖", "preferred_zone_ids": ["45100"]}],
                        "zones": [{"zone_id": "45100", "display_name": "大湖"}],
                        "pois": [],
                    }
                },
                "items": [],
                "quests": [{"quest_id": 10004, "enum_name": "Quest_Main_004", "complete_hint": "破坏全部蓝色徽章"}],
                "enemies": [{"kind_id": 1, "kind_name": "ch1_e0z0"}],
            }
            llm = _FakeLlmClient(
                [
                    {
                        "story_nodes": [
                            {
                                "objective_id": 2101,
                                "title": "大湖自由探索寻宝",
                                "preferred_zone_ids": ["45100"],
                                "hints": {
                                    "direction": "驾驶小艇优先环顾湖中央与东北角码头高处标志。",
                                    "approach": "先乘船拿取两处洞穴钥匙石板再回湖心收集免费武器与蓝色徽章悬赏。",
                                    "walkthrough": "1. 开船到东岸洞窟。\n2. 收集钥匙石板与武器后回主线。",
                                },
                                "verification_status": "verified",
                            }
                        ]
                    },
                    {
                        "cards": [
                            {
                                "card_id": "giant_boss",
                                "card_type": "boss",
                                "title": "采石场巨人讨伐战术",
                                "zone_ids": ["45100"],
                                "enemy_kinds": ["ch1_e0z0", "FAKE_ENEMY"],
                                "difficulty_variants": {"Standard": "3轮硬直可破", "Hardcore": "血量更高建议带闪光"},
                                "hints": {
                                    "direction": "进入开阔场前先准备高威力步枪与手榴弹，留意场边障碍。",
                                    "approach": "攻击头部逼出背部寄生虫弱点，待援助吸引仇恨时输出并在倒地上背连刀。",
                                    "walkthrough": "1. 枪击头部逼出弱点。\n2. 倒地后近身触发处决割虫。",
                                },
                                "verification_status": "verified",
                            }
                        ]
                    },
                    {
                        "cards": [
                            {
                                "card_id": "lake_badges",
                                "card_type": "quest",
                                "title": "大湖蓝色徽章全点位",
                                "zone_ids": ["45100"],
                                "quest_ids": [10004, 99999],
                                "hints": {
                                    "direction": "接取大湖岸边蓝纸后驾船环绕湖区岸壁与沉船检查。",
                                    "approach": "按逆时针方向逐个排查湖心沉船、小岛渔屋屋檐与洞窟码头高木梁。",
                                    "walkthrough": "1. 沉船船头木架。\n2. 东北方小岛小屋房檐下。",
                                },
                                "verification_status": "verified",
                            },
                            {
                                "card_id": "lake_weapon",
                                "card_type": "weapon",
                                "title": "湖心沉船免费手枪拿法",
                                "zone_ids": ["45100"],
                                "hints": {
                                    "direction": "驾船前往湖泊正中央搁浅的破损大船甲板探索宝箱。",
                                    "approach": "绕过船体中部缺口登上船头甲板打开红色木箱，旁边还有稀有金属宝物。",
                                    "walkthrough": "1. 停靠湖心沉船梯口。\n2. 上船头开箱拿免费武器。",
                                },
                                "verification_status": "verified",
                            },
                        ]
                    },
                    # Pass 3A supplement for missing castellan!
                    {
                        "cards": [
                            {
                                "card_id": "ch4_castellan",
                                "card_type": "collectible",
                                "title": "森林祭坛发条城主人偶",
                                "zone_ids": ["45100"],
                                "hints": {
                                    "direction": "乘船前往湖畔北侧上岸后的铁门后祭坛林区仔细听机械声。",
                                    "approach": "绕到祭坛高台后方栅栏铁丝网边缘，向下望石坡阴影即可发现发条人偶。",
                                    "walkthrough": "1. 穿过祭坛北侧铁门。\n2. 在栅栏边缘朝斜下方草丛开枪击碎城主人偶。",
                                },
                                "verification_status": "verified",
                            }
                        ]
                    },
                ]
            )
            res = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm,  # type: ignore[arg-type]
                    chapters=[4],
                )
            )
            cards = res["cards_draft"]
            self.assertEqual(len(cards), 4)
            boss = next(c for c in cards if c["card_id"] == "demo_game_ch4_giant_boss")
            self.assertEqual(boss["enemy_kinds"], ["ch1_e0z0"])
            self.assertEqual(boss["difficulty_variants"]["Standard"], "3轮硬直可破")
            quest_c = next(c for c in cards if c["card_id"] == "demo_game_ch4_lake_badges")
            self.assertEqual(quest_c["quest_ids"], [10004])
            self.assertTrue(any("城主人偶" in c["title"] for c in cards))
            self.assertEqual(res["chapter_reports"][0]["audit_coverage"]["missing_categories"], [])

    def test_checkpoint_resume_and_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "ch1.html"
            src.write_text("<div class='news_warp_center'>第一章村庄攻略内容。</div>", encoding="utf-8")
            manifest = SourceManifest(
                game_id="demo_game",
                audit_keywords={"collectible": ["不会触发"]},
                chapters=[
                    ChapterSourceSpec(
                        chapter=1,
                        primary_sources=[GuideSourceEntry(name="p1", local_file=str(src))],
                    )
                ],
            )
            catalog_index = {
                "game_id": "demo_game",
                "zone_group_divisor": 100,
                "zones_by_id": {"40200": {"zone_id": "40200", "display_name": "村庄广场"}},
                "chapters": {
                    "1": {
                        "chapter": 1,
                        "skeleton_objectives": [{"objective_id": 1101, "title": "前往村庄", "preferred_zone_ids": ["40200"]}],
                        "zones": [{"zone_id": "40200", "display_name": "村庄广场"}],
                        "pois": [],
                    }
                },
                "items": [],
                "quests": [],
            }
            payload = [
                {
                    "story_nodes": [
                        {
                            "objective_id": 1101,
                            "title": "潜入村庄外围",
                            "preferred_zone_ids": ["40200"],
                            "hints": {
                                "direction": "沿林间土路向北经过木门进入前方农舍区。",
                                "approach": "保持蹲伏留意草丛陷阱，先解决落单敌人节省初期手枪弹药。",
                                "walkthrough": "1. 沿林路北进。\n2. 进入小屋查看线索。",
                            },
                            "verification_status": "verified",
                        }
                    ]
                },
                {"cards": []},
                {"cards": []},
            ]
            ckpt_dir = tmp / "ckpts"
            llm1 = _FakeLlmClient(payload)
            res1 = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm1,  # type: ignore[arg-type]
                    chapters=[1],
                    checkpoints_dir=ckpt_dir,
                    rebuild=False,
                )
            )
            self.assertEqual(len(llm1.calls), 3)
            self.assertTrue((ckpt_dir / "ch_01.json").exists())

            # Second run should reuse checkpoint and make 0 LLM calls
            llm2 = _FakeLlmClient([])
            res2 = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm2,  # type: ignore[arg-type]
                    chapters=[1],
                    checkpoints_dir=ckpt_dir,
                    rebuild=False,
                )
            )
            self.assertEqual(len(llm2.calls), 0)
            self.assertEqual(res2["story_nodes_draft"], res1["story_nodes_draft"])

            # With rebuild=True, LLM should be called again
            llm3 = _FakeLlmClient(payload)
            asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm3,  # type: ignore[arg-type]
                    chapters=[1],
                    checkpoints_dir=ckpt_dir,
                    rebuild=True,
                )
            )
            self.assertEqual(len(llm3.calls), 3)

    def test_render_pack_comparison_markdown(self) -> None:
        pack = FileKnowledgeEngine().load_pack("re4_remake")
        sample_result = {
            "game_id": "re4_remake",
            "generated_at": "2026-11-29T00:00:00Z",
            "chapters": [1, 6],
            "story_nodes_draft": [
                {
                    "node_id": "re4_remake_ch1_1101",
                    "chapter": 1,
                    "objective_ids": [1101],
                    "title": "第 1 章 · 森林小道与猎人小屋",
                    "hints": {
                        "direction": "沿森林小道前往猎人小屋调查失踪线索。",
                        "approach": "先取一楼桌面钥匙开门进地下室，利用体术节省弹药。",
                        "walkthrough": "1. 钻过栅栏进屋。\n2. 拿钥匙进地下室。",
                    },
                    "missables": ["一楼走廊草药"],
                }
            ],
            "cards_draft": [
                {
                    "card_id": "re4_remake_ch1_quest_farm",
                    "card_type": "quest",
                    "chapter": 1,
                    "title": "农场蓝色徽章悬赏全点位",
                    "zone_ids": ["43300"],
                    "quest_ids": [10001],
                    "hints": {
                        "direction": "在打字机小屋前墙面撕下蓝纸，留意谷仓与风车高处。",
                        "approach": "按屋檐、牛棚、东二楼与猪圈棚顺序逐个射击 5 个徽章。",
                        "walkthrough": "1. 存档屋檐下。\n2. 牛棚梁后。",
                    },
                },
                {
                    "card_id": "re4_remake_ch1_new_castellan",
                    "card_type": "collectible",
                    "chapter": 1,
                    "title": "第1章发条城主人偶（湖畔聚落）",
                    "zone_ids": ["43400"],
                    "hints": {
                        "direction": "在湖畔聚落外侧废屋破损屋檐抬头寻找发声木偶。",
                        "approach": "先清除巡逻村民，站在屋外道路仰视屋顶缺口即可精准击毁。",
                        "walkthrough": "1. 清场湖畔。\n2. 仰视屋顶横梁击毁人偶。",
                    },
                },
            ],
        }
        md = render_pack_comparison_markdown(sample_result, pack)
        self.assertIn("第 1 章", md)
        self.assertIn("第 6 章", md)
        self.assertIn("re4_remake_ch1_farm_blue_medallions_quest", md)
        self.assertIn("第1章发条城主人偶", md)

    def test_zone_scoped_subnodes_egocentric_validation_and_rebuild_nodes_only(self) -> None:
        v_ego = validate_progressive_diversity(
            "村庄广场围攻",
            {
                "direction": "进入广场后，左前方有可进入的双层木屋。",
                "approach": "围攻核心是拖延时间到钟声响起，进入北侧双层屋拿枪后沿屋顶周旋。",
                "walkthrough": "1. 进入北侧双层屋拿枪。\n2. 翻窗上屋顶兜圈等钟声。",
            },
            is_story_node=True,
        )
        self.assertIn("egocentric_direction_in_hints", v_ego)

        v_long = validate_progressive_diversity(
            "第2章全流程",
            {
                "direction": "沿山路向东南前往溪谷再折返工厂开启大门。",
                "approach": "在溪谷高处取六角浮雕后再回工厂嵌合开启大门前往村长宅邸。",
                "walkthrough": "1. " + ("详细步骤描述一段很长的流程文本。" * 14) + "\n2. 结束本章。",
            },
            is_story_node=True,
        )
        self.assertIn("walkthrough_too_long", v_long)

        catalog_index = {
            "game_id": "demo_game",
            "zone_group_divisor": 100,
            "zones_by_id": {
                "44200": {"zone_id": "44200", "display_name": "废弃工厂"},
                "44400": {"zone_id": "44400", "display_name": "溪谷"},
                "44110": {"zone_id": "44110", "display_name": "村长宅邸"},
            },
            "chapters": {
                "2": {
                    "chapter": 2,
                    "skeleton_objectives": [{"objective_id": 1202, "title": "前往教堂", "preferred_zone_ids": ["44200"]}],
                    "zones": [
                        {"zone_id": "44200", "display_name": "废弃工厂"},
                        {"zone_id": "44400", "display_name": "溪谷"},
                        {"zone_id": "44110", "display_name": "村长宅邸"},
                    ],
                    "pois": [],
                }
            },
            "items": [],
            "quests": [],
        }
        split_raw = {
            "story_nodes": [
                {
                    "objective_id": 1202,
                    "sub_slug": "factory",
                    "title": "废弃工厂夺回装备",
                    "preferred_zone_ids": ["44200"],
                    "hints": {
                        "direction": "沿主通道潜行取菜刀并折返西北角装备室夺回手提箱。",
                        "approach": "注意限时阀门时限，拿回装备后先见商人再推进至溪谷入口。",
                        "walkthrough": "1. 尸体取菜刀潜行绕背。\n2. 开转盘限时门拿回手提箱并见商人。",
                    },
                    "verification_status": "verified",
                },
                {
                    "objective_id": 1202,
                    "sub_slug": "valley",
                    "title": "溪谷取六边形浮雕",
                    "preferred_zone_ids": ["44400"],
                    "hints": {
                        "direction": "翻窗进入溪谷东侧高台木屋并登上屋顶宝箱取浮雕。",
                        "approach": "利用高台木屋错位卡点，拿小钥匙与浮雕后扭转出口绞盘捷径。",
                        "walkthrough": "1. 翻窗进东侧大屋拿小钥匙。\n2. 爬梯上屋顶拿六边形浮雕后开绞盘回工厂。",
                    },
                    "verification_status": "verified",
                },
            ],
            "cards": [],
        }
        aligned = align_and_validate_chapter_draft(
            game_id="demo_game",
            chapter=2,
            raw_draft=split_raw,
            chapter_index=catalog_index["chapters"]["2"],
            catalog_index=catalog_index,
            existing_pack=None,
            primary_docs=[],
            verify_docs=[],
        )
        self.assertEqual(len(aligned["story_nodes"]), 2)
        self.assertEqual(aligned["aligned_objectives"], 1)
        self.assertEqual(
            [n["node_id"] for n in aligned["story_nodes"]],
            ["demo_game_ch2_1202_factory", "demo_game_ch2_1202_valley"],
        )

        # Test rebuild_nodes_only preserves checkpoint cards and fixes egocentric wording on them
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            src = tmp / "ch2.html"
            src.write_text("<div class='news_warp_center'>第2章 工厂、溪谷、村长宅邸。</div>", encoding="utf-8")
            manifest = SourceManifest(
                game_id="demo_game",
                audit_keywords={"collectible": ["不会触发"]},
                chapters=[ChapterSourceSpec(chapter=2, primary_sources=[GuideSourceEntry(name="p2", local_file=str(src))])],
            )
            ckpt_dir = tmp / "ckpts"
            ckpt_dir.mkdir()
            (ckpt_dir / "ch_02.json").write_text(
                json.dumps(
                    {
                        "chapter": 2,
                        "saved_at": "2026-12-01T00:00:00Z",
                        "aligned": {
                            "chapter": 2,
                            "expected_objectives": 1,
                            "aligned_objectives": 1,
                            "story_nodes": [],
                            "cards": [
                                {
                                    "card_id": "demo_game_ch2_old_card",
                                    "card_type": "tactic",
                                    "chapter": 2,
                                    "title": "旧卡片方位修复测试",
                                    "zone_ids": ["44200"],
                                    "tags": ["测试"],
                                    "hints": {
                                        "direction": "进入厂房后，左前方锅炉附近可发现贵重品。",
                                        "approach": "趁敌人背对时蹲行接近厂房深处锅炉旁拾取蓝宝石再撤离。",
                                        "walkthrough": "1. 蹲行贴墙进入主厂房。\n2. 打开北侧第二座锅炉取蓝宝石。",
                                    },
                                    "source_ref": "cached",
                                    "verification_status": "verified",
                                }
                            ],
                            "conflicts": [],
                            "source_refs": [str(src)],
                        },
                        "chapter_report": {"chapter": 2},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            llm = _FakeLlmClient(
                [
                    # Pass 1 only
                    {"story_nodes": split_raw["story_nodes"], "conflicts": []},
                    # Pass 3B repair fixes egocentric card
                    {
                        "repaired_items": [
                            {
                                "id": "demo_game_ch2_old_card",
                                "hints": {
                                    "direction": "进入主厂房深处后，留意北墙排成一列的旧锅炉炉膛。",
                                    "approach": "趁巡逻敌人背对时蹲行接近北侧第二座锅炉拾取蓝宝石再撤离。",
                                    "walkthrough": "1. 蹲行贴墙进入主厂房。\n2. 打开北侧第二座锅炉取蓝宝石。",
                                },
                            }
                        ]
                    },
                ]
            )
            res = asyncio.run(
                ingest_chapters(
                    manifest=manifest,
                    catalog_index=catalog_index,
                    llm_client=llm,  # type: ignore[arg-type]
                    chapters=[2],
                    checkpoints_dir=ckpt_dir,
                    rebuild_nodes_only=True,
                )
            )
            self.assertEqual(len(llm.calls), 2)
            self.assertEqual(len(res["story_nodes_draft"]), 2)
            self.assertEqual(len(res["cards_draft"]), 1)
            self.assertEqual(
                validate_progressive_diversity(res["cards_draft"][0]["title"], res["cards_draft"][0]["hints"]),
                [],
            )


if __name__ == "__main__":
    unittest.main()
