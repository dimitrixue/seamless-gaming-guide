from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
from typing import Any

from core.knowledge import FileKnowledgeEngine
from core.models import Vec3
from core.skeleton import (
    SkeletonCatalogEnemy,
    SkeletonCatalogItem,
    SkeletonCatalogQuest,
    SkeletonInput,
    SkeletonObjective,
    SkeletonPoi,
    SkeletonZone,
    apply_safe_skeleton_to_pack,
    build_knowledge_skeleton,
    write_skeleton_outputs,
)

GAME_ID = "bannerlord2"

# ---------------------------------------------------------------------------
# 战役阶段（region.chapter 1~6）对应的目标 ID 目录：
#  - synthetic_stage_id：与 C# / adapter.py 合成的确定性阶段目标 ID 严格一致，
#    只进 catalog_index，story_graph.json 中对应节点由人工维护；
#  - verified_by_discovery：仅限已通过实机 data/runtime/discovery/bannerlord2.json
#    的真实游玩帧（数百帧、跨多小时）校验命中的真实任务 ID；
#  - native_string_id：真实存在于本机游戏二进制（PC@v1.3.4 StoryMode.dll，字节级
#    UTF-16 字面量核验）的原生主线 QuestBase.StringId，尚未经实机 discovery 帧回验，
#    不得标注 verified_by_discovery。
# 红线提醒：become_mercenary / kingdom_defense_war 曾是样例夹具自造 ID（discovery 中
# 仅 1 帧、时间戳与 fixtures 完全一致），且在本机 v1.3.4 全量游戏 DLL 字节扫描中
# 均不存在，已从目录彻底移除，严禁标注 verified_by_discovery。
# ---------------------------------------------------------------------------
STAGE_OBJECTIVES: dict[int, list[tuple[str, str, str]]] = {
    1: [
        ("stage_1_rebuild", "阶段目标：家族重建（合成）", "synthetic_stage_id"),
        ("travel_to_village_tutorial_quest", "前往村庄（教程）", "verified_by_discovery"),
        ("talk_to_the_headman_tutorial_quest", "与头人交谈（教程）", "verified_by_discovery"),
        ("purchase_grain_tutorial_quest", "购买谷物（教程）", "verified_by_discovery"),
        ("locate_and_rescue_traveler_tutorial_quest", "寻找并营救旅行者（教程）", "verified_by_discovery"),
        ("recruit_troops_tutorial_quest", "招募部队（教程）", "native_string_id"),
        ("find_hideout_tutorial_quest", "寻找藏身处（教程）", "verified_by_discovery"),
        ("encounter_raiders_quest", "遭遇掠袭者", "native_string_id"),
        ("rescue_family_quest", "营救家人", "native_string_id"),
        ("rebuild_player_clan_storymode_quest", "重建家族", "native_string_id"),
        ("talk_to_villagers_in_village_quest", "与村民交谈", "native_string_id"),
    ],
    2: [
        ("stage_2_economy", "阶段目标：雇佣兵与经济起飞（合成）", "synthetic_stage_id"),
    ],
    3: [
        ("stage_3_vassal", "阶段目标：效忠封臣与领地运营（合成）", "synthetic_stage_id"),
    ],
    4: [
        ("stage_4_kingdom", "阶段目标：自立建国与外交扩张（合成）", "synthetic_stage_id"),
    ],
    5: [
        ("stage_5_banner", "阶段目标：龙旗主线与阴谋决战（合成）", "synthetic_stage_id"),
        ("assemble_the_banner_story_mode_quest", "组装龙旗", "native_string_id"),
        ("istiana_banner_piece_quest", "伊思提安娜的龙旗碎片", "native_string_id"),
        ("meet_with_arzagos_story_mode_quest", "会见阿尔扎戈斯", "native_string_id"),
        ("meet_with_istiana_story_mode_quest", "会见伊思提安娜", "native_string_id"),
        ("support_kingdom_quest", "支持王国（帝国路线）", "native_string_id"),
        ("weaken_empire_quest", "削弱帝国（反帝国路线）", "native_string_id"),
        ("destroy_raiders_conspiracy_quest", "阴谋：清剿掠袭者", "native_string_id"),
        ("defeat_the_conspiracy_quest", "阴谋：决战", "native_string_id"),
    ],
    6: [
        ("stage_6_conquest", "阶段目标：攻城略地与统一卡拉迪亚（合成）", "synthetic_stage_id"),
        ("assemble_empire_quest", "统一帝国（帝国终局）", "native_string_id"),
    ],
}

