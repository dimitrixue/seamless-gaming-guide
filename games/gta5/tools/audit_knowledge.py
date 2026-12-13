"""Run the team pack checks against the published GTA V knowledge files."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from core.guide_ingestor import validate_progressive_diversity
from core.knowledge import FileKnowledgeEngine
from games.gta5.rag_retriever import ASSASSINATION_KEYS


KNOWLEDGE_DIR = Path(__file__).resolve().parents[1] / "knowledge"
_RELATIVE_DIRECTION = re.compile(
    r"左转|右转|左手边|右手边|左前方|右前方|正前方|左后方|右后方|正后方|(?<!脱)身后|贴[左右]墙"
)


def audit_pack(folder: Path = KNOWLEDGE_DIR) -> dict:
    files = {name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
             for name in ("config", "story_graph", "cards", "pois", "enemies")}
    FileKnowledgeEngine(games_dir=folder.parents[1]).load_pack(folder.parent.name)

    issues = {}
    conflicts = []
    bindings = defaultdict(list)
    for kind, field in (("story_graph", "node_id"), ("cards", "card_id")):
        items = files[kind]
        conflicts.extend(f"Duplicate {kind} ID: {key}" for key, count in Counter(item[field] for item in items).items() if count > 1)
        for item in items:
            flags = validate_progressive_diversity(item["title"], item["hints"], is_story_node=kind == "story_graph")
            if _RELATIVE_DIRECTION.search(" ".join(item["hints"].values())):
                flags.append("player_relative_direction")
            if not item.get("source_ref"):
                flags.append("missing_source")
            if flags:
                issues[item[field]] = flags
            if kind == "story_graph":
                for objective in item["objective_ids"]:
                    bindings[(item["chapter"], str(objective))].append(item)

    story = json.loads((folder / "story_knowledge.json").read_text(encoding="utf-8"))
    tickers = set()
    for key in ASSASSINATION_KEYS:
        mission = story["missions"][key]
        guide = mission.get("stock_guide", [])
        codes = {word for word in mission.get("stock_keywords", []) if word.isupper()}
        actions = " ".join(row["action"] for row in guide)
        if ([row["timing"] for row in guide] != ["任务前", "任务后"] or not codes
                or tickers & codes or not all(code in actions for code in codes)
                or not mission.get("stock_sources")):
            issues[key] = ["invalid_stock_guide"]
        tickers.update(codes)
    if len(tickers) != 8:
        conflicts.append("Expected eight stock tickers")

    scraps = [item for item in files["pois"] if item["category"] == "letter_scrap"]
    for point in scraps:
        note = point.get("summary", "")
        if not note or _RELATIVE_DIRECTION.search(note):
            issues[point["poi_id"]] = ["missing_or_relative_location"]
    for guide in ("vandal", "gtamaster"):
        numbers = {point.get("guide_numbers", {}).get(guide) for point in scraps}
        if len(scraps) != 50 or numbers != set(range(1, 51)):
            conflicts.append(f"Invalid letter scrap cross-reference: {guide}")

    for (chapter, objective), candidates in bindings.items():
        for index, item in enumerate(candidates):
            for other in candidates[:index]:
                a, b = set(item.get("preferred_zone_ids") or []), set(other.get("preferred_zone_ids") or [])
                g1, g2 = set(item.get("allowed_zone_groups") or []), set(other.get("allowed_zone_groups") or [])
                if (a and b and a.isdisjoint(b)) or (g1 and g2 and g1.isdisjoint(g2)):
                    continue
                conflicts.append(f"Chapter {chapter}, objective {objective}: {item['node_id']} and {other['node_id']}")

    return {
        "story_nodes": len(files["story_graph"]), "cards": len(files["cards"]),
        "stock_tickers": sorted(tickers), "letter_scrap_locations": len(scraps),
        "pois": len(files["pois"]), "enemies": len(files["enemies"]),
        "hint_issues": issues, "conflicting_bindings": conflicts,
    }


def main() -> int:
    report = audit_pack()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(bool(report["hint_issues"] or report["conflicting_bindings"]))


if __name__ == "__main__":
    raise SystemExit(main())
