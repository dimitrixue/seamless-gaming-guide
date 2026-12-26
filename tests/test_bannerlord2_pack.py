from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
from typing import Any
import unittest

from aiohttp.test_utils import AioHTTPTestCase

from core.guide_agent import LlmGuideAgent, _summarize_extensions
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmResponse
from core.models import (
    CoordSystem,
    Vec3,
    compute_relative_bearing_deg,
)
from core.screen_capture import CapturedFrame, ScreenCaptureService
from core.server import create_app
from core.skeleton import (
    apply_safe_skeleton_to_pack,
    build_knowledge_skeleton,
    write_skeleton_outputs,
)
from games.bannerlord2.adapter import (
    Bannerlord2Adapter,
    _dedupe_decision,
    derive_campaign_stage,
)
from games.bannerlord2.tools.import_skeleton import (
    MAP_ZONE_ID,
    build_bannerlord_skeleton_input,
    load_cn_dict,
    parse_settlements,
    resolve_name,
)
from games.bannerlord2.tools.launch_live_guide import _describe_telemetry_source

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPO_ROOT / "games" / "bannerlord2" / "fixtures"


def _fresh_dir(suffix: str) -> Path:
    """临时目录（仓库 data/runtime 下显式路径，规避沙箱环境 mkdtemp 语义差异）。"""
    d = REPO_ROOT / "data" / "runtime" / f"_test_{suffix}_{os.getpid()}"
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _rm_dir(d: Path) -> None:
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)

BANNERLORD_COORD = CoordSystem(up_axis="z", handedness="right", unit="meter", yaw_zero="north_+y")

_SCALAR_EXTENSION_KEYS = {
    "campaign_day",
    "clan_tier",
    "season_day",
    "party_size",
    "party_limit",
    "party_morale",
    "food_days",
    "daily_gold_change",
    "conspiracy_strength",
    "party_wounded_ratio",
    "campaign_stage",
}
_FLAT_DICT_KEYS = {"fief_alert", "siege_state", "battle_summary", "trade_tip", "party_composition"}
_NAMED_LIST_KEYS = {"troop_roster", "active_wars", "active_quests", "companion_radar"}


def _load_fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class _FakeLlmClient:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> LlmResponse:
        self.calls.append(messages)
        idx = min(len(self.calls) - 1, len(self._responses) - 1)
        return LlmResponse(
            content=json.dumps(self._responses[idx], ensure_ascii=False),
            model="deepseek-flash",
            latency_ms=40,
            prompt_tokens=100,
            completion_tokens=40,
            reasoning_tokens=10,
            total_tokens=140,
        )


class _FakeScreenCapture(ScreenCaptureService):
    def capture(self, game_id: str, **kwargs: Any) -> CapturedFrame:
        return CapturedFrame(ok=False, source="unavailable", error="screen grab failed")


