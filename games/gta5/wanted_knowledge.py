"""GTA V Story Mode wanted-level references for local guidance."""

from __future__ import annotations

from functools import cache
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .evasion_copilot import MissionEvasionConstraints, NormalizedTelemetry


_PACK = Path(__file__).resolve().parent / "knowledge" / "wanted_escapes.json"
_WANTED_QUESTION = re.compile(r"消星|通缉|警星|甩(?:掉)?警|躲(?:避)?警|摆脱警|警察视线|wanted|lose\s+(?:the\s+)?(?:stars|cops)", re.I)
_STAR_QUERY = re.compile(r"([1-5一二两三四五])\s*(?:星|stars?\b)", re.I)
_TOPICS = {
    "clear_respray": r"改车王|改色|喷漆|喷涂|修车厂|los santos customs|respray|beeker",
    "clear_safehouse_save": r"安全屋|睡觉|存档|safehouse",
    "tac_vehicle_swap": r"换车|弃车|swap vehicles|switch cars",
    "tac_police_vehicle": r"警车|cruiser|police (?:car|vehicle|bike)",
    "tac_alley_bushes": r"步行|小巷|灌木|躲进.*屋|on foot|alley|bushes",
    "tac_tunnel": r"隧道|下水道|地铁|tunnel|storm drain|sewer",
    "tac_parking_garage": r"停车楼|地下车库|停车场|parking (?:garage|lot)|car park",
    "tac_under_bridge": r"桥下|桥底|天桥|高架|underpass|under (?:a )?bridge",
    "tac_water_dive": r"下水|潜水|水下|游泳|dive|underwater|swim",
    "tac_rail": r"铁路|铁轨|火车|railway|railroad|train tracks",
    "tac_semi_trucks": r"高速公路|卡车|货车|freeway|highway|tractor.trailer",
    "tac_air_escape": r"开飞机|机场|坐飞机|airfield|aircraft|airport",
    "tac_kill_helicopter": r"打掉.*直升机|打下.*直升机|击落.*直升机|shoot.*helicopter",
    "tac_special_ability": r"特殊能力|慢动作|special ability",
    "tac_rural_offroad": r"越野|乡下|布莱恩郡|off.road|blaine county",
}


@cache
def _load_pack() -> dict[str, Any]:
    try:
        data = json.loads(_PACK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("mode") == "story" else {}


def live_wanted_tip(
    norm: NormalizedTelemetry,
    constraints: MissionEvasionConstraints,
    signal: str,
    cover_category: str | None,
) -> tuple[str, str] | None:
    """Use only tactics supported by the current local guidance and available telemetry."""
    if norm.telemetry_stale or not norm.wanted_level or signal in ("BAIL", "CAUTION"):
        return None
    tip = None
    if cover_category in ("road_tunnel", "subway_tunnel", "rail_tunnel") and norm.in_vehicle and norm.wanted_level <= 4:
        tip = ("tac_tunnel", "入口通畅时可借隧道顶棚切断视线，留意死路和轨道上的列车。")
    elif cover_category == "parking_garage" and norm.in_vehicle and norm.wanted_level <= 3:
        tip = ("tac_parking_garage", "确认车库入口开放再进入，利用楼层转角遮挡视线。")
    elif norm.in_vehicle is False and norm.wanted_level <= 2 and not constraints.suppress_general_evasion:
        tip = ("tac_alley_bushes", "步行时可借看得见的小巷或灌木遮蔽，优先绕到建筑拐角后。")
    elif (
        signal == "HOLD" and norm.in_vehicle is True and norm.in_sight is False and norm.stars_flashing is True
        and not (constraints.preserve_vehicle or constraints.preserve_allies or constraints.suppress_general_evasion)
    ):
        tip = ("tac_vehicle_swap", "若星标仍在闪烁、车辆已停稳且看得见备用车，再考虑脱离视线后换车。")
    if tip and any(item["id"] == tip[0] for item in _load_pack().get("situational_tactics", [])):
        return tip
    return None


def wanted_context_for_api(
    question: str = "",
    norm: NormalizedTelemetry | None = None,
    constraints: MissionEvasionConstraints | None = None,
) -> dict[str, Any] | None:
    """Select fictional gameplay reference cards for an actual chase or a wanted-level question."""
    data = _load_pack()
    live = norm if norm and not norm.telemetry_stale and (norm.wanted_level or 0) in range(1, 6) else None
    topics = {key for key, pattern in _TOPICS.items() if re.search(pattern, question, re.I)}
    # Respray is a wanted mechanic. Other ambiguous tactics need a wanted question or a live chase.
    if not data or (live is None and not (_WANTED_QUESTION.search(question) or "clear_respray" in topics)):
        return None

    level_match = _STAR_QUERY.search(question)
    level = live.wanted_level if live else None
    if level_match:
        numeral = level_match[1].replace("两", "二")
        level = int(numeral) if numeral.isascii() else "一二三四五".index(numeral) + 1
    confirmed_topics = set()
    if live and live.in_vehicle is False:
        confirmed_topics.add("tac_alley_bushes")
    if live and live.in_vehicle is True and live.in_sight is False and live.stars_flashing is True:
        if not constraints or not (constraints.preserve_vehicle or constraints.preserve_allies or constraints.suppress_general_evasion):
            confirmed_topics.add("tac_vehicle_swap")

    tactics = []
    location_names = {}
    for tactic in data.get("situational_tactics", []):
        condition = tactic.get("when", {})
        star_range = condition.get("stars_min", 1), condition.get("stars_max", 5)
        fits_live = tactic["id"] in confirmed_topics and level is not None and star_range[0] <= level <= star_range[1]
        if tactic["id"] in topics or fits_live:
            tactics.append(tactic)
            for key in tactic.get("good_spots", []):
                entry = data.get("locations", {}).get("escape_spots", {}).get(key)
                if entry:
                    location_names[key] = entry["name"]
    requested_locations = {"clear_respray": "mod_shops", "clear_safehouse_save": "safehouses"}
    for method in topics & requested_locations.keys():
        entries = data.get("locations", {}).get(requested_locations[method], {})
        location_names.update({key: entry["name"] for key, entry in entries.items()})

    return {
        "mode": "GTA V Story Mode",
        "wanted_level_discussed": level,
        "live_state": {
            "wanted_level": live.wanted_level,
            "in_vehicle": live.in_vehicle,
            "in_police_sight": live.in_sight,
            "stars_flashing": live.stars_flashing,
            "preserve_mission_vehicle": constraints.preserve_vehicle if constraints else None,
            "preserve_mission_allies": constraints.preserve_allies if constraints else None,
            "mission_objective_takes_priority": constraints.suppress_general_evasion if constraints else None,
        } if live else None,
        "core_rules": [
            rule["text"] for rule in data.get("core_rules", [])
            if rule["id"] in ("rule_line_of_sight", "rule_search_cones", "rule_last_known_vehicle")
        ],
        "clear_methods": [
            method for method in data.get("clear_methods", [])
            if method["id"] == "clear_evade" or method["id"] in topics
        ],
        "typical_police_response": next((entry["response"] for entry in data.get("star_levels", []) if entry["stars"] == level), []),
        "tactics": tactics,
        "locations_for_reference": location_names,
        "sources": data.get("sources", []),
    }