# 村庄产出类型（village_type）官方简中标签，写入 POI summary 供跑商/工坊参谋使用
VILLAGE_TYPE_LABELS: dict[str, str] = {
    "wheat_farm": "小麦农场",
    "cattle_farm": "牧场",
    "clay_mine": "粘土矿",
    "date_farm": "椰枣园",
    "fisherman": "渔村",
    "flax_plant": "亚麻园",
    "iron_mine": "铁矿",
    "lumberjack": "伐木场",
    "olive_trees": "橄榄园",
    "salt_mine": "盐矿",
    "sheep_farm": "羊场",
    "silk_plant": "桑蚕园",
    "silver_mine": "银矿",
    "swine_farm": "猪场",
    "trapper": "猎人小屋",
    "vineyard": "葡萄园",
    "battanian_horse_ranch": "马场",
    "desert_horse_ranch": "马场",
    "europe_horse_ranch": "马场",
    "steppe_horse_ranch": "马场",
    "sturgian_horse_ranch": "马场",
    "vlandian_horse_ranch": "马场",
}

# 全图 POI 统一挂载的大地图区域 ID（与 C# / adapter.py 的 region.zone_id 严格一致）
MAP_ZONE_ID = "calradia_map"

_KIND_LABELS: dict[str, str] = {
    "town": "城镇",
    "castle": "城堡",
    "village": "村庄",
    "recruit_village": "贵族兵征募村",
    "hideout": "藏身处",
}

_NAME_TAG_RE = re.compile(r"\{=([^}]*)\}(.*)$", re.DOTALL)
# 无本地化的 {=!} 标记
_PLAIN_TAG_RE = re.compile(r"\{=!\}(.*)$", re.DOTALL)


def _extract_name_parts(raw_name: str) -> tuple[str | None, str]:
    """从 `name="{=tag}EnglishFallback"` 提取 (tag, fallback)。"""
    text = (raw_name or "").strip()
    plain = _PLAIN_TAG_RE.match(text)
    if plain:
        return None, plain.group(1).strip()
    match = _NAME_TAG_RE.match(text)
    if match:
        tag = match.group(1).strip()
        fallback = match.group(2).strip()
        return (tag or None), fallback
    return None, text


def parse_xml(path: Path) -> ET.Element:
    """按文件声明的编码解析 XML（骑砍 2 官方 XML 有 UTF-8 与 UTF-16 两种）。"""
    data = path.read_bytes()
    return ET.fromstring(data)


def load_cn_dict(paths: list[Path]) -> dict[str, str]:
    """合并多个 CNs 本地化文件为 {string_id: 简体中文} 字典。"""
    cn: dict[str, str] = {}
    for path in paths:
        if not path.is_file():
            continue
        try:
            root = parse_xml(path)
        except ET.ParseError:
            continue
        for node in root.iter():
            if node.tag != "string":
                continue
            sid = (node.get("id") or "").strip()
            text = (node.get("text") or "").strip()
            if sid and text and sid not in cn:
                cn[sid] = text
    return cn


def resolve_name(raw_name: str, cn: dict[str, str]) -> str:
    tag, fallback = _extract_name_parts(raw_name)
    if tag and tag in cn:
        return cn[tag]
    return fallback or (tag or "")


# ---------------------------------------------------------------------------
# settlements.xml
# ---------------------------------------------------------------------------

def parse_settlements(path: Path, cn: dict[str, str]) -> list[dict[str, Any]]:
    """提取全部城镇/城堡/村庄/藏身处：ID、官方中文名、文化、坐标、类型、绑定定居点。"""
    root = parse_xml(path)
    settlements: list[dict[str, Any]] = []
    for node in root.iter("Settlement"):
        sid = (node.get("id") or "").strip()
        if not sid:
            continue
        pos_x = float(node.get("posX") or 0.0)
        pos_y = float(node.get("posY") or 0.0)
        culture = (node.get("culture") or "").replace("Culture.", "")
        # 修复：castle_village_* 是城堡绑定村（刷新顶级贵族兵的征募点），
        # 不得归类为 "castle"（会与 config.collectible_kinds 失配，Alt+H 永远为 0）
        if sid.startswith("castle_village_"):
            kind = "recruit_village"
        elif sid.startswith("town_"):
            kind = "town"
        elif sid.startswith("castle_"):
            kind = "castle"
        elif sid.startswith("village_"):
            kind = "village"
        elif sid.startswith("hideout_"):
            kind = "hideout"
        else:
            continue
        name = resolve_name(node.get("name") or "", cn)
        bound_town = None
        village_type = None
        for comp in node.iter():
            if comp.tag == "Village":
                bound = (comp.get("bound") or "").replace("Settlement.", "")
                if bound:
                    bound_town = bound
                village_type = (comp.get("village_type") or "").replace("VillageType.", "")
                break
        settlements.append(
            {
                "id": sid,
                "name": name or sid,
                "culture": culture,
                "kind": kind,
                "pos_x": round(pos_x, 3),
                "pos_y": round(pos_y, 3),
                "bound_town": bound_town,
                "village_type": village_type,
            }
        )
    return settlements


