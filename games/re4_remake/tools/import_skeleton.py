from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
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
from games.re4_remake.adapter import _classify_re4_item_kind

DEFAULT_CATALOG_PATH = Path(r"E:\RE\RE4\reframework\data\re4_catalog.json")
DEFAULT_WARP_PATH = Path(r"E:\RE\RE4\reframework\data\warp.csv")

RE4_PURPOSE_PREFIX_TO_CHAPTER: dict[int, int] = {
    11: 1,
    12: 2,
    13: 3,
    21: 4,
    22: 5,
    23: 6,
    31: 7,
    32: 8,
    33: 9,
    41: 10,
    42: 11,
    43: 12,
    51: 13,
    52: 14,
    53: 15,
    54: 16,
}

# Full 16-chapter Chinese zone display names aligned with RE4 Remake official terminology
RE4_WARP_ZONE_NAMES_ZH: dict[str, str] = {
    "40501": "森林小道",
    "40510": "猎人小屋",
    "40530": "林间小路存档点",
    "40200": "村庄广场",
    "40201": "村庄东门通道",
    "40210": "村庄双层屋",
    "40211": "村庄东侧民宅",
    "40212": "村庄集会所",
    "40213": "村庄集会所存档屋",
    "43300": "农场",
    "43301": "农场山路",
    "43310": "农场风车谷仓",
    "43311": "农场小屋",
    "43400": "湖畔聚落",
    "43410": "湖畔聚落主屋与地下室",
    "44101": "村长宅邸外院",
    "44102": "村长宅邸山路",
    "44110": "村长宅邸",
    "44200": "废弃工厂",
    "44201": "废弃工厂徽章门通道",
    "44210": "废弃工厂更衣室",
    "44400": "溪谷",
    "44410": "山涧小路",
    "45200": "教堂墓地",
    "45300": "大湖西岸码头",
    "45301": "教堂后石桥",
    "45302": "采石场",
    "45400": "渔场",
    "45401": "教堂",
    "45410": "渔场燃料室",
    "45500": "采石场湖畔出口",
    "46100": "大湖",
    "46110": "大湖远端祭坛",
    "46111": "大湖壁画洞窟",
    "46200": "大湖近端祭坛",
    "46201": "大湖神龛",
    "46210": "采石场存档点与靶场",
    "47100": "村落山道",
    "47101": "村落山道营地",
    "47102": "村落山道木屋",
    "47200": "关隘检查站",
    "47210": "关隘检查站木屋",
    "47211": "关隘检查站后屋",
    "47300": "屠宰场山道",
    "47400": "屠宰场存档点",
    "47401": "通往城堡山路",
    "47410": "屠宰场",
    "50200": "城堡入口",
    "50201": "城堡礼拜堂",
    "50202": "礼拜堂通往城堡通道",
    "50300": "城堡大门",
    "50400": "觐见厅",
    "50401": "觐见厅上层",
    "50500": "城堡地牢入口",
    "50501": "地牢通往宝库通道",
    "50503": "城堡地牢",
    "50504": "城堡宝库",
    "50505": "宝库返回觐见厅通道",
    "50600": "水厅前存档点",
    "50601": "城堡水厅",
    "51100": "水厅出口通道",
    "51101": "水厅内廊",
    "51200": "城堡中庭外围",
    "51201": "城堡中庭",
    "51301": "中庭花园迷宫",
    "51403": "城堡酒窖",
    "51502": "装订室",
    "51503": "装订室后方解谜区",
    "51504": "城墙前存档点",
    "51600": "城堡城墙东段",
    "51610": "城堡城墙西段",
    "52101": "城堡大厅",
    "52202": "骑士厅",
    "52303": "画廊",
    "52401": "宴会厅",
    "53100": "图书馆前廊",
    "53102": "图书馆",
    "53202": "图书馆存档点",
    "53302": "陵墓",
    "54101": "大厅通往舞厅通道",
    "54102": "舞厅",
    "54300": "双瞎子前厅",
    "54400": "城堡深渊",
    "54402": "深渊存档点",
    "54404": "地下水道电梯",
    "54407": "地下水道发电机房",
    "55100": "矿洞存档点与靶场",
    "55103": "矿洞炸药区",
    "55200": "地下矿洞高炉",
    "55201": "高炉后存档点",
    "55202": "矿车轨道区",
    "55300": "蜂巢洞穴",
    "55302": "克劳萨蜂巢战区",
    "56100": "舞厅存档点",
    "56101": "钟楼",
    "56103": "钟楼顶层与存档点",
    "56104": "钟楼外侧平台",
    "56200": "拉蒙决战厅",
    "56300": "城堡码头",
    "60100": "孤岛码头",
    "60101": "孤岛码头存档点",
    "60103": "孤岛码头高台",
    "60110": "孤岛码头防线",
    "60200": "孤岛码头山道",
    "61100": "孤岛监控室",
    "61101": "设施一储藏室",
    "61107": "设施一存档点与靶场",
    "61200": "培育室",
    "61204": "孤岛系统控制室",
    "61401": "解剖室",
    "61500": "杂物间存档点",
    "61504": "设施一上层通道",
    "62100": "孤岛货站",
    "62201": "货站电梯底部",
    "63100": "设施二入口区",
    "63102": "设施二中段",
    "63106": "设施二走廊",
    "63108": "废料处理厂",
    "63109": "废料厂至货站存档点",
    "64100": "货站电梯顶部",
    "64101": "琥珀储藏室",
    "65100": "遗迹营地",
    "66100": "遗迹后存档点",
    "66102": "要塞入口",
    "66103": "堡垒大门防线",
    "66105": "悬崖遗迹",
    "67101": "标本室入口",
    "67102": "标本室主厅",
    "67103": "标本室存档点与靶场",
    "67104": "圣殿前防线",
    "68101": "孤岛圣殿",
    "68102": "圣殿通往实验室通道",
    "68105": "路易斯实验室",
    "68205": "圣殿二区存档点",
    "68300": "圣殿二区",
    "69100": "萨德勒最终决战区",
}