class TestBannerlord2AdapterFixtures(unittest.TestCase):
    def test_campaign_fixture_schema_and_contract(self) -> None:
        raw = _load_fixture("sample_campaign.json")
        frame = Bannerlord2Adapter().transform(raw)
        self.assertEqual(frame.schema_version, "1.0")
        self.assertEqual(frame.game_id, "bannerlord2")
        self.assertEqual(frame.session.mode, "campaign_map")
        self.assertEqual(frame.region.chapter, 2)
        self.assertEqual(frame.region.chapter_name, "雇佣兵与经济起飞")
        # 大地图态统一区域 ID（评审 B1 修复）
        self.assertEqual(frame.region.zone_id, "calradia_map")
        self.assertEqual(frame.region.zone_name, "厄庇克洛忒亚")
        self.assertEqual(frame.pose.coord_system.up_axis, "z")
        self.assertEqual(frame.pose.coord_system.handedness, "right")
        self.assertEqual(frame.pose.coord_system.yaw_zero, "north_+y")
        self.assertEqual(frame.pose.position.z, 0.0)
        self.assertIsNone(frame.vitals.health)
        self.assertFalse(frame.capabilities.vitals)
        self.assertTrue(frame.capabilities.position)
        self.assertTrue(frame.capabilities.entities)
        # 大地图 in_combat 必须是 False 而不是 None
        self.assertFalse(frame.session.in_combat)
        self.assertEqual(frame.economy.currencies["denars"], 45680.0)
        self.assertEqual(frame.objective.current_id, "rebuild_player_clan_storymode_quest")
        self.assertEqual(len(frame.entities.nearby_hostiles), 1)
        self.assertEqual(frame.entities.nearby_hostiles[0].kind, "looter")
        self.assertEqual(len(frame.entities.nearby_interactables), 3)
        # campaign 嵌套下的 party_composition 必须被读取（评审 C 修复）
        self.assertIn("party_composition", frame.extensions)
        self.assertAlmostEqual(frame.extensions["party_composition"]["infantry"], 0.42)
        # active_wars 结构化 strength_ratio 必须折叠进 name（评审 C 修复）
        war_names = [item["name"] for item in frame.extensions["active_wars"]]
        self.assertTrue(any("战力比" in n for n in war_names))

        # extensions 扁平化契约：标量 / ≤8 标量浅字典（无 name 键）/ ≤12 项 {"name":...} 列表
        extensions = frame.extensions
        for key in _SCALAR_EXTENSION_KEYS:
            if extensions.get(key) is not None:
                self.assertIsInstance(extensions[key], (int, float), f"{key} 应为标量")
        for key in _FLAT_DICT_KEYS:
            value = extensions.get(key)
            if value is None:
                continue
            self.assertIsInstance(value, dict, f"{key} 应为浅字典")
            self.assertNotIn("name", value, f"{key} 不得含 name 键")
            self.assertLessEqual(len(value), 8, f"{key} 超过 8 个标量键")
            for sub_key, sub_value in value.items():
                self.assertIsInstance(sub_value, (str, int, float, bool), f"{key}.{sub_key} 应为标量")
        for key in _NAMED_LIST_KEYS:
            value = extensions.get(key)
            if value is None:
                continue
            self.assertIsInstance(value, list, f"{key} 应为列表")
            self.assertLessEqual(len(value), 12, f"{key} 超过 12 项")
            for item in value:
                self.assertIsInstance(item, dict)
                self.assertIn("name", item)
                self.assertIsInstance(item["name"], str)
                self.assertTrue(item["name"].strip())

        # _summarize_extensions 可正常消化（无异常、命名列表可提取）
        summary = _summarize_extensions(extensions)
        self.assertIn("troop_roster", summary)
        self.assertIn("帝国精英具装骑兵 x8", summary["troop_roster"])

    def test_battle_fixture_vitals_and_hostiles(self) -> None:
        raw = _load_fixture("sample_battle.json")
        frame = Bannerlord2Adapter().transform(raw)
        self.assertEqual(frame.session.mode, "battle")
        self.assertTrue(frame.session.in_combat)
        self.assertEqual(frame.region.chapter, 4)
        self.assertEqual(frame.region.zone_id, "battle_zone")
        self.assertEqual(frame.region.map_id, "battle_plain")
        self.assertAlmostEqual(frame.vitals.health_ratio, 0.76, places=3)
        self.assertEqual(frame.vitals.extra["mount_hp"], 88.0)
        self.assertTrue(frame.capabilities.vitals)
        self.assertEqual(len(frame.entities.nearby_hostiles), 3)
        self.assertEqual(frame.entities.nearby_hostiles[0].name, "库赛特可汗卫士")
        self.assertEqual(frame.entities.nearby_hostiles[0].kind, "elite_troop")
        battle_summary = frame.extensions["battle_summary"]
        self.assertEqual(battle_summary["terrain"], "平原")
        self.assertAlmostEqual(battle_summary["enemy_cav_ratio"], 0.45)
        self.assertIn("ally_downed", battle_summary)
        self.assertIn("enemy_downed", battle_summary)
        self.assertLessEqual(len(battle_summary), 8)
        self.assertNotIn("name", battle_summary)

    def test_campaign_stage_derivation(self) -> None:
        cases = [
            ((None, False, False), 1),
            ((0, False, False), 1),
            ((1, False, False), 2),
            ((2, False, False), 2),
            ((3, False, False), 3),
            ((4, False, False), 4),
            ((5, False, False), 5),
            ((6, False, False), 6),
            # 龙旗/阴谋判定不再被 tier==4 卡死（评审 A5b 修复）
            ((2, True, False), 5),
            ((3, False, True), 5),
            ((4, True, False), 5),
            ((4, False, True), 5),
            ((5, False, True), 5),
            ((6, True, True), 5),
        ]
        for (tier, delivered, conspiracy), expected in cases:
            self.assertEqual(derive_campaign_stage(tier, delivered, conspiracy), expected)

    def test_z_up_north_plus_y_bearing(self) -> None:
        observer = Vec3(x=100.0, y=100.0, z=0.0)
        self.assertAlmostEqual(
            compute_relative_bearing_deg(observer, 0.0, Vec3(x=100.0, y=110.0, z=0.0), BANNERLORD_COORD),
            0.0,
            places=3,
        )
        self.assertAlmostEqual(
            compute_relative_bearing_deg(observer, 0.0, Vec3(x=110.0, y=100.0, z=0.0), BANNERLORD_COORD),
            90.0,
            places=3,
        )
        self.assertAlmostEqual(
            compute_relative_bearing_deg(observer, 0.0, Vec3(x=90.0, y=100.0, z=0.0), BANNERLORD_COORD),
            -90.0,
            places=3,
        )

    def test_legacy_flat_snapshot_compat(self) -> None:
        # 旧版平铺快照格式（test_unified_layer 同款）仍可转换
        frame = Bannerlord2Adapter().transform(
            {
                "mode": "campaign_map",
                "campaign_day": 42,
                "settlement_name": "Poros",
                "position": {"x": 380.0, "y": 290.0, "z": 12.0},
                "denars": 14800,
                "influence": 75,
                "party_size": 68,
                "party_morale": 55.5,
            }
        )
        self.assertEqual(frame.session.mode, "campaign_map")
        self.assertEqual(frame.economy.currencies["denars"], 14800.0)
        self.assertEqual(frame.extensions["party_size"], 68.0)
        self.assertEqual(frame.region.zone_name, "Poros")
        self.assertEqual(frame.pose.position.z, 0.0)
        self.assertEqual(frame.region.chapter, 1)

    def test_bridge_dedupe_monotonic_timestamps(self) -> None:
        # P0-2 链路回归：C# 毫秒时间戳保证同秒内多帧不被 adapter 的 ts 去重吞掉
        base = _load_fixture("sample_campaign.json")
        raw_a = dict(base)
        raw_a["timestamp"] = "2026-12-13T12:00:00.100Z"
        raw_b = dict(base)
        raw_b["timestamp"] = "2026-12-13T12:00:00.350Z"
        push1, ts1, _ = _dedupe_decision(raw_a, None, None)
        self.assertTrue(push1)
        push2, ts2, _ = _dedupe_decision(raw_b, ts1, None)
        self.assertTrue(push2, "同秒不同毫秒的战斗帧绝不能被去重吞掉")
        push3, _, _ = _dedupe_decision(raw_b, ts2, None)
        self.assertFalse(push3, "相同时间戳必须去重")
        # 无时间戳快照按内容哈希去重（None == None 永不推流的回归）
        raw_c = dict(base)
        raw_c.pop("timestamp")
        push4, _, key4 = _dedupe_decision(raw_c, None, None)
        self.assertTrue(push4)
        push5, _, _ = _dedupe_decision(raw_c, None, key4)
        self.assertFalse(push5)