# ---------------------------------------------------------------------------
# spcultures.xml
# ---------------------------------------------------------------------------

def parse_cultures(path: Path, cn: dict[str, str]) -> dict[str, dict[str, Any]]:
    """文化字典：id → {name(中文), elite_basic_troop(贵族兵线), basic_troop}。"""
    root = parse_xml(path)
    cultures: dict[str, dict[str, Any]] = {}
    for node in root.iter("Culture"):
        cid = (node.get("id") or "").strip()
        if not cid:
            continue
        cultures[cid] = {
            "name": resolve_name(node.get("name") or "", cn),
            "elite_basic_troop": (node.get("elite_basic_troop") or "").replace("NPCCharacter.", ""),
            "basic_troop": (node.get("basic_troop") or "").replace("NPCCharacter.", ""),
        }
    return cultures


# ---------------------------------------------------------------------------
# spnpccharacters.xml + bandits.xml
# ---------------------------------------------------------------------------

def parse_npc_characters(path: Path, cn: dict[str, str]) -> list[dict[str, Any]]:
    root = parse_xml(path)
    entries: list[dict[str, Any]] = []
    for node in root.iter("NPCCharacter"):
        cid = (node.get("id") or "").strip()
        if not cid:
            continue
        try:
            level = int(node.get("level") or "0")
        except ValueError:
            level = 0
        entries.append(
            {
                "id": cid,
                "name": resolve_name(node.get("name") or "", cn),
                "level": level,
                "default_group": (node.get("default_group") or "").strip(),
                "culture": (node.get("culture") or "").replace("Culture.", ""),
                "occupation": (node.get("occupation") or "").strip(),
            }
        )
    return entries


# ---------------------------------------------------------------------------
# SandBoxCore/items/*.xml（商品 / 战马）
# ---------------------------------------------------------------------------

