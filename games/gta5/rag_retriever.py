"""Small, stable retrieval interface for telemetry-aware GTA V guidance.

Preserves `get_tactical_context(telemetry: dict) -> dict` compatibility while adding:
- Verified script-ID -> missions_kb.json catalog-key mapping (case-insensitive).
- Step quality sanitization so Wiki <gallery> tags and truncated stub sentences
  are never treated as verified knowledge hits that block screen-capture fallback.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import unicodedata
from typing import Any


DATA_DIR = Path(__file__).resolve().parent / "knowledge"

VERIFIED_SCRIPT_TO_CATALOG_KEY: dict[str, str] = {
    "prologue1": "prologue1",
    "armenian1": "armenian1",
    "armenian2": "armenian2",
    "armenian3": "armenian3",
    "franklin0": "chop",
    "lamar1": "the_long_stretch",
    "franklin1": "hood_safari",
    "franklin2": "lamar_down",
    "family1": "father_son",
    "family2": "daddy_s_little_girl",
    "family3": "marriage_counseling",
    "family4": "family4",
    "family5": "did_somebody_say_yoga",
    "family6": "reuniting_the_family",
    "lester1": "lester1",
    "jewelry_setup1": "jewelry_setup1",
    "jewelry_prep1a": "carbine_rifles",
    "jewelry_prep1b": "bugstars_equipment",
    "jewelry_prep2a": "bz_gas_grenades",
    "jewelry_heist": "jewelry_heist",
    "trevor1": "trevor1",
    "trevor2": "nervous_ron",
    "trevor3": "friends_reunited",
    "trevor4": "hang_ten",
    "chinese1": "trevor_philips_industries",
    "chinese2": "crystal_maze",
    "fbi1": "dead_man_walking",
    "fbi2": "three_s_company",
    "fbi3": "by_the_book",
    "fbi4_intro": "blitz_play_intro",
    "fbi4_prep1": "trash_truck",
    "fbi4_prep2": "tow_truck",
    "fbi4_prep3": "m_getaway_vehicle_blitz",
    "fbi4_prep3amb": "m_getaway_vehicle_blitz",
    "fbi4_prep4": "masks",
    "fbi4_prep5": "boiler_suits",
    "fbi4": "blitz_play",
    "fbi5a": "monkey_business",
    "docks_setup": "scouting_the_port",
    "docks_prep1": "minisub",
    "docks_prep2b": "cargobob",
    "docks_heista": "the_merryweather_heist",
    "docks_heistb": "the_merryweather_heist",
    "carsteal1": "i_fought_the_law",
    "carsteal2": "eye_in_the_sky",
    "carsteal3": "deep_inside",
    "carsteal4": "pack_man",
    "solomon1": "mr_richards",
    "solomon2": "the_ballad_of_rocco",
    "solomon3": "legal_trouble",
    "martin1": "caida_libre",
    "exile1": "minor_turbulence",
    "exile2": "predator",
    "exile3": "derailed",
    "rural_bank_setup": "paleto_score_setup",
    "rural_bank_prep1": "military_hardware",
    "rural_bank_heist": "the_paleto_score",
    "michael1": "bury_the_hatchet",
    "michael2": "fresh_meat",
    "michael3": "the_wrap_up",
    "michael4": "meltdown",
    "agency_heist1": "cleaning_out_the_bureau",
    "agency_heist2": "architect_s_plans",
    "agency_prep1": "fire_truck",
    "agency_prep2amb": "m_getaway_vehicle_bureau",
    "agency_heist3a": "the_bureau_raid",
    "agency_heist3b": "the_bureau_raid",
    "finale_heist1": "surveying_the_score",
    "finale_heist2_intro": "planning_the_big_score",
    "finale_heist_prepa": "stingers",
    "finale_heist_prepb": "driller",
    "finale_heist_prepc": "gauntlet",
    "finale_heist_prepd": "sidetracked",
    "finale_heist_prepeamb": "m_getaway_vehicle_big_score",
    "finale_heist2a": "the_big_score",
    "finale_heist2b": "the_big_score",
    "finalea": "something_sensible",
    "finaleb": "the_time_s_come",
    "finalec1": "the_third_way",
    "finalec2": "the_third_way",
    "assassin_bus": "assassin_bus",
    "assassin_valet": "assassin_valet",
    "assassin_multi": "the_multi_target_assassination",
    "assassin_hooker": "the_vice_assassination",
    "assassin_rankup": "the_construction_assassination",
    "tonya1": "pulling_favors",
    "hao1": "shift_work",
    "paparazzo1": "paparazzo",
    "omega1": "far_out",
    "dreyfuss1": "a_starlet_in_vinewood",
    "tonya2": "pulling_another_favor",
    "tonya3": "pulling_favors_again",
    "tonya4": "still_pulling_favors",
    "tonya5": "pulling_one_last_favor",
    "paparazzo2": "paparazzo_the_sex_tape",
    "paparazzo3": "paparazzo_the_partnership",
    "omega2": "the_final_frontier",
}

SCRIPT_TO_APPROACH = {
    "docks_heista": "freighter",
    "docks_heistb": "offshore",
    "agency_heist3a": "fire_crew",
    "agency_heist3b": "roof",
    "finale_heist2a": "subtle",
    "finale_heist2b": "obvious",
}

ASSASSINATION_KEYS = frozenset({
    "assassin_bus", "assassin_valet", "the_multi_target_assassination",
    "the_vice_assassination", "the_construction_assassination",
})
SPECIFIC_STAGE_STRATEGY_KEYS = ASSASSINATION_KEYS | {"prologue1", "armenian1", "armenian2"}

_TRUNCATED_ENDING_RE = re.compile(r"(?:\b(?:the|to|a|an|in|on|at|with|for|of|from)\s*[-.]?\s*$|\s\.\s*-\s*$)", re.IGNORECASE)
_CACHE: dict[str, dict[str, Any]] = {}


def _load_json(name: str) -> dict[str, Any]:
    if name in _CACHE:
        return _CACHE[name]
    try:
        value = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(value, dict):
        _CACHE[name] = value
        return value
    return {}


def clear_kb_cache() -> None:
    _CACHE.clear()


def story_knowledge() -> dict:
    return _load_json("story_knowledge.json") or _load_json("story_walkthroughs.json")


def random_events() -> list[dict[str, Any]]:
    events = _load_json("random_events.json").get("events", [])
    return [item for item in events if isinstance(item, dict)]


ENDING_KEYS = frozenset({"something_sensible", "the_time_s_come", "the_third_way"})


def mission_brief(key: str, approach: str | None = None) -> str:
    record = story_knowledge().get("missions", {}).get(key, {})
    fails = [item["issue"] for item in record.get("fails", [])]
    gold = record.get("gold_zh", record.get("gold", []))
    if approach:
        gold = record.get("gold_by_approach_zh", record.get("gold_by_approach", {})).get(approach, gold)
    return "\n".join(
        f"{label}：{'；'.join(items)}"
        for label, items in (("避免", fails), ("金牌", gold)) if items
    )


def resolve_catalog_key(mission_id: str, missions: dict[str, Any] | None = None) -> str | None:
    """Resolve a C# script ID or catalog key into an existing key in `missions_kb.json`."""
    raw = str(mission_id or "").strip()
    if not raw or raw.lower() in ("freeroam", "unknown", "none", "null"):
        return None
    if missions is None:
        missions = _load_json("missions_kb.json").get("missions", {})
    if not isinstance(missions, dict):
        return None

    walkthroughs = story_knowledge().get("missions", {})
    available = missions.keys() | walkthroughs.keys()
    if raw in available:
        return raw
    low = raw.lower()
    if low in VERIFIED_SCRIPT_TO_CATALOG_KEY:
        mapped = VERIFIED_SCRIPT_TO_CATALOG_KEY[low]
        if mapped in available:
            return mapped
    for key in available:
        rec = missions.get(key, {})
        if str(key).lower() == low:
            return str(key)
        if isinstance(rec, dict) and str(rec.get("script_id") or "").lower() == low:
            return str(key)
    return None