SUBMODULE_DIR = REPO_ROOT / "games" / "bannerlord2" / "submodule"


class TestBannerlord2SubmoduleContract(unittest.TestCase):
    """C# SubModule 源级规则校验：防止 P0/P1/P2 复审修复被后续改动回退。"""

    @staticmethod
    def _read(name: str) -> str:
        return (SUBMODULE_DIR / name).read_text(encoding="utf-8")

    def test_bat_no_where_on_venv(self) -> None:
        # P0-1：.venv 存在时直接采用；where 校验只允许出现在全局 python 回退分支
        bat = (REPO_ROOT / "start_bannerlord2_guide.bat").read_text(encoding="utf-8")
        self.assertIn("set PY=.venv\\Scripts\\python.exe", bat)
        self.assertIn("where python >nul 2>nul", bat)
        self.assertNotIn("where %PY%", bat, "带反斜杠相对路径的 where 必然误报退出")

    def test_battle_timestamp_refreshed_every_frame(self) -> None:
        # P0-2：缓存命中分支必须强制刷新 timestamp，统一生成器带毫秒精度
        battle = self._read("BattleTelemetryMissionLogic.cs")
        telemetry = self._read("TelemetryJson.cs")
        self.assertIn('clone["timestamp"] = TelemetryJson.NowUtcTimestamp();', battle)
        self.assertIn("internal static string NowUtcTimestamp()", telemetry)
        self.assertIn("yyyy-MM-dd'T'HH:mm:ss.fff'Z'", telemetry)
        self.assertNotIn('yyyy-MM-dd\'T\'HH:mm:ss\'Z\'', telemetry)

    def test_siege_in_combat_false_in_csharp(self) -> None:
        # P1-5：C# 围城态 in_combat 必须与 adapter.py 一致（只有 battle 为 true）
        telemetry = self._read("TelemetryJson.cs")
        self.assertIn('["in_combat"] = mode == "battle"', telemetry)
        self.assertNotIn('mode == "battle" || mode == "siege"', telemetry)

    def test_ally_downed_counts_killed(self) -> None:
        # P1-4：己方 AgentState.Killed 必须与 Unconscious 合并计入 ally_downed
        battle = self._read("BattleTelemetryMissionLogic.cs")
        self.assertIn(
            "state == AgentState.Killed || state == AgentState.Unconscious",
            battle,
        )

    def test_hostile_check_uses_party_mapfaction(self) -> None:
        # P0-3：敌对判定基准必须是玩家当前所属势力（封臣/雇佣兵/独立家族均准确）
        campaign = self._read("CampaignTelemetryBehavior.cs")
        self.assertIn("playerFaction = party.MapFaction ?? Clan.PlayerClan", campaign)
        self.assertNotIn("IsAtWarAgainstFaction(Clan.PlayerClan, other.MapFaction)", campaign)

    def test_publisher_worker_uses_closure_locals(self) -> None:
        # P2-8：WorkerLoop 必须带参并通过闭包传入本轮局部 queue/cts/client，
        # 工作线程内不得再读取可能被 Stop() 清空的静态 _queue/_cts/_client
        publisher = self._read("TelemetryPublisher.cs")
        self.assertIn("WorkerLoop(queue, cts, client)", publisher)
        self.assertIn("private static void WorkerLoop(", publisher)
        self.assertIn("BlockingCollection<string> queue,", publisher)
        self.assertNotIn("_queue.TryTake", publisher)
        self.assertNotIn("_cts != null ? _cts.Token", publisher)
        self.assertNotIn("_client.PostAsync", publisher)

    def test_trade_cache_no_null_penetration(self) -> None:
        # P2-7：跑商空结果同样进入 30s 缓存（命中条件不再要求 _cachedTradeTip != null）
        campaign = self._read("CampaignTelemetryBehavior.cs")
        self.assertNotIn("_cachedTradeTownId == hereId && _cachedTradeTip != null", campaign)
        self.assertIn("if (_cachedTradeTip != null)", campaign)
        self.assertIn("return new JArray();", campaign)

    def test_console_registration_gated_by_config(self) -> None:
        # P1：v1.5.7 控制台命令注册必须受 Settings.json 开关控制，发布态默认关闭
        submodule = self._read("GuideSubModule.cs")
        config = self._read("TelemetryConfig.cs")
        self.assertIn("TelemetryConfig.Instance.EnableConsoleCommandRegistration", submodule)
        self.assertIn('"enable_console_command_registration"', config)
        self.assertIn("EnableConsoleCommandRegistration { get; set; } = false", config)
        self.assertIn("CollectCommandLineFunctions()", submodule)