RE4_ZONE_DEFAULT_CHAPTER: dict[str, int] = {
    "40501": 1, "40510": 1, "40530": 1, "40200": 1, "40201": 1,
    "43300": 1, "43310": 1, "43301": 1, "43400": 1, "43410": 1,
    "44410": 2, "44210": 2, "44200": 2, "44400": 2, "44201": 2,
    "44101": 2, "44110": 2, "44102": 2,
    "40212": 3, "40213": 3, "45200": 3, "45401": 3, "45301": 3,
    "45302": 3, "46210": 3, "45500": 3, "45400": 3, "45410": 3,
    "46111": 4, "46201": 4, "46100": 4, "45300": 4, "46200": 4, "46110": 4,
    "43311": 5,
    "47100": 6, "47101": 6, "47102": 6, "47200": 6, "47210": 6, "47211": 6,
    "47300": 6, "47400": 6, "47410": 6, "47401": 6,
    "50200": 7, "50201": 7, "50202": 7, "50300": 7, "50400": 7, "50401": 7,
    "50500": 7, "50503": 7, "50501": 7, "50504": 7, "50505": 7, "50600": 7, "50601": 7,
    "51100": 8, "51101": 8, "51403": 8, "51502": 8, "51503": 8, "51504": 8,
    "51610": 8, "51600": 8,
    "51200": 9, "51201": 9, "51301": 9, "52101": 9, "52303": 9, "52202": 9,
    "52401": 9, "53100": 9, "53102": 9, "53202": 9, "53302": 9,
    "54101": 10, "54102": 10, "54300": 10, "54400": 10, "54402": 10, "54404": 10, "54407": 10,
    "55100": 11, "55103": 11, "55200": 11, "55201": 11, "55202": 11, "55300": 11, "55302": 11,
    "56100": 12, "56101": 12, "56103": 12, "56104": 12, "56200": 12, "56300": 12,
    "60100": 13, "60101": 13, "60110": 13, "60103": 13, "60200": 13, "61100": 13,
    "61101": 13, "61504": 13, "61500": 13, "61401": 13, "61204": 13, "61200": 13, "61107": 13,
    "62100": 14, "63100": 14, "63102": 14, "63106": 14, "63108": 14, "63109": 14,
    "62201": 14, "64100": 14, "64101": 14, "65100": 14,
    "66100": 15, "66102": 15, "66103": 15, "66105": 15, "67101": 15, "67102": 15,
    "67103": 15, "67104": 15,
    "68101": 16, "68102": 16, "68105": 16, "68300": 16, "68205": 16, "69100": 16,
}