def normalize_mission_name(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).casefold().replace("'", "").replace("’", "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(re.findall(r"[a-z0-9]+|[\u3400-\u9fff]+", text))


def _named_mission_key(question: str, catalog: dict, walkthroughs: dict) -> str | None:
    if not question.strip():
        return None
    query = normalize_mission_name(question)
    candidates: list[tuple[int, bool, str]] = []
    for key in catalog.keys() | walkthroughs.keys():
        entry = catalog.get(key, {})
        walkthrough = walkthroughs.get(key, {})
        official = {key, entry.get("title_en"), entry.get("title_zh"), entry.get("title_zh_hant"),
                    entry.get("name"), walkthrough.get("title_zh"), walkthrough.get("title_zh_hant"),
                    walkthrough.get("name")}
        for title in official.union(entry.get("aliases", []), walkthrough.get("aliases", [])):
            if not title:
                continue
            for name in title.split(" / "):
                alias = normalize_mission_name(name)
                if re.search(r"[\u3400-\u9fff]", alias):
                    matches = len(alias) >= 2 and alias in query
                else:
                    matches = len(alias) >= 4 and f" {alias} " in f" {query} "
                if matches:
                    candidates.append((len(alias), title in official, key))
    if not candidates:
        return None
    best = max((length, official) for length, official, _ in candidates)
    keys = {key for length, official, key in candidates if (length, official) == best}
    story = {key for key in keys if catalog.get(key, {}).get("kind") == "story"}
    if len(keys) == 1:
        return next(iter(keys))
    return next(iter(story)) if len(story) == 1 else None


def _guide_steps(walkthrough: dict) -> list[dict]:
    return [
        step for step in walkthrough.get("steps_zh") or walkthrough.get("steps", [])
        if all(isinstance(step.get(field), str) and step[field].strip()
               for field in ("objective", "action", "completion"))
    ]


def _approach_walkthrough(walkthrough: dict, approach: str | None) -> dict:
    if approach is None:
        return walkthrough
    route = walkthrough.get("approaches", {}).get(approach)
    if not route:
        return {}
    return {
        "id": walkthrough["id"],
        "approaches": {approach: route},
        "prereq": walkthrough.get("prereq", []),
        "gold": walkthrough.get("gold_by_approach_zh", walkthrough.get("gold_by_approach", {})).get(approach, walkthrough.get("gold_zh", walkthrough.get("gold", []))),
        "fails": route.get("fails", walkthrough.get("fails", [])),
        "sources": route.get("sources", []),
    }


def _section_context(walkthrough: dict, cues: str) -> dict:
    query = normalize_mission_name(cues)
    matches = {}
    result = {}
    for section_id, section in {
        **walkthrough.get("hotspots", {}), **walkthrough.get("sections", {}),
    }.items():
        matched = [
            term for term in map(normalize_mission_name, section.get("triggers", []))
            if term and (term in query if re.search(r"[\u3400-\u9fff]", term) else f" {term} " in f" {query} ")
        ]
        if matched:
            matches[section_id] = max(map(len, matched))
        if matched or section.get("include_by_default"):
            result[section_id] = section["content"]
    if matches:
        result["requested_section"] = max(matches, key=matches.get)
    return result


def get_mission_guide_for_api(
    mission_id: str = "", question: str = "", *, player_correction: str = "",
    max_chapter: int | None = None, allow_endings: bool = False,
) -> dict[str, Any] | None:
    """Use correction for mission identity and retain both inputs for section matching."""
    catalog = _load_json("missions_kb.json").get("missions", {})
    imported = story_knowledge()
    walkthroughs = imported.get("missions", {})
    corrected = _named_mission_key(player_correction, catalog, walkthroughs)
    named = _named_mission_key(question, catalog, walkthroughs) if not corrected else None
    live_key = resolve_catalog_key(mission_id, catalog)
    key = corrected or named or live_key
    if key is None:
        return None
    entry = catalog.get(key, {})
    walkthrough = walkthroughs.get(key, {})
    chapter = walkthrough.get("chapter")
    if max_chapter is not None and ((isinstance(chapter, int) and chapter > max_chapter)
                                    or (key in ENDING_KEYS and key != live_key and not allow_endings)):
        return None
    approach = SCRIPT_TO_APPROACH.get(mission_id.strip().lower()) if key == live_key else None
    selected = _approach_walkthrough(walkthrough, approach)
    result: dict[str, Any] = {
        "mission_key": key,
        "mission_name": walkthrough.get("title_zh") or entry.get("title_zh") or walkthrough.get("name") or key,
        "selected_by": "player_correction" if corrected else "player_question" if named else "telemetry",
    }
    if approach:
        result["approach"] = approach
    if selected and (_guide_steps(selected) or selected.get("approaches")):
        payload = {field: selected[field] for field in ("id", "fails", "gold", "sources") if selected.get(field)}
        if "gold_zh" in selected:
            payload["gold"] = selected["gold_zh"]
        steps = _guide_steps(selected)
        if steps:
            payload["steps"] = [_prompt_step(step) for step in steps]
        routes = selected.get("approaches", {})
        if routes:
            payload["approaches"] = {
                route_id: {"steps": [_prompt_step(step) for step in _guide_steps(route)]}
                for route_id, route in routes.items()
            }
        control_ids = {control for item in (selected, *routes.values())
                       for step in _guide_steps(item) for control in step.get("controls", [])}
        prereq_ids = {prereq for item in (selected, *routes.values()) for prereq in item.get("prereq", [])}
        result["walkthrough"] = payload
        if selected.get("stock_guide"):
            result["stock_guide"] = selected["stock_guide"]
        if not approach and not routes:
            query = normalize_mission_name(f"{question} {player_correction}")
            stage = next((stage for stage in selected.get("stages", [])
                          if any(normalize_mission_name(word) in query for word in stage.get("keywords", []))), None) if query else None
            if stage:
                payload.pop("steps", None)
                result["steps"] = [{"title": stage["label"], "action": stage["detail"]}]
        cards = [
            {"id": card["card_id"], "method": card["hints"]["approach"]}
            for card in imported.get("cards", [])
            if key in card["mission_keys"]
            and any(normalize_mission_name(tag) in normalize_mission_name(question) for tag in card["tags"])
            and (not card.get("approach") or card["approach"] == approach)
        ]
        if cards:
            result["cards"] = cards[:2]
        result.update(_section_context(walkthrough, f"{question} {player_correction}"))
        result["controls_pc"] = {
            key: value for key, value in imported.get("controls_pc", {}).items()
            if key in control_ids and not value.casefold().startswith("unverified")
        }
        result["prerequisite_names"] = {
            item["id"]: item.get("title_zh") or item["name"]
            for item in walkthroughs.values() if item["id"] in prereq_ids
        }
    elif not approach:
        steps = sanitize_mission_steps(entry)
        if len(steps) >= 2:
            result.update(steps=steps, source=entry.get("source"))
    return result


def _prompt_step(step: dict) -> dict:
    return {field: step[field] for field in ("objective", "action", "completion", "controls") if step.get(field)}


def classify_step_quality(action_text: str) -> str:
    """Classify a mission step string as 'valid', 'wiki_markup_garbage', or 'truncated_stub'."""
    text = str(action_text or "").strip()
    if not text:
        return "wiki_markup_garbage"
    low = text.lower()
    if "<gallery" in low or "===video" in low or ".png|" in low or ".jpg|" in low:
        return "wiki_markup_garbage"
    if _TRUNCATED_ENDING_RE.search(text) or len(text) < 28 or " . -" in text:
        return "truncated_stub"
    return "valid"


def sanitize_mission_steps(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Return only clean, non-truncated, non-markup steps from a mission KB record."""
    steps = record.get("steps") or []
    clean: list[dict[str, Any]] = []
    if not isinstance(steps, list):
        return clean
    for step in steps:
        if not isinstance(step, dict):
            continue
        action = str(step.get("action") or "").strip()
        if classify_step_quality(action) == "valid":
            clean.append(
                {
                    "stage": step.get("stage"),
                    "title": str(step.get("title") or f"Stage {step.get('stage') or len(clean) + 1}"),
                    "action": action,
                }
            )
    return clean


def _imported_mission_steps(catalog_key: str, approach: str | None = None) -> list[dict[str, Any]]:
    walkthrough = story_knowledge().get("missions", {}).get(catalog_key, {})
    selected = _approach_walkthrough(walkthrough, approach)
    steps = [step for route in (selected, *selected.get("approaches", {}).values()) for step in _guide_steps(route)]
    if not steps and not approach:
        steps = [
            {"title": item["label"], "action": item["detail"], "objective": item["label"],
             "direction": item["short_tip"], "phase": item["phase"],
             "id": f"{catalog_key}:{item['stage_id']}"}
            for item in selected.get("stages", [])
        ]
    return [
        {**step, "stage": index, "title": step["objective"]}
        for index, step in enumerate(steps, 1)
    ]


def audit_mission_record(
    catalog_key: str | None, record: dict[str, Any] | None, *, approach: str | None = None,
) -> dict[str, Any]:
    """Report imported coverage ahead of English Wiki fallback and scope it to the live route."""
    record = record if isinstance(record, dict) else {}
    raw_steps = record.get("steps") or []
    clean_count = 0
    stub_count = 0
    garbage_count = 0
    for st in raw_steps:
        act = str(st.get("action") or "") if isinstance(st, dict) else str(st)
        q = classify_step_quality(act)
        if q == "valid":
            clean_count += 1
        elif q == "truncated_stub":
            stub_count += 1
        else:
            garbage_count += 1

    has_desc = bool(str(record.get("description") or "").strip())
    has_gold = bool(record.get("gold_medal_requirements") or record.get("gold_medal_criteria"))
    has_stock = bool(record.get("stock_guide"))
    has_tips = bool(record.get("key_tips"))
    imported_count = len(_imported_mission_steps(catalog_key, approach)) if catalog_key else 0
    effective_step_count = imported_count or (0 if approach else clean_count)

    if catalog_key in SPECIFIC_STAGE_STRATEGY_KEYS:
        tier = "specific_stage_strategy"
        gap = effective_step_count < 2 and not has_stock
    elif effective_step_count >= 2 or (effective_step_count >= 1 and (has_desc or has_gold or has_tips)):
        tier = "generic_stage_strategy"
        gap = imported_count == 0 and effective_step_count < 3
    elif has_gold or has_stock or stub_count > 0:
        tier = "screen_or_player_needed"
        gap = True
    else:
        tier = "missing_data"
        gap = True

    return {
        "catalog_key": catalog_key,
        "coverage_tier": tier,
        "knowledge_gap": gap,
        "clean_step_count": clean_count,
        "effective_step_count": effective_step_count,
        "raw_step_count": len(raw_steps),
        "stub_step_count": stub_count,
        "garbage_step_count": garbage_count,
        "has_description": has_desc,
        "has_gold_criteria": has_gold,
        "has_stock_guide": has_stock,
    }


def get_tactical_context(telemetry: dict, *, include_pois: bool = True) -> dict:
    """Return matching mission guidance, coverage audit, and nearby POIs for one telemetry frame."""
    raw_mission_id = str((telemetry or {}).get("active_mission_script") or "").strip()
    missions = _load_json("missions_kb.json").get("missions", {})
    if not isinstance(missions, dict):
        missions = {}

    resolved_key = resolve_catalog_key(raw_mission_id, missions)
    mission = missions.get(resolved_key, {}) if resolved_key else {}
    if not isinstance(mission, dict):
        mission = {}
    walkthrough = story_knowledge().get("missions", {}).get(resolved_key, {})
    approach = SCRIPT_TO_APPROACH.get(raw_mission_id.lower())
    if walkthrough.get("title_zh"):
        mission = {**mission, "title_zh": walkthrough["title_zh"]}
    clean_steps = _imported_mission_steps(resolved_key, approach) if resolved_key else []
    if not approach and walkthrough.get("approaches"):
        clean_steps = []
    elif not clean_steps and not approach:
        clean_steps = sanitize_mission_steps(mission)
    audit = audit_mission_record(resolved_key, mission, approach=approach)

    location = (telemetry or {}).get("location") or {}
    try:
        x, y = float(location["x"]), float(location["y"])
    except (KeyError, TypeError, ValueError):
        x = y = None

    matches: list[dict[str, Any]] = []
    pois = _load_json("world_pois.json").get("pois", []) if include_pois else []
    if x is not None and y is not None and isinstance(pois, list):
        for poi in pois:
            if not isinstance(poi, dict):
                continue
            try:
                distance = ((float(poi["x"]) - x) ** 2 + (float(poi["y"]) - y) ** 2) ** 0.5
            except (KeyError, TypeError, ValueError):
                continue
            if distance <= float(poi.get("radius_m", 500)):
                matches.append({**poi, "distance_m": round(distance, 1)})
    matches.sort(key=lambda item: item["distance_m"])

    return {
        "mission_id": raw_mission_id,
        "resolved_catalog_key": resolved_key,
        "mission": mission,
        "walkthrough": walkthrough,
        "approach": approach,
        "clean_steps": clean_steps,
        "coverage_tier": audit["coverage_tier"],
        "knowledge_gap": audit["knowledge_gap"],
        "audit": audit,
        "nearby_pois": matches[:10],
    }