def parse_items(paths: list[Path], cn: dict[str, str]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for path in paths:
        if not path.is_file():
            continue
        try:
            root = parse_xml(path)
        except ET.ParseError:
            continue
        for node in root.iter("Item"):
            iid = (node.get("id") or "").strip()
            item_type = (node.get("Type") or "").strip()
            if item_type not in ("Goods", "Horse", "Animal"):
                continue
            kind = {"Goods": "trade_good", "Horse": "mount", "Animal": "livestock"}[item_type]
            name = resolve_name(node.get("name") or "", cn)
            if not name:
                continue
            items.append({"id": iid, "name": name, "kind": kind})
    # 去重保序
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        unique.append(item)
    return unique


# ---------------------------------------------------------------------------
# 骨架组装
# ---------------------------------------------------------------------------

def build_bannerlord_skeleton_input(bannerlord_dir: Path) -> SkeletonInput:
    modules = bannerlord_dir / "Modules"
    sandbox = modules / "SandBox" / "ModuleData"
    sandbox_core = modules / "SandBoxCore" / "ModuleData"
    native = modules / "Native" / "ModuleData"

    cn_paths = [
        native / "Languages" / "CNs" / "std_common_strings_xml-zho-CN.xml",          # 定居点官方中文名
        sandbox / "Languages" / "CNs" / "std_settlements_xml-zho-CN.xml",            # 定居点介绍文本
        sandbox / "Languages" / "CNs" / "std_bandits_xml-zho-CN.xml",                # 强盗/掠夺者名
        sandbox_core / "Languages" / "CNs" / "std_spnpccharacters_xml-zho-CN.xml",   # 兵种名（哈希 id）
        sandbox_core / "Languages" / "CNs" / "std_spcultures_xml-zho-CN.xml",        # 文化名
        sandbox_core / "Languages" / "CNs" / "std_spitems_xml-zho-CN.xml",           # 物品名（哈希 id）
        sandbox / "Languages" / "CNs" / "std_TaleWorlds_CampaignSystem-zho-CN.xml",  # 战役系统杂项
        sandbox / "Languages" / "CNs" / "std_SandBox-zho-CN.xml",                    # SandBox 杂项
    ]
    cn = load_cn_dict(cn_paths)

    settlements_path = sandbox / "settlements.xml"
    cultures_path = sandbox_core / "spcultures.xml"
    npc_path = sandbox_core / "spnpccharacters.xml"
    bandits_path = sandbox / "bandits.xml"
    item_paths = sorted((sandbox_core / "items").glob("*.xml"))

    settlements = parse_settlements(settlements_path, cn) if settlements_path.is_file() else []
    cultures = parse_cultures(cultures_path, cn) if cultures_path.is_file() else {}
    npcs = parse_npc_characters(npc_path, cn) if npc_path.is_file() else []
    bandits = parse_npc_characters(bandits_path, cn) if bandits_path.is_file() else []
    items = parse_items(item_paths, cn)

    culture_names = {cid: info["name"] for cid, info in cultures.items()}
    name_by_id = {s["id"]: s["name"] for s in settlements}

    zones: list[SkeletonZone] = []
    pois: list[SkeletonPoi] = []
    for settlement in settlements:
        sid = settlement["id"]
        zones.append(
            SkeletonZone(
                zone_id=sid,
                display_name=settlement["name"],
                chapter=None,  # 沙盒大地图不分章
                aliases=[culture_names.get(settlement["culture"], settlement["culture"])],
            )
        )
        kind = settlement["kind"]
        kind_label = _KIND_LABELS.get(kind, "定居点")
        culture_label = culture_names.get(settlement["culture"], settlement["culture"])
        summary = f"{culture_label}{kind_label}"
        if settlement["village_type"]:
            vtype_label = VILLAGE_TYPE_LABELS.get(settlement["village_type"], settlement["village_type"])
            summary += f" · {vtype_label}"
        if settlement["bound_town"]:
            # 隶属关系必须写官方中文名，严禁泄露引擎内部英文 ID
            bound_name = name_by_id.get(settlement["bound_town"], settlement["bound_town"])
            summary += f"（隶属 {bound_name}）"
        tags = [culture_label] if culture_label else []
        if settlement["village_type"]:
            tags.append(VILLAGE_TYPE_LABELS.get(settlement["village_type"], settlement["village_type"]))
        pois.append(
            SkeletonPoi(
                poi_id=f"settlement_{sid}",
                name=settlement["name"],
                category=kind,
                chapter=None,
                # 全图 POI 统一挂 calradia_map：大地图帧 zone_id 同为 calradia_map，
                # 修复 match_pois 精确字符串匹配把周边 392 个定居点全滤掉的断链
                zone_id=MAP_ZONE_ID,
                position=Vec3(x=settlement["pos_x"], y=settlement["pos_y"], z=0.0),
                trigger_radius=6.0,
                summary=summary,
                tags=tags,
            )
        )

    # 顶级贵族兵种（level>=26 ≈ 5~6 阶）与藏身处首领（bandits.xml 的 chief/boss）
    elite_ids: set[str] = set()
    enemies: list[SkeletonCatalogEnemy] = []
    for entry in npcs:
        if entry["level"] >= 26 and entry["default_group"]:
            elite_ids.add(entry["id"])
            enemies.append(
                SkeletonCatalogEnemy(
                    kind_id=entry["id"],
                    kind_name=entry["name"] or entry["id"],
                )
            )
    for entry in bandits:
        if entry["occupation"] == "Bandit" and (
            entry["id"].endswith("_chief") or entry["id"].endswith("_boss")
        ):
            enemies.append(
                SkeletonCatalogEnemy(
                    kind_id=entry["id"],
                    kind_name=entry["name"] or entry["id"],
                )
            )
    # 去重
    seen_enemies: set[str] = set()
    unique_enemies: list[SkeletonCatalogEnemy] = []
    for enemy in enemies:
        if str(enemy.kind_id) in seen_enemies:
            continue
        seen_enemies.add(str(enemy.kind_id))
        unique_enemies.append(enemy)

    items_catalog = [
        SkeletonCatalogItem(item_id=item["id"], name=item["name"], kind=item["kind"])
        for item in items
    ]

    objectives: list[SkeletonObjective] = []
    for chapter in sorted(STAGE_OBJECTIVES):
        for objective_id, title, source_ref in STAGE_OBJECTIVES[chapter]:
            objectives.append(
                SkeletonObjective(
                    objective_id=objective_id,
                    chapter=chapter,
                    title=title,
                    preferred_zone_ids=[],
                    source_ref=source_ref,
                )
            )

    # 常见任务目录（类型级，供 catalog_index 参考，非正式节点）
    quests: list[SkeletonCatalogQuest] = [
        SkeletonCatalogQuest(quest_id="escort_merchant_caravan", enum_name="护送商队"),
        SkeletonCatalogQuest(quest_id="extortion_by_deserters", enum_name="清剿逃兵"),
        SkeletonCatalogQuest(quest_id="captured_by_raiders", enum_name="被掠袭者俘虏的家人"),
        SkeletonCatalogQuest(quest_id="destroy_raider_party", enum_name="击溃掠袭队"),
        SkeletonCatalogQuest(quest_id="landlord_needs_access", enum_name="地主要求通行"),
        SkeletonCatalogQuest(quest_id="village_needs_grain", enum_name="村庄缺粮"),
        SkeletonCatalogQuest(quest_id="gang_leader_needs_weapons", enum_name="帮派头目索要武器"),
    ]

    return SkeletonInput(
        game_id=GAME_ID,
        zone_group_divisor=None,
        objectives=objectives,
        zones=zones,
        pois=pois,
        items=items_catalog,
        enemies=unique_enemies,
        quests=quests,
    )


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[3]
    default_out = repo_root / "data" / "runtime" / "skeleton" / GAME_ID
    default_bannerlord = Path(r"D:\SteamLibrary\steamapps\common\Mount & Blade II Bannerlord")

    parser = argparse.ArgumentParser(
        description="离线解析骑砍2原生 XML 生成知识骨架（定居点/文化/兵种/物品，零实机跑图）"
    )
    parser.add_argument("--bannerlord-dir", type=Path, default=default_bannerlord, help="骑砍2安装目录")
    parser.add_argument("--out-dir", type=Path, default=default_out, help="骨架产物输出目录")
    parser.add_argument("--games-dir", type=Path, default=None, help="仓库 games 根目录覆盖")
    parser.add_argument(
        "--apply-safe",
        action="store_true",
        help="安全增量写入 knowledge/config.json（zone_names）与 knowledge/pois.json（新增去重 POI）",
    )
    args = parser.parse_args(argv)

    if not args.bannerlord_dir.is_dir():
        print(f"[bannerlord2_skeleton] 未找到骑砍2安装目录: {args.bannerlord_dir}", flush=True)
        return 1

    skel_input = build_bannerlord_skeleton_input(args.bannerlord_dir)
    if not skel_input.zones:
        print("[bannerlord2_skeleton] 未解析到任何定居点，请确认目录内存在 Modules/SandBox/ModuleData/settlements.xml", flush=True)
        return 1

    engine = FileKnowledgeEngine(games_dir=args.games_dir)
    existing_pack = None
    try:
        existing_pack = engine.load_pack(GAME_ID)
    except Exception:
        existing_pack = None

    result = build_knowledge_skeleton(skel_input, existing_pack=existing_pack)
    paths = write_skeleton_outputs(result, args.out_dir)

    s = result["summary"]
    print(
        f"[bannerlord2_skeleton] chapters={s['chapters_covered']} objectives={s['catalog_objectives_total']} "
        f"(existing_nodes={s['existing_story_nodes']}, new_skeleton={s['skeleton_nodes_new']}) | "
        f"zones +{s['new_zone_names']}->{s['merged_zone_names']} | "
        f"pois +{s['new_pois']}->{s['merged_pois']} | "
        f"items={s['catalog_items']} enemies={s['catalog_enemies']}",
        flush=True,
    )
    for key, p in paths.items():
        print(f"[bannerlord2_skeleton] {key}={p}", flush=True)

    if args.apply_safe:
        knowledge_dir = (args.games_dir or (repo_root / "games")) / GAME_ID / "knowledge"
        applied = apply_safe_skeleton_to_pack(result, knowledge_dir)
        print(
            f"[bannerlord2_skeleton] apply_safe complete: +{applied['added_zone_names']} zone_names -> config.json, "
            f"+{applied['added_pois']} pois -> pois.json (story_graph.json untouched)",
            flush=True,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