_Z_LABEL_SPLIT_RE = re.compile(r"^([+-]?\d+(?:\.\d+)?)\s+(.+)$")
_UNSAFE_WARP_RE = re.compile(r"\(\s*don['’]t\s+use\s*\)", re.IGNORECASE)
_CHAP_MARKER_RE = re.compile(r"\bchap(?:ter)?\s*(\d+)\b", re.IGNORECASE)
_AREA_NUM_RE = re.compile(r"\b(?:area|objectiv(?:e)?)\s*(\d+)\b", re.IGNORECASE)


def _infer_re4_poi_category(raw_label: str) -> str:
    low = raw_label.lower()
    if "save point" in low:
        return "save_point"
    if "boost" in low:
        return "coop_action"
    if any(tok in low for tok in ("arena", "boss", "boos", "krauser ruins")):
        return "combat_arena"
    if "elevator" in low or "window access" in low:
        return "shortcut"
    if any(tok in low for tok in ("entrance", "door", "gate", "exit", "access")):
        return "gate"
    return "landmark"


def _build_re4_poi_name(zone_zh: str, clean_label: str) -> str:
    low = clean_label.lower()
    suffix_parts: list[str] = []
    if "shooting range" in low:
        suffix_parts.append("存档点与靶场")
    elif "save point" in low:
        suffix_parts.append("存档点")
    elif "ashley boost" in low or "boost area" in low:
        suffix_parts.append("艾什莉托举点")
    elif "boss" in low or "boos" in low:
        suffix_parts.append("Boss战区")
    elif "arena" in low or "fight" in low:
        suffix_parts.append("战区")
    elif "fuel room" in low:
        suffix_parts.append("燃料室")
    elif "locker room" in low:
        suffix_parts.append("更衣室")
    elif "basement" in low:
        suffix_parts.append("地下室")
    elif "chamber" in low:
        suffix_parts.append("厅室")
    elif "canon" in low or "cannon" in low:
        suffix_parts.append("加农炮台")
    elif "elevator" in low:
        if "top" in low:
            suffix_parts.append("电梯顶部")
        elif "bottom" in low:
            suffix_parts.append("电梯底部")
        else:
            suffix_parts.append("电梯")
    elif "upper" in low:
        suffix_parts.append("上层")
    elif "lower" in low:
        suffix_parts.append("下层")
    elif "exterior" in low:
        suffix_parts.append("外侧")
    elif "inside" in low or "main" in low:
        suffix_parts.append("主厅")
    elif "front door" in low:
        suffix_parts.append("正门")
    elif "entrance" in low:
        suffix_parts.append("入口")
    elif "exit" in low:
        suffix_parts.append("出口")
    elif "end" in low:
        suffix_parts.append("终点")

    area_match = _AREA_NUM_RE.search(clean_label)
    if area_match and not suffix_parts:
        suffix_parts.append(f"{area_match.group(1)}区")
    elif area_match and suffix_parts and suffix_parts[0] in ("战区",):
        suffix_parts[0] = f"战区{area_match.group(1)}"

    if not suffix_parts:
        return zone_zh
    suffix = " ".join(suffix_parts)
    if suffix in zone_zh:
        return zone_zh
    return f"{zone_zh}（{suffix}）"


