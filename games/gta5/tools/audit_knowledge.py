"""Run the team pack checks against the published GTA V knowledge files."""

from __future__ import annotations

from collections import Counter, defaultdict
import json
import math
from pathlib import Path
import re
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from core.guide_ingestor import validate_progressive_diversity
from core.knowledge import FileKnowledgeEngine
from games.gta5.rag_retriever import ASSASSINATION_KEYS
from games.gta5.curated_evasion import _parse_routes_payload, _load_json_routes, _parse_finite
from games.gta5.tools.sync_curated_routes import derived_documents


KNOWLEDGE_DIR = Path(__file__).resolve().parents[1] / "knowledge"
_RELATIVE_DIRECTION = re.compile(
    r"左转|右转|左手边|右手边|左前方|右前方|正前方|左后方|右后方|正后方|(?<!脱)身后|贴[左右]墙"
)


def audit_curated_routes(folder: Path) -> list[str]:
    errors = []
    try:
        doc = json.loads((folder / "curated_evasion_routes.json").read_text(encoding="utf-8"))
        routes = doc["routes"]
        if not doc.get("schema_version") or _parse_routes_payload(doc) is None:
            errors.append("Invalid curated route schema or coordinates")
        if len(routes) != 9 or sum(len(r["stages"]) for r in routes) != 36:
            errors.append("Expected nine routes and 36 stages")
        if Counter(r.get("priority_tier") for r in routes) != {"highest": 2, "medium": 2, "low": 5}:
            errors.append("Expected tier counts highest/medium/low = 2/2/5")
        expected_stages = {"underground_garage": 7, "strawberry_light_rail": 11,
                           "parking_garage_little_seoul": 5, "underground_garage_legion": 2}
        aliases, ids = {}, set()
        for route in routes:
            rid = route["route_id"]
            for field in ("display_name", "short_name", "priority_label", "priority_tier", "aliases", "stages", "hide_stage_counter"):
                if field not in route:
                    errors.append(f"{rid}: missing {field}")
            if rid in expected_stages and len(route["stages"]) != expected_stages[rid]:
                errors.append(f"{rid}: unexpected stage count")
            for alias in route.get("aliases", []):
                token = alias.casefold()
                if token in aliases and aliases[token] != rid:
                    errors.append(f"Ambiguous alias {alias}: {aliases[token]}/{rid}")
                aliases[token] = rid
            for idx, st in enumerate(route["stages"]):
                key = st.get("id")
                if not key or key in ids:
                    errors.append(f"Duplicate/missing stage ID: {key}")
                ids.add(key)
                for field in ("id", "stage", "x", "y", "z", "radius_m", "max_dz", "label", "sub", "hud_title", "hud_body", "write_map_waypoint", "voice_prompt"):
                    if field not in st:
                        errors.append(f"{key}: missing {field}")
                if st.get("stage") != idx + 1 or not isinstance(st.get("write_map_waypoint"), bool):
                    errors.append(f"{key}: invalid stage ordinal/GPS flag")
                for field in ("x", "y", "z", "radius_m", "max_dz"):
                    val = st.get(field)
                    if _parse_finite(val) is None or (field in ("radius_m", "max_dz") and val <= 0):
                        errors.append(f"{key}: invalid {field}")
                for field in ("require_interior_ids", "trigger_interior_ids"):
                    if field in st and (not isinstance(st[field], list) or not st[field] or any(type(v) is not int or v <= 0 for v in st[field])):
                        errors.append(f"{key}: invalid {field}")
            if route.get("priority_tier") == "highest":
                if not route["hide_stage_counter"] or not route["stages"][0]["write_map_waypoint"] or any(s["write_map_waypoint"] for s in route["stages"][1:]):
                    errors.append(f"{rid}: invalid highest-tier hybrid GPS policy")
                if not route["stages"][-1].get("require_interior_ids"):
                    errors.append(f"{rid}: missing final interior gate")
        seoul = next(r for r in routes if r["route_id"] == "parking_garage_little_seoul")["stages"][-1]
        if seoul.get("require_interior_ids") != [15618] or seoul.get("trigger_interior_ids") != [15618]:
            errors.append("Little Seoul final gate must be interior 15618")
        for name, expected in derived_documents(doc).items():
            if json.loads((folder / name).read_text(encoding="utf-8")) != expected:
                errors.append(f"Derived route drift: {name}")
    except (OSError, ValueError, KeyError, TypeError, StopIteration) as exc:
        errors.append(f"Curated route audit failed: {exc}")
    return errors


def audit_pack(folder: Path = KNOWLEDGE_DIR) -> dict:
    files = {name: json.loads((folder / f"{name}.json").read_text(encoding="utf-8"))
             for name in ("config", "story_graph", "cards", "pois", "enemies")}
    FileKnowledgeEngine(games_dir=folder.parents[1]).load_pack(folder.parent.name)

    issues = {}
    conflicts = []
    route_errors = audit_curated_routes(folder)
    if route_errors:
        issues["curated_evasion_routes"] = route_errors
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

    loaded_routes = _load_json_routes(folder / "curated_evasion_routes.json") or ()
    return {
        "story_nodes": len(files["story_graph"]), "cards": len(files["cards"]),
        "stock_tickers": sorted(tickers), "letter_scrap_locations": len(scraps),
        "pois": len(files["pois"]), "enemies": len(files["enemies"]),
        "curated_routes": len(loaded_routes), "curated_stages": sum(len(r.stages) for r in loaded_routes),
        "hint_issues": issues, "conflicting_bindings": conflicts,
    }


def main() -> int:
    report = audit_pack()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return int(bool(report["hint_issues"] or report["conflicting_bindings"]))


if __name__ == "__main__":
    raise SystemExit(main())
