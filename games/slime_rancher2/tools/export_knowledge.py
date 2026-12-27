"""Export the reviewed SR2 catalog into the shared knowledge schema; no web dump."""
from __future__ import annotations

import json
from pathlib import Path

from games.slime_rancher2.regions import REGIONAL_STAGE

GAME = Path(__file__).resolve().parents[1]


def export(destination: Path | None = None) -> None:
    destination = destination or GAME / "knowledge"
    destination.mkdir(parents=True, exist_ok=True)
    regions = json.loads((GAME / "map_catalog.json").read_text(encoding="utf-8"))["regions"]
    guides = json.loads((GAME / "guide.json").read_text(encoding="utf-8"))
    pods = json.loads((GAME / "treasure_pods.json").read_text(encoding="utf-8"))
    cards = []
    for entry in guides:
        zones = entry.get("regions", [])
        cards.append({
            "card_id": entry["id"], "card_type": entry["type"], "title": entry["name"],
            "chapter": min([REGIONAL_STAGE[zone] for zone in zones] or [1]), "zone_ids": zones,
            "tags": [entry["name"], *entry.get("aliases", [])], "hints": entry["hints"],
            "source_ref": "; ".join(source["url"] for source in entry.get("sources", [])) or "玩家反馈，机关效果待确认",
            "verification": entry.get("verification"),
        })
    # Static geometry only contains native game positions, never image extrapolations.
    pois = [{
        "poi_id": pod["id"], "name": pod["name"], "category": "treasure_pod",
        "chapter": REGIONAL_STAGE[pod["region"]], "zone_id": pod["region"],
        "position": pod["world_position"], "live_entity_id": pod["game_id"], "require_live_state": True,
        "summary": "游戏原生藏宝球模型坐标；仅在遥测确认未开启时导航。", "trigger_radius": 5,
    } for pod in pods if pod.get("world_position") and pod.get("game_id")]
    config = {
        "game_id": "slime_rancher2", "currency_names": {"newbucks": "新币"}, "zone_names": {region["id"]: region["name"] for region in regions},
        "unknown_chapter_policy": "withhold",
        "collectible_kinds": ["treasure_pod", "gordo", "resource_node"],
        "collectible_kind_labels": {"treasure_pod": "藏宝球", "gordo": "戈多", "resource_node": "资源节点"},
        "supply_kinds": ["resource_node"], "priority_supply_kinds": [], "valuable_kinds": [],
        "progression_item_kinds": ["gordo", "portal", "puzzle"], "poi_coverage_kinds": ["treasure_pod"],
        "knowledge_stage_note": "chapter是当前区域已证明可到达的最低知识阶段，不是虚构的全局解锁进度；未知区域不推断阶段。",
    }
    sources = {"native": "仓库已有 treasure_pods.json 中具备游戏原生 ID 和三维位置的 46 个固定地标。",
               "community": "https://sr2interactivemap.com/ （来源点位目录；未打包网站图片、原始JS或无许可证的大型dump）",
               "guides": "各卡片 source_ref 保留 Wiki 来源，配方未核对部分继续标为待验证。"}
    # Hand-authored, zone-scoped entries are canonical. Never overwrite them with empty exports.
    existing_cards_path = GAME / "knowledge" / "cards.json"
    if existing_cards_path.is_file():
        core_ids = {c["card_id"] for c in cards}
        for row in json.loads(existing_cards_path.read_text(encoding="utf-8")):
            if isinstance(row, dict) and row.get("card_id") not in core_ids:
                cards.append(row)
    tables = {"config": config, "cards": cards, "pois": pois, "sources": sources}
    for name in ("story_graph", "enemies"):
        tables[name] = json.loads((GAME / "knowledge" / f"{name}.json").read_text(encoding="utf-8"))
    for name, value in tables.items():
        (destination / f"{name}.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )


if __name__ == "__main__":
    export()