def parse_re4_warp_csv(warp_path: Path) -> list[dict[str, Any]]:
    """Parse RE4 warp.csv with fault tolerance for missing commas and empty labels."""
    lines = warp_path.read_text(encoding="utf-8", errors="replace").splitlines()
    rows: list[dict[str, Any]] = []
    seq_chapter = 1

    for idx, raw_line in enumerate(lines, 1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        parts = [p.strip() for p in stripped.split(",")]
        if len(parts) < 4:
            continue
        stage_id = parts[0]
        if not stage_id.isdigit():
            continue

        try:
            x = float(parts[1])
            y = float(parts[2])
        except ValueError:
            continue

        z_str = parts[3]
        rest_label = ",".join(parts[4:]).strip() if len(parts) >= 5 else ""
        if not rest_label:
            m_split = _Z_LABEL_SPLIT_RE.match(z_str)
            if m_split:
                z_str = m_split.group(1)
                rest_label = m_split.group(2).strip()
        try:
            z = float(z_str)
        except ValueError:
            continue

        if not rest_label:
            continue

        unsafe_warp = bool(_UNSAFE_WARP_RE.search(rest_label))
        clean_label = _UNSAFE_WARP_RE.sub("", rest_label).strip()
        low = clean_label.lower()

        m_chap = _CHAP_MARKER_RE.search(clean_label)
        if m_chap:
            seq_chapter = max(seq_chapter, int(m_chap.group(1)))
        elif "chapstarter" in low:
            seq_chapter = max(seq_chapter, 7)
        elif stage_id == "40212" and seq_chapter == 2:
            seq_chapter = 3
        elif stage_id == "46111" and seq_chapter == 3:
            seq_chapter = 4
        elif stage_id == "45401" and "church ashley boost" in low and seq_chapter == 4:
            seq_chapter = 5
        elif stage_id == "47100" and seq_chapter < 6:
            seq_chapter = 6
        elif stage_id == "51200" and seq_chapter == 8:
            seq_chapter = 9
        elif stage_id == "54101" and seq_chapter == 9:
            seq_chapter = 10
        elif stage_id == "55100" and seq_chapter == 10:
            seq_chapter = 11
        elif stage_id == "56100" and seq_chapter == 11:
            seq_chapter = 12
        elif stage_id == "60100" and seq_chapter == 12:
            seq_chapter = 13
        elif stage_id == "62100" and seq_chapter == 13:
            seq_chapter = 14
        elif stage_id == "66100" and seq_chapter == 14:
            seq_chapter = 15
        elif stage_id == "68101" and seq_chapter == 15:
            seq_chapter = 16

        if len(rows) == 0 and m_chap is None and stage_id in RE4_ZONE_DEFAULT_CHAPTER:
            chapter = RE4_ZONE_DEFAULT_CHAPTER[stage_id]
            seq_chapter = chapter
        elif stage_id in RE4_ZONE_DEFAULT_CHAPTER and RE4_ZONE_DEFAULT_CHAPTER[stage_id] > seq_chapter:
            chapter = RE4_ZONE_DEFAULT_CHAPTER[stage_id]
            seq_chapter = chapter
        else:
            chapter = seq_chapter

        rows.append(
            {
                "line_number": idx,
                "stage_id": stage_id,
                "x": round(x, 3),
                "y": round(y, 3),
                "z": round(z, 3),
                "raw_label": rest_label,
                "clean_label": clean_label,
                "chapter": chapter,
                "unsafe_warp": unsafe_warp,
            }
        )

    return rows


def build_re4_skeleton_input(catalog_path: Path, warp_path: Path) -> SkeletonInput:
    """Parse re4_catalog.json + warp.csv into a game-agnostic SkeletonInput."""
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    warp_rows = parse_re4_warp_csv(warp_path)

    chapter_zone_ids: dict[int, list[str]] = {}
    zones: list[SkeletonZone] = []
    seen_ch_zones: set[tuple[int, str]] = set()
    pois: list[SkeletonPoi] = []
    stage_seq: dict[tuple[int, str], int] = {}

    for row in warp_rows:
        ch = int(row["chapter"])
        sid = str(row["stage_id"])
        ch_zones = chapter_zone_ids.setdefault(ch, [])
        if sid not in ch_zones:
            ch_zones.append(sid)

        zh_name = RE4_WARP_ZONE_NAMES_ZH.get(sid, f"区域 {sid}")
        ch_zone_key = (ch, sid)
        if ch_zone_key not in seen_ch_zones:
            seen_ch_zones.add(ch_zone_key)
            zones.append(
                SkeletonZone(
                    zone_id=sid,
                    display_name=zh_name,
                    chapter=ch,
                    aliases=[row["clean_label"]],
                )
            )

        seq_key = (ch, sid)
        stage_seq[seq_key] = stage_seq.get(seq_key, 0) + 1
        seq_num = stage_seq[seq_key]
        category = _infer_re4_poi_category(row["clean_label"])
        poi_name = _build_re4_poi_name(zh_name, row["clean_label"])
        tags = ["unsafe_warp"] if row["unsafe_warp"] else []
        summary = f"{zh_name}（warp: {row['clean_label']}）"

        pois.append(
            SkeletonPoi(
                poi_id=f"warp_ch{ch:02d}_{sid}_{seq_num:02d}",
                name=poi_name,
                category=category,
                chapter=ch,
                zone_id=sid,
                position=Vec3(x=row["x"], y=row["y"], z=row["z"]),
                trigger_radius=8.0,
                summary=summary,
                tags=tags,
            )
        )

    objectives: list[SkeletonObjective] = []
    for p in catalog.get("purposes") or []:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        text = str(p.get("text") or "").strip()
        if not isinstance(pid, int) or pid <= 0 or not text:
            continue
        ch = RE4_PURPOSE_PREFIX_TO_CHAPTER.get(pid // 100)
        if ch is None:
            continue
        pref_zones = chapter_zone_ids.get(ch, [])
        objectives.append(
            SkeletonObjective(
                objective_id=pid,
                chapter=ch,
                title=text,
                preferred_zone_ids=list(pref_zones),
                source_ref=f"RE4 Catalog · {p.get('enum_name') or pid}",
            )
        )

    items: list[SkeletonCatalogItem] = []
    for it in catalog.get("items") or []:
        if not isinstance(it, dict):
            continue
        iid = it.get("id")
        iname = str(it.get("name") or "").strip()
        if iid is None or not iname:
            continue
        items.append(
            SkeletonCatalogItem(
                item_id=iid,
                name=iname,
                kind=_classify_re4_item_kind(iid),
                caption=it.get("caption"),
            )
        )

    enemies: list[SkeletonCatalogEnemy] = []
    for en in catalog.get("characters") or []:
        if not isinstance(en, dict):
            continue
        eid = en.get("id")
        ename = str(en.get("enum_name") or "").strip()
        if eid is not None and ename:
            enemies.append(SkeletonCatalogEnemy(kind_id=eid, kind_name=ename))

    quests: list[SkeletonCatalogQuest] = []
    for q in catalog.get("quests") or []:
        if not isinstance(q, dict):
            continue
        qid = q.get("id")
        if qid is None:
            continue
        quests.append(
            SkeletonCatalogQuest(
                quest_id=qid,
                enum_name=q.get("enum_name"),
                complete_hint=q.get("complete_hint"),
                clear_hint_pos_text=q.get("clear_hint_pos_text"),
            )
        )

    return SkeletonInput(
        game_id="re4_remake",
        zone_group_divisor=100,
        objectives=objectives,
        zones=zones,
        pois=pois,
        items=items,
        enemies=enemies,
        quests=quests,
    )


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[3]
    default_out = repo_root / "data" / "runtime" / "skeleton" / "re4_remake"

    parser = argparse.ArgumentParser(description="Build offline RE4 Remake 16-chapter skeleton from catalog & warp.csv")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG_PATH, help="Path to re4_catalog.json")
    parser.add_argument("--warp", type=Path, default=DEFAULT_WARP_PATH, help="Path to warp.csv")
    parser.add_argument("--out-dir", type=Path, default=default_out, help="Output directory for skeleton artifacts")
    parser.add_argument("--games-dir", type=Path, default=None, help="Override games root directory")
    parser.add_argument(
        "--apply-safe",
        action="store_true",
        help="Safely merge missing zone_names into config.json and new deduped POIs into pois.json",
    )
    args = parser.parse_args(argv)

    if not args.catalog.exists():
        print(f"[re4_skeleton] 未找到目录文件: {args.catalog}", flush=True)
        return 1
    if not args.warp.exists():
        print(f"[re4_skeleton] 未找到传送表: {args.warp}", flush=True)
        return 1

    engine = FileKnowledgeEngine(games_dir=args.games_dir)
    existing_pack = engine.load_pack("re4_remake")
    skel_input = build_re4_skeleton_input(args.catalog, args.warp)
    result = build_knowledge_skeleton(skel_input, existing_pack=existing_pack)
    paths = write_skeleton_outputs(result, args.out_dir)

    s = result["summary"]
    print(
        f"[re4_skeleton] chapters={s['chapters_covered']} objectives={s['catalog_objectives_total']} "
        f"(existing_nodes={s['existing_story_nodes']}, new_skeleton={s['skeleton_nodes_new']}) | "
        f"zones +{s['new_zone_names']}->{s['merged_zone_names']} | "
        f"pois +{s['new_pois']}->{s['merged_pois']}",
        flush=True,
    )
    for key, p in paths.items():
        print(f"[re4_skeleton] {key}={p}", flush=True)

    if args.apply_safe:
        knowledge_dir = (args.games_dir or (repo_root / "games")) / "re4_remake" / "knowledge"
        applied = apply_safe_skeleton_to_pack(result, knowledge_dir)
        print(
            f"[re4_skeleton] apply_safe complete: +{applied['added_zone_names']} zone_names -> config.json, "
            f"+{applied['added_pois']} pois -> pois.json (story_graph.json untouched)",
            flush=True,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