class TestBannerlord2KnowledgePack(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = FileKnowledgeEngine()
        cls.pack = cls.engine.load_pack("bannerlord2")

    def test_pack_loads_with_all_artifacts(self) -> None:
        self.assertGreaterEqual(len(self.pack.story_nodes), 12)
        self.assertGreaterEqual(len(self.pack.cards), 15)
        self.assertGreaterEqual(len(self.pack.enemies), 12)
        self.assertGreater(len(self.pack.pois), 200)
        self.assertGreater(len(self.pack.config.zone_names), 200)

    def test_demo_scenario_tactical_cards_present(self) -> None:
        # 期末 Demo 三大招牌场景的战术卡（12-26 扩充）必须可加载且章节已解锁
        card_map = {c.card_id: c for c in self.pack.cards}
        for cid in (
            "card_trade_spread_formula",
            "card_caravan_start",
            "card_workshop_supply_cycle",
            "card_trade_war_shock",
            "card_loyalty_daily_decomp",
            "card_festival_games_trigger",
            "card_loyalty_policy_vote",
            "card_food_loyalty_link",
            "card_garrison_loyalty",
            "card_f2_command_tree",
            "card_hold_fire_volley",
            "card_khuzait_horde_counters",
            "card_vlandia_lance_counter",
            "card_siege_trebuchet_reserve",
        ):
            self.assertIn(cid, card_map, f"缺少招牌场景战术卡 {cid}")
        self.assertGreaterEqual(len(self.pack.cards), 30)
        # 每张新卡的 L1/L2/L3 都必须非空且逐级加长（防剧透梯度）
        for cid in ("card_f2_command_tree", "card_trade_spread_formula", "card_loyalty_daily_decomp"):
            hints = card_map[cid].hints
            self.assertTrue(hints.direction.strip() and hints.approach.strip() and hints.walkthrough.strip())
            self.assertLessEqual(len(hints.direction), len(hints.walkthrough))

    def test_voice_context_preserves_extensions_and_currency_names(self) -> None:
        # P1：四大扩展字段经适配器转换后必须被语音上下文摘要保留；
        # F1 问「我还有多少钱」必须命中 currency_names 输出中文币种名
        from types import SimpleNamespace

        from core.guide_agent import LlmGuideAgent, _summarize_voice_extensions
        from core.interfaces import GuideRequest
        from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
        from core.screen_capture import ScreenCaptureService
        from games.bannerlord2.adapter import Bannerlord2Adapter

        adapter = Bannerlord2Adapter()
        campaign_frame = adapter.transform(_load_fixture("sample_campaign.json"))
        battle_frame = adapter.transform(_load_fixture("sample_battle.json"))

        camp_summary = _summarize_voice_extensions(campaign_frame.extensions)
        self.assertIn("trade_tip", camp_summary)
        self.assertIn("fief_alert", camp_summary)
        battle_summary = _summarize_voice_extensions(battle_frame.extensions)
        self.assertIn("battle_summary", battle_summary)
        # 围城态扩展（浅字典契约）同样必须被保留
        self.assertIn(
            "siege_state",
            _summarize_voice_extensions({"siege_state": {"breaches": 0, "defenders": 220}}),
        )

        agent = LlmGuideAgent(
            self.engine,
            OpenAICompatibleLlmClient(LlmConfig(api_key=None)),
            ScreenCaptureService(),
        )
        local_reply = agent._voice_local(
            GuideRequest(game_id="bannerlord2", question="我还有多少钱", voice=True),
            campaign_frame,
        )
        self.assertIsNotNone(local_reply)
        _, answer = local_reply
        self.assertIn("第纳尔", answer)
        self.assertIn("影响力", answer)

    def test_synthetic_zone_names_zh(self) -> None:
        # P1-6：合成区域必须带中文名，远离城镇时 HUD 不露英文 ID
        zone_names = self.pack.config.zone_names
        self.assertEqual(zone_names.get("calradia_map"), "卡拉迪亚大地图")
        self.assertEqual(zone_names.get("battle_zone"), "战场")
        self.assertEqual(zone_names.get("siege_zone"), "围城营地")

    def test_fixture_invented_ids_removed(self) -> None:
        # 红线：夹具自造任务 ID 严禁残留于正式知识库与骨架目录（更严禁标 verified）
        story_path = REPO_ROOT / "games" / "bannerlord2" / "knowledge" / "story_graph.json"
        story_content = story_path.read_text(encoding="utf-8")
        self.assertNotIn("become_mercenary", story_content)
        self.assertNotIn("kingdom_defense_war", story_content)
        importer = (REPO_ROOT / "games" / "bannerlord2" / "tools" / "import_skeleton.py").read_text(encoding="utf-8")
        self.assertNotIn('"become_mercenary"', importer)
        self.assertNotIn('"kingdom_defense_war"', importer)
        self.assertNotIn('"travel_to_village_tutorial_quest", "前往村庄（教程）", "verified_by_discovery"', importer.replace(" ", ""))

    def test_native_main_story_ids_hit_nodes(self) -> None:
        # 剧情模式大地图命中：已回填的原生主线 QuestBase.StringId 在章节一致时必须命中 story 节点
        cases = [
            ("travel_to_village_tutorial_quest", "bl2_ch1_start", 1),
            ("talk_to_the_headman_tutorial_quest", "bl2_ch1_start", 1),
            ("purchase_grain_tutorial_quest", "bl2_ch1_start", 1),
            ("recruit_troops_tutorial_quest", "bl2_ch1_start", 1),
            ("find_hideout_tutorial_quest", "bl2_ch1_start", 1),
            ("rebuild_player_clan_storymode_quest", "bl2_ch1_start", 1),
            ("assemble_the_banner_story_mode_quest", "bl2_ch5_dragon_banner", 5),
            ("istiana_banner_piece_quest", "bl2_ch5_dragon_banner", 5),
            ("support_kingdom_quest", "bl2_ch5_dragon_banner", 5),
            ("destroy_raiders_conspiracy_quest", "bl2_ch5_conspiracy", 5),
            ("defeat_the_conspiracy_quest", "bl2_ch5_conspiracy", 5),
            ("assemble_empire_quest", "bl2_ch6_unify", 6),
        ]
        for objective_id, expected_node, chapter in cases:
            raw = _load_fixture("sample_campaign.json")
            raw["quest"]["current_id"] = objective_id
            raw["quest"]["current_text"] = "主线任务"
            raw["main_story_id"] = None
            raw["main_story_text"] = None
            raw["campaign"]["campaign_stage"] = chapter
            frame = Bannerlord2Adapter().transform(raw)
            ctx = self.engine.build_context(frame, query="", hint_level="direction", card_limit=10)
            self.assertIsNotNone(ctx["active_story_node"], f"{objective_id} 剧情模式未命中 story 节点")
            self.assertEqual(ctx["active_story_node"]["node_id"], expected_node)

    def test_no_skeleton_leaked_into_story_graph(self) -> None:
        story_path = REPO_ROOT / "games" / "bannerlord2" / "knowledge" / "story_graph.json"
        content = story_path.read_text(encoding="utf-8")
        self.assertNotIn("skel_", content)
        self.assertNotIn("骨架待补全", content)
        for node in self.pack.story_nodes:
            self.assertNotEqual(node.hints.walkthrough, "TODO")

    def test_anti_spoiler_gating_chapter_1(self) -> None:
        raw = _load_fixture("sample_campaign.json")
        raw["campaign"]["clan_tier"] = 0
        raw["campaign"]["campaign_stage"] = 1
        frame = Bannerlord2Adapter().transform(raw)
        ctx = self.engine.build_context(frame, query="龙旗 阴谋 建国 攻城", hint_level="walkthrough", card_limit=10)
        for card in ctx["matched_cards"]:
            self.assertLessEqual(
                card["chapter"],
                1,
                f"第 1 阶段不得泄露高章卡片: {card['card_id']} (chapter={card['chapter']})",
            )
        node = ctx.get("active_story_node")
        if node is not None:
            self.assertLessEqual(node["chapter"], 1)

    def test_chapter_5_unlocks_conspiracy_content(self) -> None:
        raw = _load_fixture("sample_campaign.json")
        raw["campaign"]["clan_tier"] = 4
        raw["campaign"]["campaign_stage"] = 5
        raw["campaign"]["dragon_banner_delivered"] = True
        frame = Bannerlord2Adapter().transform(raw)
        self.assertEqual(frame.region.chapter, 5)
        ctx = self.engine.build_context(frame, query="阴谋值怎么控制", hint_level="direction", card_limit=10)
        matched_ids = {card["card_id"] for card in ctx["matched_cards"]}
        self.assertIn("card_conspiracy_control", matched_ids)

    def test_enemy_catalog_live_match(self) -> None:
        raw = _load_fixture("sample_battle.json")
        frame = Bannerlord2Adapter().transform(raw)
        ctx = self.engine.build_context(frame, query="", hint_level="approach", card_limit=10)
        matched_names = {entry["name"] for entry in ctx["matched_enemies"]}
        self.assertIn("库赛特可汗卫士", matched_names)
        self.assertIn("card_formation_anti_horse_archer", {c["card_id"] for c in ctx["matched_cards"]})

    def test_objective_node_and_zone_resolution(self) -> None:
        raw = _load_fixture("sample_campaign.json")
        frame = Bannerlord2Adapter().transform(raw)
        ctx = self.engine.build_context(frame, query="", hint_level="direction", card_limit=10)
        self.assertEqual(ctx["chapter"], 2)
        self.assertEqual(ctx["zone_id"], "calradia_map")
        # 合成区域中文名（P1-6）：远离城镇时不再露出英文 ID；帧内 zone_name 仍保留最近城镇名供 HUD
        self.assertEqual(ctx["zone_display_name"], "卡拉迪亚大地图")
        self.assertEqual(frame.region.zone_name, "厄庇克洛忒亚")

        # 第 1 阶段 + 合成阶段目标 → 命中 ch1 起始节点
        raw_ch1 = _load_fixture("sample_campaign.json")
        raw_ch1["campaign"]["clan_tier"] = 0
        raw_ch1["campaign"]["campaign_stage"] = 1
        raw_ch1["quest"]["current_id"] = None
        raw_ch1["quest"]["current_text"] = None
        raw_ch1["main_story_id"] = None
        raw_ch1["main_story_text"] = None
        frame_ch1 = Bannerlord2Adapter().transform(raw_ch1)
        self.assertEqual(frame_ch1.objective.current_id, "stage_1_rebuild")
        ctx_ch1 = self.engine.build_context(frame_ch1, query="", hint_level="direction", card_limit=10)
        self.assertIsNotNone(ctx_ch1["active_story_node"])
        self.assertEqual(ctx_ch1["active_story_node"]["node_id"], "bl2_ch1_start")
        self.assertEqual(ctx_ch1["active_story_node"]["chapter"], 1)

    def test_synthetic_objective_ids_per_mode(self) -> None:
        # 沙盒/无主线任务时，adapter 按模式合成确定性目标 ID（评审 B3 修复）
        base = _load_fixture("sample_campaign.json")
        base["quest"] = {"current_id": None, "current_text": None, "sub_objectives": []}
        base["main_story_id"] = None
        base["main_story_text"] = None
        frame = Bannerlord2Adapter().transform(base)
        self.assertEqual(frame.objective.current_id, "stage_2_economy")

        raw_battle = _load_fixture("sample_battle.json")
        raw_battle["quest"] = {"current_id": None, "current_text": None, "sub_objectives": []}
        raw_battle["main_story_id"] = None
        raw_battle["main_story_text"] = None
        frame_battle = Bannerlord2Adapter().transform(raw_battle)
        self.assertEqual(frame_battle.objective.current_id, "battle_active")

        raw_siege = _load_fixture("sample_campaign.json")
        raw_siege["mode"] = "siege"
        raw_siege["quest"] = {"current_id": None, "current_text": None, "sub_objectives": []}
        raw_siege["main_story_id"] = None
        raw_siege["main_story_text"] = None
        frame_siege = Bannerlord2Adapter().transform(raw_siege)
        self.assertEqual(frame_siege.objective.current_id, "siege_active")
        # 大地图围城不是战斗：in_combat=False、z 强制 0
        self.assertFalse(frame_siege.session.in_combat)
        self.assertEqual(frame_siege.pose.position.z, 0.0)

    def test_synthetic_ids_hit_story_nodes(self) -> None:
        # 合成 ID 必须在 story_graph 中有稳定节点命中（0ms L1 永不落空）
        cases = [
            ("stage_2_economy", "bl2_ch2_economy", "sample_campaign.json", "campaign_map"),
            ("battle_active", "bl2_battle_tactics", "sample_battle.json", "battle"),
            ("siege_active", "bl2_siege_active", "sample_campaign.json", "siege"),
        ]
        for objective_id, expected_node, fixture_name, mode in cases:
            raw = _load_fixture(fixture_name)
            raw["quest"] = {"current_id": objective_id, "current_text": "测试", "sub_objectives": []}
            raw["main_story_id"] = None
            raw["main_story_text"] = None
            raw["mode"] = mode
            frame = Bannerlord2Adapter().transform(raw)
            ctx = self.engine.build_context(frame, query="", hint_level="direction", card_limit=10)
            self.assertIsNotNone(ctx["active_story_node"], f"{objective_id} 未命中 story 节点")
            self.assertEqual(ctx["active_story_node"]["node_id"], expected_node)

    def test_standard_frame_passthrough(self) -> None:
        # Way A 直推帧（schema_version 1.0）喂给 adapter 时透传校验，绝不按旧快照误映射（评审 A3 修复）
        raw = _load_fixture("sample_campaign.json")
        frame = Bannerlord2Adapter().transform(raw)
        frame_dict = frame.model_dump(mode="json")
        passthrough = Bannerlord2Adapter().transform(frame_dict)
        self.assertEqual(passthrough.schema_version, "1.0")
        self.assertEqual(passthrough.region.zone_id, "calradia_map")
        self.assertEqual(passthrough.objective.current_id, "rebuild_player_clan_storymode_quest")
        self.assertEqual(passthrough.economy.currencies["denars"], 45680.0)
        self.assertEqual(len(passthrough.entities.nearby_interactables), 3)

    def test_map_pois_no_longer_filtered_out(self) -> None:
        # 全图 POI 统一 zone_id=calradia_map 后，大地图帧不再只剩脚下 0m 的主城（评审 B1 修复）
        raw = _load_fixture("sample_campaign.json")
        frame = Bannerlord2Adapter().transform(raw)
        ctx = self.engine.build_context(frame, query="", hint_level="direction", card_limit=10)
        poi_match = ctx["poi_match"]
        self.assertEqual(poi_match["zone_id"], "calradia_map")
        self.assertGreaterEqual(len(poi_match["nearby_pois"]), 2)

    def test_poi_categories_contract(self) -> None:
        categories: dict[str, int] = {}
        for poi in self.pack.pois:
            categories[poi.category] = categories.get(poi.category, 0) + 1
            self.assertEqual(poi.zone_id, "calradia_map", f"{poi.poi_id} 未挂统一地图区域")
        self.assertGreaterEqual(categories.get("recruit_village", 0), 100)
        self.assertGreaterEqual(categories.get("castle", 0), 60)
        self.assertGreaterEqual(categories.get("hideout", 0), 50)
        self.assertNotIn("castle_village", {p.zone_id for p in self.pack.pois})

    def test_describe_telemetry_source_v1_frame(self) -> None:
        # launch_live_guide 对 C# 标准 v1.0 落盘帧应正确识别（评审 A3 修复）
        tmp_dir = _fresh_dir("describe_v1")
        try:
            source = tmp_dir / "telemetry_state.json"
            source.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "game_id": "bannerlord2",
                        "timestamp": "2026-12-12T06:00:00Z",
                        "session": {"mode": "campaign_map"},
                        "pose": {"position": {"x": 1.0, "y": 2.0, "z": 0.0}},
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            text = _describe_telemetry_source(source)
            self.assertIn("已就绪", text)
            self.assertIn("campaign_map", text)
        finally:
            _rm_dir(tmp_dir)


class TestBannerlord2SkeletonImport(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = _fresh_dir("skeleton")
        root = cls._tmp_dir
        sandbox = root / "Modules" / "SandBox" / "ModuleData"
        sandbox_core = root / "Modules" / "SandBoxCore" / "ModuleData"
        native = root / "Modules" / "Native" / "ModuleData"
        (sandbox / "Languages" / "CNs").mkdir(parents=True)
        (sandbox_core / "Languages" / "CNs").mkdir(parents=True)
        (sandbox_core / "items").mkdir(parents=True)
        (native / "Languages" / "CNs").mkdir(parents=True)

        (sandbox / "settlements.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<Settlements>
  <Settlement id="town_T1" name="{=Settlements.Settlement.name.town_T1}Testopolis" posX="100.5" posY="200.25" culture="Culture.empire">
    <Components><Town id="town_comp_T1" is_castle="false" /></Components>
  </Settlement>
  <Settlement id="village_T1_1" name="{=Settlements.Settlement.name.village_T1_1}Testville" posX="101" posY="201" culture="Culture.empire">
    <Components><Village id="village_comp_T1_1" village_type="VillageType.iron_mine" bound="Settlement.town_T1" /></Components>
  </Settlement>
  <Settlement id="castle_T1" name="{=Settlements.Settlement.name.castle_T1}Testfort" posX="99" posY="199" culture="Culture.sturgia">
    <Components><Town id="castle_comp_T1" is_castle="true" /></Components>
  </Settlement>
  <Settlement id="castle_village_T1_1" name="{=Settlements.Settlement.name.castle_village_T1_1}TestNobleVillage" posX="98" posY="200" culture="Culture.empire">
    <Components><Village id="cv_comp_T1_1" village_type="VillageType.wheat_farm" bound="Settlement.castle_T1" /></Components>
  </Settlement>
</Settlements>
""",
            encoding="utf-8",
        )
        (native / "Languages" / "CNs" / "std_common_strings_xml-zho-CN.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<base><strings>
<string id="Settlements.Settlement.name.town_T1" text="测试城"/>
<string id="Settlements.Settlement.name.village_T1_1" text="测试村"/>
<string id="Settlements.Settlement.name.castle_T1" text="测试堡"/>
<string id="Settlements.Settlement.name.castle_village_T1_1" text="测试贵族村"/>
</strings></base>
""",
            encoding="utf-8",
        )
        (sandbox_core / "spcultures.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<SPCultures>
  <Culture id="empire" name="{=empirefaction}Empire" elite_basic_troop="NPCCharacter.imperial_vigla_recruit"/>
  <Culture id="sturgia" name="{=sturgiafaction}Sturgia"/>
</SPCultures>
""",
            encoding="utf-8",
        )
        (sandbox_core / "Languages" / "CNs" / "std_spcultures_xml-zho-CN.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<base><strings>
<string id="empirefaction" text="帝国"/>
<string id="sturgiafaction" text="斯特吉亚"/>
</strings></base>
""",
            encoding="utf-8",
        )
        (sandbox_core / "spnpccharacters.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<NPCCharacters>
  <NPCCharacter id="test_elite_archer" default_group="Ranged" level="31" name="{=h1}Test Elite Archer"/>
  <NPCCharacter id="test_recruit" default_group="Infantry" level="5" name="{=h2}Test Recruit"/>
</NPCCharacters>
""",
            encoding="utf-8",
        )
        (sandbox_core / "Languages" / "CNs" / "std_spnpccharacters_xml-zho-CN.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<base><strings>
<string id="h1" text="测试精英弓手"/>
<string id="h2" text="测试新兵"/>
</strings></base>
""",
            encoding="utf-8",
        )
        (sandbox / "bandits.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<NPCCharacters>
  <NPCCharacter id="test_bandit_chief" occupation="Bandit" default_group="Infantry" level="20" name="{=b1}Test Bandit Chief"/>
</NPCCharacters>
""",
            encoding="utf-8",
        )
        (sandbox / "Languages" / "CNs" / "std_bandits_xml-zho-CN.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<base><strings>
<string id="b1" text="测试强盗头目"/>
</strings></base>
""",
            encoding="utf-8",
        )
        (sandbox_core / "items" / "horses_and_others.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<Items>
  <Item id="test_grain" name="{=i1}Test Grain" Type="Goods"/>
  <Item id="test_horse" name="{=i2}Test Horse" Type="Horse"/>
</Items>
""",
            encoding="utf-8",
        )
        (sandbox_core / "Languages" / "CNs" / "std_spitems_xml-zho-CN.xml").write_text(
            """<?xml version="1.0" encoding="utf-8"?>
<base><strings>
<string id="i1" text="测试谷物"/>
<string id="i2" text="测试战马"/>
</strings></base>
""",
            encoding="utf-8",
        )
        cls.fake_game_dir = root

    @classmethod
    def tearDownClass(cls) -> None:
        _rm_dir(cls._tmp_dir)

    def test_parse_settlements_and_cn(self) -> None:
        cn = load_cn_dict([self.fake_game_dir / "Modules" / "Native" / "ModuleData" / "Languages" / "CNs" / "std_common_strings_xml-zho-CN.xml"])
        settlements = parse_settlements(
            self.fake_game_dir / "Modules" / "SandBox" / "ModuleData" / "settlements.xml",
            cn,
        )
        self.assertEqual(len(settlements), 4)
        by_id = {s["id"]: s for s in settlements}
        self.assertEqual(by_id["town_T1"]["name"], "测试城")
        self.assertEqual(by_id["town_T1"]["kind"], "town")
        self.assertEqual(by_id["castle_T1"]["kind"], "castle")
        self.assertEqual(by_id["village_T1_1"]["bound_town"], "town_T1")
        # 城堡绑定村必须归为贵族兵征募村（评审 B2 修复）
        self.assertEqual(by_id["castle_village_T1_1"]["kind"], "recruit_village")
        self.assertEqual(by_id["castle_village_T1_1"]["bound_town"], "castle_T1")
        self.assertEqual(by_id["town_T1"]["pos_x"], 100.5)
        self.assertEqual(resolve_name("{=missing_tag}Fallback Name", cn), "Fallback Name")
        self.assertEqual(resolve_name("{=!}Plain Name", cn), "Plain Name")

    def test_build_skeleton_input_end_to_end(self) -> None:
        skel = build_bannerlord_skeleton_input(self.fake_game_dir)
        self.assertEqual(skel.game_id, "bannerlord2")
        self.assertEqual(len(skel.zones), 4)
        self.assertEqual(len(skel.pois), 4)
        zone_names = {z.zone_id: z.display_name for z in skel.zones}
        self.assertEqual(zone_names["town_T1"], "测试城")
        enemy_ids = {str(e.kind_id) for e in skel.enemies}
        self.assertIn("test_elite_archer", enemy_ids)
        self.assertIn("test_bandit_chief", enemy_ids)
        self.assertNotIn("test_recruit", enemy_ids)
        item_ids = {str(i.item_id) for i in skel.items}
        self.assertIn("test_grain", item_ids)
        self.assertIn("test_horse", item_ids)
        poi = next(p for p in skel.pois if p.poi_id == "settlement_town_T1")
        self.assertEqual(poi.position.z, 0.0)
        self.assertEqual(poi.category, "town")
        self.assertEqual(poi.zone_id, MAP_ZONE_ID)
        noble = next(p for p in skel.pois if p.poi_id == "settlement_castle_village_T1_1")
        self.assertEqual(noble.category, "recruit_village")
        self.assertIn("小麦农场", noble.summary or "")
        self.assertIn("测试堡", noble.summary or "")
        self.assertNotIn("castle_T1", noble.summary or "")

    def test_skeleton_outputs_and_apply_safe(self) -> None:
        skel = build_bannerlord_skeleton_input(self.fake_game_dir)
        result = build_knowledge_skeleton(skel, existing_pack=None)
        out_dir = _fresh_dir("skel_out")
        try:
            paths = write_skeleton_outputs(result, out_dir)
            self.assertTrue(paths["story_nodes_skeleton"].is_file())
            self.assertTrue(paths["catalog_index"].is_file())
            self.assertGreater(len(result["new_zone_names"]), 0)
            self.assertGreater(len(result["new_pois"]), 0)
        finally:
            _rm_dir(out_dir)
        # apply-safe 只写 zone_names 与 pois，绝不写 story_graph
        kb = _fresh_dir("skel_kb")
        try:
            (kb / "config.json").write_text(
                json.dumps({"game_id": "bannerlord2", "zone_names": {}}, ensure_ascii=False),
                encoding="utf-8",
            )
            (kb / "pois.json").write_text("[]", encoding="utf-8")
            (kb / "story_graph.json").write_text("[]", encoding="utf-8")
            applied = apply_safe_skeleton_to_pack(result, kb)
            self.assertEqual(applied["added_zone_names"], len(result["new_zone_names"]))
            self.assertEqual(applied["added_pois"], len(result["new_pois"]))
            self.assertEqual((kb / "story_graph.json").read_text(encoding="utf-8"), "[]")
        finally:
            _rm_dir(kb)


class TestBannerlord2ServerEndToEnd(AioHTTPTestCase):
    async def get_application(self):
        self._fake_llm = _FakeLlmClient(
            [
                {
                    "direction": {"title": "扩大部队", "body": "前往附近村庄招兵并完成剿匪任务。", "source_ref": None},
                    "approach": {"title": "经济起飞", "body": "攒钱买工坊，受雇当雇佣兵。", "source_ref": None},
                    "walkthrough": {"title": "分步路线", "body": "1. 招兵。\n2. 剿匪。\n3. 买工坊。", "source_ref": "3DM"},
                    "missables": [],
                },
                {
                    "title": "打铁赚钱",
                    "body": "进城铁匠铺熔炼武器并接高收益订单。",
                    "direction_deg": None,
                    "need_screen": False,
                },
            ]
        )
        self._fake_cap = _FakeScreenCapture()
        self._agent = LlmGuideAgent(
            FileKnowledgeEngine(),
            self._fake_llm,
            self._fake_cap,
        )
        return create_app(guide_agent=self._agent, screen_capture=self._fake_cap)

    async def test_telemetry_to_guide_chain(self) -> None:
        raw = _load_fixture("sample_campaign.json")
        frame_dict = Bannerlord2Adapter().transform(raw).model_dump(mode="json")

        post_resp = await self.client.post("/api/v1/telemetry", json=frame_dict)
        self.assertEqual(post_resp.status, 200)
        post_data = await post_resp.json()
        self.assertTrue(post_data["ok"])

        state_resp = await self.client.get("/api/v1/state/bannerlord2")
        self.assertEqual(state_resp.status, 200)
        state_data = await state_resp.json()
        self.assertEqual(state_data["region"]["chapter"], 2)
        self.assertEqual(state_data["region"]["zone_name"], "厄庇克洛忒亚")

        progressive_resp = await self.client.post(
            "/api/v1/guide/progressive",
            json={
                "game_id": "bannerlord2",
                "question": "接下来怎么发展？",
                "screen_mode": "never",
            },
        )
        self.assertEqual(progressive_resp.status, 200)
        bundle = await progressive_resp.json()
        self.assertIn("direction", bundle["tiers"])
        self.assertIn("approach", bundle["tiers"])
        self.assertIn("walkthrough", bundle["tiers"])
        self.assertEqual(bundle["tiers"]["direction"]["hud_hint"]["title"], "扩大部队")

        ask_resp = await self.client.post(
            "/api/v1/guide/ask",
            json={
                "game_id": "bannerlord2",
                "question": "怎么快速赚钱？",
                "hint_level": "approach",
                "screen_mode": "never",
                "push_to_hud": True,
            },
        )
        self.assertEqual(ask_resp.status, 200)
        ask_body = await ask_resp.json()
        self.assertEqual(ask_body["hud_hint"]["title"], "打铁赚钱")
        self.assertEqual(ask_body["hud_hint"]["hint_level"], "approach")

    async def test_battle_frame_and_enemy_tactics(self) -> None:
        raw = _load_fixture("sample_battle.json")
        frame_dict = Bannerlord2Adapter().transform(raw).model_dump(mode="json")
        post_resp = await self.client.post("/api/v1/telemetry", json=frame_dict)
        self.assertEqual(post_resp.status, 200)

        state_resp = await self.client.get("/api/v1/state/bannerlord2")
        state_data = await state_resp.json()
        self.assertEqual(state_data["session"]["mode"], "battle")
        self.assertTrue(state_data["capabilities"]["vitals"])
        self.assertEqual(len(state_data["entities"]["nearby_hostiles"]), 3)


if __name__ == "__main__":
    unittest.main()
