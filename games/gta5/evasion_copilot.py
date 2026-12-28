"""Stateful real-time GTA V wanted-level evasion strategy & seamless-gaming-guide bridge (std-lib only).

Design rules:
1. Default strategy focuses on real-time driving & on-foot tactical decisions (LOS breaking,
   speed/tyre/health assessment, search-phase dispersion, re-exposure handling, mission constraints)
   with optional nearby cover navigation. No fixed countdowns.
2. Missing / stale / uncollectible telemetry fields remain explicitly unknown (`None`) and are NEVER
   faked as `False` or `0`.
3. Keeps `to_unified_telemetry_frame`, `EvasionSpot`, `EvasionTracker`, `recommend_evasion`, and
   `write_gtav_commands_file` APIs compatible.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Literal
from uuid import uuid4

from core.file_bridge import bridge_temp_dir

from .wanted_knowledge import live_wanted_tip


DEFAULT_SPOTS_PATH = Path(__file__).resolve().parent / "knowledge" / "evasion_spots.json"

HintLevel = Literal["direction", "approach", "walkthrough"]
EvasionPhase = Literal[
    "clear",
    "telemetry_unavailable",
    "actively_tracked",
    "breaking_los",
    "police_searching",
    "vehicle_damaged_drivable",
    "vehicle_critical",
    "prepare_stop_and_exit",
    "on_foot_evasion",
    "re_exposed",
]

PHASE_LABELS_ZH: dict[str, str] = {
    "clear": "通缉已解除",
    "telemetry_unavailable": "遥测不足或过期",
    "actively_tracked": "正被追踪 / 直接目击",
    "breaking_los": "正在脱离视线",
    "police_searching": "警方搜索中（未确认发现）",
    "vehicle_damaged_drivable": "车辆受损但仍可驾驶",
    "vehicle_critical": "车辆严重受损 / 失去机动性",
    "prepare_stop_and_exit": "准备减速停车并评估下车",
    "on_foot_evasion": "已步行撤离",
    "re_exposed": "再次暴露（警力重获视线）",
}

GTA5_COORD_SYSTEM = {
    "up_axis": "z",
    "handedness": "right",
    "unit": "meter",
    "yaw_zero": "north_+y",
}
_VEH_HP_RE = re.compile(r"\(HP:\s*(-?\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\)", re.IGNORECASE)


@dataclass(frozen=True)
class EvasionSpot:
    spot_id: str
    name: str
    category: str
    x: float
    y: float
    z: float
    overhead_cover: bool = True
    requires_out_of_sight_vehicle: bool = False
    cover_rating: str = "medium"
    trigger_radius_m: float = 25.0
    entry_hint: str = ""
    source: str = "world_pois.json"
    owner_protagonist: str | None = None


@dataclass(frozen=True)
class PoliceThreat:
    kind: str  # "officer" | "cruiser" | "helicopter" | "hostile"
    x: float
    y: float
    z: float
    in_sight: bool | None = None
    dist: float | None = None
    sweep_risk: bool = False


@dataclass(frozen=True)
class MissionEvasionConstraints:
    preserve_vehicle: bool = False
    preserve_vehicle_reason: str | None = None
    preserve_allies: bool = False
    suppress_general_evasion: bool = False
    mission_goal_summary: str | None = None


@dataclass(frozen=True)
class NormalizedTelemetry:
    wanted_level: int | None
    px: float | None
    py: float | None
    pz: float | None
    heading_deg: float | None
    in_vehicle: bool | None
    in_sight: bool | None
    health_ratio: float | None
    armor_ratio: float | None
    effective_health_ratio: float | None
    vehicle_health_ratio: float | None
    protagonist: str | None
    zone_name: str | None
    waypoint: tuple[float, float] | None
    threats: list[PoliceThreat]
    stars_flashing: bool | None = None
    speed_mps: float | None = None
    any_tyre_burst: bool | None = None
    tyres_burst_count: int | None = None
    burst_wheel_ids: tuple[int, ...] | None = None
    engine_health: float | None = None
    is_vehicle_on_fire: bool | None = None
    is_vehicle_upside_down: bool | None = None
    gps_turn: int | None = None
    gps_dist_m: float | None = None
    telemetry_stale: bool = False
    telemetry_missing: bool = False


@dataclass
class EvasionGuidance:
    wanted_level: int
    phase: str
    short_instruction: str
    detail_instruction: str
    hint_level: HintLevel = "direction"
    phase_label: str = ""
    primary_action: str = ""
    rationale: str = ""
    avoid_actions: list[str] = field(default_factory=list)
    reassess_triggers: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    uncertainties: list[str] = field(default_factory=list)
    validity_sec: float = 4.0
    priority: int = 50
    recommended_spot: EvasionSpot | None = None
    backup_spot: EvasionSpot | None = None
    distance_m: float | None = None
    relative_bearing_deg: float | None = None
    direction_label: str | None = None
    backup_distance_m: float | None = None
    backup_bearing_deg: float | None = None
    backup_direction_label: str | None = None
    escape_bearing_deg: float | None = None
    escape_direction_label: str | None = None
    hold_cover_elapsed_sec: float | None = None
    estimated_clear_remaining_sec: float | None = None
    command_payload: dict[str, Any] = field(default_factory=dict)
    hud_hint: dict[str, Any] = field(default_factory=dict)
    score_breakdown: dict[str, float] = field(default_factory=dict)

    @property
    def active(self) -> bool:
        return self.wanted_level >= 1 and self.phase != "telemetry_unavailable"


def load_evasion_spots(path: Path = DEFAULT_SPOTS_PATH) -> list[EvasionSpot]:
    """Load cover candidates available in Story Mode."""
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    spots: list[EvasionSpot] = []
    for item in data.get("spots", []):
        if item.get("accessible_in_story_mode") is False:
            continue
        owner = item.get("owner_protagonist")
        spots.append(
            EvasionSpot(
                spot_id=str(item["spot_id"]),
                name=str(item["name"]),
                category=str(item["category"]),
                x=float(item["x"]),
                y=float(item["y"]),
                z=float(item["z"]),
                overhead_cover=bool(item.get("overhead_cover", True)),
                requires_out_of_sight_vehicle=bool(item.get("requires_out_of_sight_vehicle", False)),
                cover_rating=str(item.get("cover_rating", "medium")),
                trigger_radius_m=float(item.get("trigger_radius_m", 25.0)),
                entry_hint=str(item.get("entry_hint", "")),
                source=str(item.get("source", "world_pois.json")),
                owner_protagonist=str(owner) if owner else None,
            )
        )
    return spots


def spots_to_poi_entries(spots: list[EvasionSpot], zone_id: str = "los_santos") -> list[dict[str, Any]]:
    """Export EvasionSpot items into seamless-gaming-guide PoiEntry-compatible dicts."""
    entries: list[dict[str, Any]] = []
    for spot in spots:
        tags = ["wanted_evasion", spot.category, spot.cover_rating]
        if spot.owner_protagonist:
            tags.append(f"owner:{spot.owner_protagonist.lower()}")
        entries.append(
            {
                "poi_id": spot.spot_id,
                "name": spot.name,
                "category": spot.category,
                "zone_id": zone_id,
                "position": {"x": spot.x, "y": spot.y, "z": spot.z},
                "trigger_radius": spot.trigger_radius_m,
                "priority": 2 if spot.cover_rating in ("high", "instant_clear") else 1,
                "summary": spot.entry_hint or spot.name,
                "tags": tags,
            }
        )
    return entries


def build_evasion_knowledge_cards(spots: list[EvasionSpot] | None = None, zone_id: str = "los_santos") -> list[dict[str, Any]]:
    """Build real-time tactical evasion knowledge cards compatible with seamless-gaming-guide."""
    cards: list[dict[str, Any]] = [
        {
            "card_id": "gta5_evasion_los_break_driving",
            "card_type": "tactic",
            "chapter": 0,
            "title": "通缉应对：车内脱离视线",
            "zone_ids": [zone_id],
            "enemy_kinds": ["police", "cruiser", "helicopter"],
            "tags": ["wanted_evasion", "driving", "break_los"],
            "hints": {
                "direction": "远离警力集结方向并连续拐入带建筑遮挡的支路，切断警察直接视线。",
                "approach": "避免在长直主干道匀速直行；利用街区转角和地形起伏频繁折向，高星时注意避开直升机正面俯视。",
                "walkthrough": "1. 根据小地图红蓝警标反方向驶入建筑密集路段。\n2. 连续转弯脱离警方视线锥，直到右上角星标开始闪烁。\n3. 闪烁后先继续温和驶离最后目击点一段距离，再观察巡逻动向。",
            },
            "source_ref": "gtav_tactical_evasion_rules",
        },
        {
            "card_id": "gta5_evasion_damaged_vehicle",
            "card_type": "tactic",
            "chapter": 0,
            "title": "通缉应对：爆胎与车辆受损评估",
            "zone_ids": [zone_id],
            "enemy_kinds": ["police", "cruiser"],
            "tags": ["wanted_evasion", "tyre_burst", "vehicle_damage"],
            "hints": {
                "direction": "单轮爆胎且仍可控时先稳住车速脱离直视，不要高速强行弃车。",
                "approach": "多轮爆胎、起火或车体失去机动性时，先线性减速到遮挡物旁再下车；若任务要求保留指定车辆，禁止随意换车。",
                "walkthrough": "1. 仅单轮爆胎时减小急打方向幅度，先靠车身防护脱离近距枪线。\n2. 若出现起火、翻覆或多轮爆胎失速，寻找墙体或街角遮挡减速停稳。\n3. 在确认安全且任务允许的前提下下车步行隐蔽，或待视线外再决定是否换乘。",
            },
            "source_ref": "gtav_tactical_evasion_rules",
        },
    ]
    return cards


def compute_relative_bearing_deg_z_up(
    observer_x: float,
    observer_y: float,
    observer_yaw_deg: float,
    target_x: float,
    target_y: float,
) -> float:
    """Match seamless-gaming-guide/core/models.py for Z-up, yaw_zero='north_+y'."""
    dx = target_x - observer_x
    dy = target_y - observer_y
    target_yaw_deg = math.degrees(math.atan2(dx, dy))
    delta = target_yaw_deg - observer_yaw_deg
    return ((delta + 180.0) % 360.0) - 180.0


def bearing_to_direction_label(bearing_deg: float) -> str:
    """Return intuitive direction phrasing without degree numbers."""
    angle = ((bearing_deg + 180.0) % 360.0) - 180.0
    abs_deg = abs(angle)
    if abs_deg <= 20:
        return "正前方"
    if abs_deg >= 155:
        return "后方掉头"
    side = "右" if angle > 0 else "左"
    if abs_deg <= 65:
        return f"{side}前方"
    if abs_deg <= 115:
        return f"{side}侧"
    return f"{side}后方"


def _parse_optional_bool(val: Any) -> bool | None:
    if isinstance(val, bool):
        return val
    return None


def _parse_optional_int(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, float) and math.isfinite(val):
        return int(val)
    return None


def _parse_optional_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)) and math.isfinite(float(val)):
        return float(val)
    return None


def gta_heading_to_bearing(heading: Any) -> float | None:
    # GTA Ped.Heading increases counterclockwise from +Y. Bearings increase clockwise.
    native_heading = _parse_optional_float(heading)
    return (-native_heading) % 360.0 if native_heading is not None else None


def _parse_in_vehicle(vehicle_field: Any) -> bool | None:
    if isinstance(vehicle_field, bool):
        return vehicle_field
    if isinstance(vehicle_field, str):
        low = vehicle_field.strip().lower()
        if not low or low in ("unknown", "null"):
            return None
        if low in ("on foot", "none"):
            return False
        return True
    return None


def _parse_vehicle_name_and_hp(vehicle_field: Any) -> tuple[str | None, float | None]:
    if not isinstance(vehicle_field, str):
        return None, None
    text = vehicle_field.strip()
    if not text or text.lower() in ("on foot", "none", "null", "unknown"):
        return None, None
    match = _VEH_HP_RE.search(text)
    if not match:
        return text, None
    hp = float(match.group(1))
    max_hp = float(match.group(2))
    name = text[: match.start()].strip() or None
    ratio = max(0.0, min(1.0, hp / max_hp)) if max_hp > 0 else None
    return name, ratio


def _clean_protagonist(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.lower() in ("unknown", "none", "null"):
        return None
    return cleaned


def _extract_waypoint_xy(raw_wp: Any, objectives: Any = None) -> tuple[float, float] | None:
    if isinstance(raw_wp, dict):
        x, y = (_parse_optional_float(raw_wp.get(axis)) for axis in "xy")
        if x is not None and y is not None:
            return x, y
    if isinstance(objectives, list):
        for obj in objectives:
            if not isinstance(obj, dict):
                continue
            if obj.get("role") == "Destination_Route" or obj.get("has_gps_route") is True:
                x, y = (_parse_optional_float(obj.get(axis)) for axis in "xy")
                if x is not None and y is not None:
                    return x, y
    return None


def _extract_threats_from_list(raw: Any, default_kind: str = "cruiser") -> list[PoliceThreat]:
    parsed: list[PoliceThreat] = []
    if not isinstance(raw, list):
        return parsed
    for item in raw:
        if not isinstance(item, dict):
            continue
        pos = item.get("position") if isinstance(item.get("position"), dict) else item
        try:
            kind_raw = str(item.get("kind") or item.get("name") or default_kind).lower()
            if "heli" in kind_raw or "chopper" in kind_raw:
                kind = "helicopter"
            elif "officer" in kind_raw or "cop" in kind_raw or "ped" in kind_raw:
                kind = "officer"
            elif "enemy" in kind_raw or "hostile" in kind_raw:
                kind = "hostile"
            else:
                kind = "cruiser"
            if "in_sight" in item and isinstance(item["in_sight"], bool):
                threat_in_sight: bool | None = item["in_sight"]
            elif "status" in item and item["status"] is not None:
                status_str = str(item["status"]).lower()
                if "in_sight" in status_str:
                    threat_in_sight = True
                elif "lost" in status_str:
                    threat_in_sight = False
                else:
                    threat_in_sight = None
            else:
                threat_in_sight = None
            dist_val = _parse_optional_float(item.get("dist"))
            if dist_val is None:
                dist_val = _parse_optional_float(item.get("distance"))
            sweep_risk = bool(item.get("sweep_risk", False))
            parsed.append(
                PoliceThreat(
                    kind=kind,
                    x=float(pos["x"]),
                    y=float(pos["y"]),
                    z=float(pos.get("z", 0.0)),
                    in_sight=threat_in_sight,
                    dist=dist_val,
                    sweep_risk=sweep_risk,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return parsed


def _compute_armor_and_effective_hp(
    health_ratio: float | None,
    raw_armor: Any,
) -> tuple[float | None, float | None]:
    armor_val = _parse_optional_float(raw_armor)
    armor_ratio = max(0.0, min(1.0, armor_val / 100.0)) if armor_val is not None else None
    if health_ratio is None:
        return armor_ratio, None
    clamped_hp = max(0.0, min(1.0, health_ratio))
    if armor_ratio is None:
        return None, clamped_hp
    effective = min(1.0, clamped_hp + 0.5 * armor_ratio)
    return armor_ratio, effective


def _resolve_in_sight(
    explicit_in_sight: Any,
    stars_flashing: Any,
    threats: list[PoliceThreat],
    *,
    explicit_null: bool = False,
) -> tuple[bool | None, bool | None]:
    flashing_val = _parse_optional_bool(stars_flashing)
    in_sight_val = _parse_optional_bool(explicit_in_sight)
    if in_sight_val is not None:
        return in_sight_val, flashing_val
    if explicit_null:
        # When police LOS scan explicitly reported null/unknown, never back-infer from stars_flashing.
        return None, flashing_val
    if flashing_val is not None:
        return (not flashing_val), flashing_val
    if any(t.in_sight is True for t in threats):
        return True, None
    if threats and all(t.in_sight is False for t in threats):
        return False, None
    return None, None


def _extract_speed_mps(container_a: dict[str, Any], container_b: dict[str, Any]) -> float | None:
    for src in (container_a, container_b):
        val = _parse_optional_float(src.get("speed_mps"))
        if val is not None and val >= 0.0:
            return val
    return None


def _parse_burst_wheel_ids(raw: Any) -> tuple[int, ...] | None:
    if not isinstance(raw, list):
        return None
    ids = []
    for item in raw:
        name = item.get("name") if isinstance(item, dict) else None
        wheel_id = int(name) if isinstance(name, str) and name.isascii() and name.isdigit() and len(name) <= 2 else item
        if isinstance(wheel_id, int) and not isinstance(wheel_id, bool) and wheel_id >= 0:
            ids.append(wheel_id)
    return tuple(dict.fromkeys(ids))


_OBJECTIVE_ZH = {
    "Destination_Route": "前往任务标记",
    "Enemy_Target": "处理标出的敌对目标",
    "Ally_Target": "接应任务队友",
    "Vehicle_Or_Item_Target": "接近任务载具或物品",
    "Point_Of_Interest": "检查任务兴趣点",
}


def _mission_interactables(raw: Any, position: dict | None) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    entries = []
    for objective in raw:
        if not isinstance(objective, dict) or objective.get("role") not in _OBJECTIVE_ZH:
            continue
        coords = {axis: _parse_optional_float(objective.get(axis)) for axis in "xyz"}
        if not all(value is not None and math.isfinite(value) for value in coords.values()) or not any(coords.values()):
            continue
        distance = math.dist(tuple(coords.values()), tuple(position.values())) if position else None
        if distance is None or distance > 250.0:
            continue
        entries.append({
            "name": _OBJECTIVE_ZH[objective["role"]],
            "kind": objective["role"],
            "position": coords,
            "distance": round(distance, 1),
        })
    return sorted(entries, key=lambda item: item["distance"])[:12]


def _extract_valid_meta(raw_meta: Any) -> dict[str, Any] | None:
    """Pass through valid bridge/gateway meta fields without fabricating defaults."""
    if not isinstance(raw_meta, dict):
        return None
    meta: dict[str, Any] = {}
    raw_error = raw_meta.get("error")
    if isinstance(raw_error, str) and raw_error.strip():
        meta["error"] = raw_error
    source_age = _parse_optional_float(raw_meta.get("source_age_sec"))
    if source_age is not None and source_age >= 0.0:
        meta["source_age_sec"] = source_age
    return meta or None


def to_unified_telemetry_frame(
    raw_telemetry: dict[str, Any],
    threats: list[PoliceThreat] | None = None,
    *,
    chapter: int | None = None,
    mission_key: str | None = None,
    objective_id: str | None = None,
    objective_text: str | None = None,
) -> dict[str, Any]:
    """Convert gtav-ai-copilot raw JSON into a seamless-gaming-guide TelemetryFrame v1.0 dict.

    Missing values stay `None` / null rather than being forged as `False` or `0`.
    """
    if "pose" in raw_telemetry or raw_telemetry.get("schema_version") == "1.0":
        return raw_telemetry

    loc = raw_telemetry.get("location") or {}
    status = raw_telemetry.get("player_status") or {}

    coordinates = {axis: _parse_optional_float(loc.get(axis)) for axis in "xyz"}
    pos = coordinates if all(value is not None for value in coordinates.values()) else None

    heading = gta_heading_to_bearing(loc.get("heading"))
    hp = _parse_optional_float(status.get("hp"))
    max_hp = _parse_optional_float(status.get("max_hp"))
    health_ratio = (hp / max_hp) if (hp is not None and max_hp is not None and max_hp > 0) else None
    armor = _parse_optional_float(status.get("armor"))
    veh_raw = status.get("vehicle")
    in_vehicle = _parse_in_vehicle(veh_raw)
    veh_name, veh_hp_ratio = _parse_vehicle_name_and_hp(veh_raw)
    wanted_level = next(
        (value for value in (status.get("wanted_level"), raw_telemetry.get("wanted_level"))
         if isinstance(value, int) and not isinstance(value, bool) and value >= 0),
        None,
    )
    protagonist = _clean_protagonist(raw_telemetry.get("protagonist"))
    speed_mps = _extract_speed_mps(status, loc)

    ts_raw = raw_telemetry.get("timestamp")
    if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
        ts_sec = float(ts_raw) / 1000.0 if float(ts_raw) > 1e11 else float(ts_raw)
        timestamp_iso = datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    elif isinstance(ts_raw, str) and ts_raw:
        timestamp_iso = ts_raw
    else:
        timestamp_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    hostiles_list = threats if threats is not None else _extract_threats_from_list(
        raw_telemetry.get("nearby_police") or raw_telemetry.get("police_threats") or []
    )
    nearby_hostiles = [
        {
            "name": t.kind,
            "kind": t.kind,
            "position": {"x": t.x, "y": t.y, "z": t.z},
            "distance": t.dist,
            "status": "in_sight" if t.in_sight is True else ("lost" if t.in_sight is False else "unknown"),
            "dist": t.dist,
            "sweep_risk": t.sweep_risk,
        }
        for t in hostiles_list
    ]

    raw_waypoint = raw_telemetry.get("waypoint")
    raw_objectives = raw_telemetry.get("active_objectives")
    waypoint_xy = _extract_waypoint_xy(raw_waypoint, raw_objectives)
    waypoint = None
    if waypoint_xy is not None:
        waypoint = {"x": waypoint_xy[0], "y": waypoint_xy[1]}
        candidates = [raw_waypoint] if _extract_waypoint_xy(raw_waypoint) == waypoint_xy else (raw_objectives or [])
        for candidate in candidates:
            if _extract_waypoint_xy(candidate) == waypoint_xy:
                z = _parse_optional_float(candidate.get("z"))
                if z is not None:
                    waypoint["z"] = z
                break

    mission_script = raw_telemetry.get("active_mission_script")
    is_mission = raw_telemetry.get("is_mission_active") is True
    if is_mission and mission_script and mission_key is None:
        from .rag_retriever import resolve_catalog_key, story_knowledge

        mission_key = resolve_catalog_key(str(mission_script))
        record = story_knowledge().get("missions", {}).get(mission_key, {})
        objective_text = objective_text or record.get("title_zh")
        chapter = chapter or record.get("chapter")
    known_objective = is_mission and bool(mission_key and objective_text)
    interactables = _mission_interactables(raw_objectives, pos) if is_mission else []
    cash = _parse_optional_float(status.get("money"))
    zone_id = loc.get("zone_code") or None
    zone_name = loc.get("zone_name") or None
    street_name = loc.get("street_name") or None
    cutscene = _parse_optional_bool(raw_telemetry.get("is_cutscene_active"))

    any_tyre = _parse_optional_bool(status.get("any_tyre_burst"))
    tyre_cnt = _parse_optional_int(status.get("tyres_burst_count"))
    if any_tyre is None and tyre_cnt is not None:
        any_tyre = tyre_cnt > 0
    burst_wheels = _parse_burst_wheel_ids(status.get("burst_wheel_ids"))

    status_in_combat = _parse_optional_bool(status.get("in_combat"))
    raw_in_combat = _parse_optional_bool(raw_telemetry.get("in_combat"))
    is_in_cover = _parse_optional_bool(status.get("is_in_cover"))
    is_shooting = _parse_optional_bool(status.get("is_shooting"))
    if is_shooting is None:
        is_shooting = _parse_optional_bool(raw_telemetry.get("is_shooting"))
    in_combat_val = status_in_combat if status_in_combat is not None else raw_in_combat
    # A pursuit needs concise voice guidance even if the driver has not fired.
    if (wanted_level is not None and wanted_level > 0) or is_shooting is True:
        in_combat_val = True
    elif in_combat_val is None and (wanted_level == 0 or is_shooting is False):
        in_combat_val = False

    player_state: dict[str, bool] = {}
    if in_combat_val is not None:
        player_state["in_combat"] = in_combat_val
    if is_in_cover is not None:
        player_state["is_in_cover"] = is_in_cover
    if is_shooting is not None:
        player_state["is_shooting"] = is_shooting
    if in_vehicle is not None:
        player_state["in_vehicle"] = in_vehicle

    raw_cw_detail = status.get("current_weapon_detail")
    if isinstance(raw_cw_detail, dict) and raw_cw_detail.get("name"):
        current_weapon_val: dict[str, Any] | str | None = {
            "name": str(raw_cw_detail["name"]),
            "ammo_loaded": _parse_optional_int(raw_cw_detail.get("ammo_loaded")),
            "ammo_max": _parse_optional_int(raw_cw_detail.get("ammo_max")),
            "ammo_in_case": _parse_optional_int(raw_cw_detail.get("ammo_in_case")),
            "ammo_total": _parse_optional_int(raw_cw_detail.get("ammo_total")),
        }
    elif isinstance(status.get("current_weapon"), str) and status["current_weapon"].strip():
        current_weapon_val = {"name": status["current_weapon"].strip()}
    else:
        current_weapon_val = None

    raw_weapons = status.get("weapons")
    weapons_val: list[dict[str, Any]] | None = None
    if isinstance(raw_weapons, list):
        cleaned_weapons = [
            {
                "name": str(w["name"]),
                "ammo_loaded": _parse_optional_int(w.get("ammo_loaded")),
                "ammo_total": _parse_optional_int(w.get("ammo_total")),
            }
            for w in raw_weapons[:10]
            if isinstance(w, dict) and w.get("name")
        ]
        if cleaned_weapons:
            weapons_val = cleaned_weapons

    frame_meta = _extract_valid_meta(raw_telemetry.get("meta"))
    return {
        "schema_version": "1.0",
        "game_id": "gta5",
        "timestamp": timestamp_iso,
        "source": {
            "adapter": "gtav_ai_copilot_bridge",
            "transport": "file_poll",
            "engine": "RAGE",
        },
        **({"meta": frame_meta} if frame_meta is not None else {}),
        "capabilities": {
            "position": pos is not None,
            "heading": heading is not None,
            "camera": False,
            "vitals": any(value is not None for value in (hp, max_hp, armor)),
            "objective": known_objective,
            "region": any(value is not None for value in (chapter, zone_id, zone_name, street_name)),
            "economy": cash is not None,
            "entities": bool(nearby_hostiles or interactables),
            "screen_capture": True,
        },
        "session": {
            "mode": "mission" if is_mission else "freeroam" if raw_telemetry.get("is_mission_active") is False else "story",
            "in_combat": in_combat_val,
            "in_cutscene": cutscene,
        },
        "region": {
            "chapter": chapter,
            "zone_id": zone_id,
            "zone_name": zone_name,
            "sub_zone": street_name,
        },
        "pose": {
            "position": pos,
            "heading_yaw_deg": heading,
            "coord_system": dict(GTA5_COORD_SYSTEM),
        },
        "vitals": {
            "health": hp,
            "max_health": max_hp,
            "health_ratio": round(health_ratio, 4) if health_ratio is not None else None,
            "extra": {"armor": armor} if armor is not None else None,
        },
        "objective": (
            {"current_id": objective_id, "current_text": objective_text}
            if known_objective
            else None
        ),
        "economy": {"currencies": {"cash": cash} if cash is not None else None},
        "entities": {
            "nearby_hostiles": nearby_hostiles or None,
            "nearby_interactables": interactables or None,
        },
        "extensions": {
            "mission_script": mission_script,
            "mission_key": mission_key,
            "is_cutscene_active": cutscene,
            "is_player_control_on": _parse_optional_bool(raw_telemetry.get("is_player_control_on")),
            "interior_id": _parse_optional_int(raw_telemetry.get("interior_id")),
            "vehicle_model": status.get("vehicle_model") if isinstance(status.get("vehicle_model"), str) else None,
            "vehicle_model_hash": _parse_optional_int(status.get("vehicle_model_hash")),
            "armor": armor,
            "current_weapon": current_weapon_val,
            "weapons": weapons_val,
            "player_state": player_state or None,
            "wanted_level": wanted_level,
            "in_vehicle": in_vehicle,
            "vehicle_name": veh_name,
            "vehicle_health_ratio": round(veh_hp_ratio, 4) if veh_hp_ratio is not None else None,
            "speed_mps": round(speed_mps, 2) if speed_mps is not None else None,
            **({"in_police_sight": _parse_optional_bool(status.get("in_police_sight"))} if "in_police_sight" in status else {}),
            "stars_flashing": _parse_optional_bool(status.get("stars_flashing")),
            "any_tyre_burst": any_tyre,
            "tyres_burst_count": tyre_cnt,
            "burst_wheel_ids": [{"name": str(wheel)} for wheel in burst_wheels[:12]] if burst_wheels is not None else None,
            "engine_health": _parse_optional_float(status.get("engine_health")),
            "is_vehicle_on_fire": _parse_optional_bool(status.get("is_vehicle_on_fire")),
            "is_vehicle_upside_down": _parse_optional_bool(status.get("is_vehicle_upside_down")),
            "is_dead": _parse_optional_bool(status.get("is_dead")),
            "gps_turn": _parse_optional_int(status.get("gps_turn")),
            "gps_dist_m": _parse_optional_float(status.get("gps_dist_m")),
            "protagonist": protagonist,
            "waypoint": waypoint,
        },
    }


def normalize_telemetry(
    telemetry: dict[str, Any] | None,
    explicit_threats: list[PoliceThreat] | None = None,
    *,
    telemetry_stale: bool = False,
) -> NormalizedTelemetry:
    """Normalize raw telemetry or TelemetryFrame v1.0 while keeping unknown values explicitly `None`."""
    if not telemetry:
        return NormalizedTelemetry(
            wanted_level=None,
            px=None,
            py=None,
            pz=None,
            heading_deg=None,
            in_vehicle=None,
            in_sight=None,
            health_ratio=None,
            armor_ratio=None,
            effective_health_ratio=None,
            vehicle_health_ratio=None,
            protagonist=None,
            zone_name=None,
            waypoint=None,
            threats=explicit_threats or [],
            telemetry_stale=telemetry_stale,
            telemetry_missing=True,
        )

    is_unified = "pose" in telemetry or "extensions" in telemetry or telemetry.get("schema_version") == "1.0"
    if is_unified:
        ext = telemetry.get("extensions") or {}
        pose = telemetry.get("pose") or {}
        pos = pose.get("position") or {}
        vitals = telemetry.get("vitals") or {}
        region = telemetry.get("region") or {}
        entities = telemetry.get("entities") or {}

        wanted_level = _parse_optional_int(ext.get("wanted_level"))
        veh_name_raw = ext.get("vehicle_name")
        parsed_veh_name, parsed_veh_hp = _parse_vehicle_name_and_hp(veh_name_raw)
        in_vehicle = _parse_optional_bool(ext.get("in_vehicle"))
        if in_vehicle is None:
            in_vehicle = _parse_in_vehicle(parsed_veh_name or veh_name_raw)

        veh_hp_ratio = _parse_optional_float(ext.get("vehicle_health_ratio"))
        if veh_hp_ratio is not None:
            veh_hp_ratio = max(0.0, min(1.0, veh_hp_ratio))
        elif parsed_veh_hp is not None:
            veh_hp_ratio = parsed_veh_hp
        elif isinstance(ext.get("vehicle_health"), (int, float)) and isinstance(ext.get("vehicle_max_health"), (int, float)):
            if float(ext["vehicle_max_health"]) > 0:
                veh_hp_ratio = max(0.0, min(1.0, float(ext["vehicle_health"]) / float(ext["vehicle_max_health"])))

        try:
            px, py, pz = float(pos["x"]), float(pos["y"]), float(pos["z"])
        except (KeyError, TypeError, ValueError):
            px = py = pz = None

        heading_deg = _parse_optional_float(pose.get("heading_yaw_deg"))
        health_ratio = _parse_optional_float(vitals.get("health_ratio"))
        if health_ratio is None:
            hp_v = _parse_optional_float(vitals.get("health"))
            max_v = _parse_optional_float(vitals.get("max_health"))
            if hp_v is not None and max_v is not None and max_v > 0:
                health_ratio = hp_v / max_v

        raw_armor = (vitals.get("extra") or {}).get("armor") if isinstance(vitals.get("extra"), dict) else None
        armor_ratio, effective_hp = _compute_armor_and_effective_hp(health_ratio, raw_armor)

        if explicit_threats is not None:
            threats = explicit_threats
        else:
            threats = _extract_threats_from_list(ext.get("police_threats") or entities.get("nearby_hostiles") or [])

        in_sight, stars_flashing = _resolve_in_sight(
            ext.get("in_police_sight"),
            ext.get("stars_flashing"),
            threats,
            explicit_null=("in_police_sight" in ext and ext.get("in_police_sight") is None),
        )
        speed_mps = _extract_speed_mps(ext, pose)
        tyres_burst_count = _parse_optional_int(ext.get("tyres_burst_count"))
        any_tyre_burst = _parse_optional_bool(ext.get("any_tyre_burst"))
        if any_tyre_burst is None and tyres_burst_count is not None:
            any_tyre_burst = tyres_burst_count > 0
        if tyres_burst_count is None and any_tyre_burst is True:
            tyres_burst_count = 1
        elif tyres_burst_count is None and any_tyre_burst is False:
            tyres_burst_count = 0

        burst_wheels = _parse_burst_wheel_ids(ext.get("burst_wheel_ids"))
        if tyres_burst_count is None and burst_wheels is not None:
            tyres_burst_count = len(burst_wheels)
            any_tyre_burst = tyres_burst_count > 0

        return NormalizedTelemetry(
            wanted_level=wanted_level,
            px=px,
            py=py,
            pz=pz,
            heading_deg=heading_deg,
            in_vehicle=in_vehicle,
            in_sight=in_sight,
            health_ratio=health_ratio,
            armor_ratio=armor_ratio,
            effective_health_ratio=effective_hp,
            vehicle_health_ratio=veh_hp_ratio,
            protagonist=_clean_protagonist(ext.get("protagonist")),
            zone_name=str(region.get("zone_name")) if region.get("zone_name") else None,
            waypoint=_extract_waypoint_xy(ext.get("waypoint")),
            threats=threats,
            stars_flashing=stars_flashing,
            speed_mps=speed_mps,
            any_tyre_burst=any_tyre_burst,
            tyres_burst_count=tyres_burst_count,
            burst_wheel_ids=burst_wheels,
            engine_health=_parse_optional_float(ext.get("engine_health")),
            is_vehicle_on_fire=_parse_optional_bool(ext.get("is_vehicle_on_fire")),
            is_vehicle_upside_down=_parse_optional_bool(ext.get("is_vehicle_upside_down")),
            gps_turn=_parse_optional_int(ext.get("gps_turn")),
            gps_dist_m=_parse_optional_float(ext.get("gps_dist_m")),
            telemetry_stale=telemetry_stale,
            telemetry_missing=False,
        )

    status = telemetry.get("player_status") or {}
    loc = telemetry.get("location") or {}
    wanted_level = _parse_optional_int(status.get("wanted_level"))
    if wanted_level is None:
        wanted_level = _parse_optional_int(telemetry.get("wanted_level"))

    veh_raw = status.get("vehicle")
    in_vehicle = _parse_in_vehicle(veh_raw)
    _, veh_hp_ratio = _parse_vehicle_name_and_hp(veh_raw)
    if veh_hp_ratio is None:
        veh_hp_ratio = _parse_optional_float(status.get("vehicle_health_ratio"))

    try:
        px, py, pz = float(loc["x"]), float(loc["y"]), float(loc["z"])
    except (KeyError, TypeError, ValueError):
        px = py = pz = None

    heading_deg = gta_heading_to_bearing(loc.get("heading"))
    hp = _parse_optional_float(status.get("hp"))
    max_hp = _parse_optional_float(status.get("max_hp"))
    health_ratio = (hp / max_hp) if (hp is not None and max_hp is not None and max_hp > 0) else None
    armor_ratio, effective_hp = _compute_armor_and_effective_hp(health_ratio, status.get("armor"))

    if explicit_threats is not None:
        threats = explicit_threats
    else:
        threats = _extract_threats_from_list(telemetry.get("nearby_police") or telemetry.get("police_threats") or [])

    in_sight, stars_flashing = _resolve_in_sight(
        status.get("in_police_sight"),
        status.get("stars_flashing"),
        threats,
        explicit_null=("in_police_sight" in status and status.get("in_police_sight") is None),
    )
    speed_mps = _extract_speed_mps(status, loc)
    tyres_burst_count = _parse_optional_int(status.get("tyres_burst_count"))
    any_tyre_burst = _parse_optional_bool(status.get("any_tyre_burst"))
    if any_tyre_burst is None and tyres_burst_count is not None:
        any_tyre_burst = tyres_burst_count > 0
    if tyres_burst_count is None and any_tyre_burst is True:
        tyres_burst_count = 1
    elif tyres_burst_count is None and any_tyre_burst is False:
        tyres_burst_count = 0

    burst_wheels = _parse_burst_wheel_ids(status.get("burst_wheel_ids"))
    if tyres_burst_count is None and burst_wheels is not None:
        tyres_burst_count = len(burst_wheels)
        any_tyre_burst = tyres_burst_count > 0

    return NormalizedTelemetry(
        wanted_level=wanted_level,
        px=px,
        py=py,
        pz=pz,
        heading_deg=heading_deg,
        in_vehicle=in_vehicle,
        in_sight=in_sight,
        health_ratio=health_ratio,
        armor_ratio=armor_ratio,
        effective_health_ratio=effective_hp,
        vehicle_health_ratio=veh_hp_ratio,
        protagonist=_clean_protagonist(telemetry.get("protagonist")),
        zone_name=str(loc.get("zone_name")) if loc.get("zone_name") else None,
        waypoint=_extract_waypoint_xy(telemetry.get("waypoint"), telemetry.get("active_objectives")),
        threats=threats,
        stars_flashing=stars_flashing,
        speed_mps=speed_mps,
        any_tyre_burst=any_tyre_burst,
        tyres_burst_count=tyres_burst_count,
        burst_wheel_ids=burst_wheels,
        engine_health=_parse_optional_float(status.get("engine_health")),
        is_vehicle_on_fire=_parse_optional_bool(status.get("is_vehicle_on_fire")),
        is_vehicle_upside_down=_parse_optional_bool(status.get("is_vehicle_upside_down")),
        gps_turn=_parse_optional_int(status.get("gps_turn")),
        gps_dist_m=_parse_optional_float(status.get("gps_dist_m")),
        telemetry_stale=telemetry_stale,
        telemetry_missing=False,
    )


def _threat_weight(kind: str, in_sight: bool | None) -> float:
    base = {
        "helicopter": 1.6,
        "cruiser": 1.2,
        "officer": 0.9,
        "hostile": 0.6,
    }.get(kind, 1.2)
    return base * 0.7 if in_sight is False else base


def _nearest_police_stats(norm: NormalizedTelemetry) -> tuple[float | None, bool, bool]:
    nearest: float | None = None
    has_sweep = False
    has_heli = (norm.wanted_level or 0) >= 3 or any(t.kind == "helicopter" for t in norm.threats)
    for t in norm.threats:
        if t.sweep_risk:
            has_sweep = True
        dist = t.dist
        if dist is None and norm.px is not None and norm.py is not None:
            dist = math.hypot(t.x - norm.px, t.y - norm.py)
        if dist is not None:
            if nearest is None or dist < nearest:
                nearest = dist
            if dist <= 65.0:
                has_sweep = True
    return nearest, has_sweep, has_heli


def compute_escape_bearing_deg(norm: NormalizedTelemetry) -> tuple[float, str] | None:
    """Compute a tactical away-from-police bearing (NOT a verified road route)."""
    if norm.px is None or norm.py is None or norm.heading_deg is None or not norm.threats:
        return None
    repulse_x = 0.0
    repulse_y = 0.0
    for t in norm.threats:
        dx = norm.px - t.x
        dy = norm.py - t.y
        dist = math.hypot(dx, dy)
        if dist < 1e-3 or dist > 600.0:
            continue
        weight = _threat_weight(t.kind, t.in_sight) / max(30.0, dist)
        repulse_x += (dx / dist) * weight
        repulse_y += (dy / dist) * weight
    if math.hypot(repulse_x, repulse_y) < 1e-6:
        return None
    bearing = compute_relative_bearing_deg_z_up(
        norm.px,
        norm.py,
        norm.heading_deg,
        norm.px + repulse_x * 100.0,
        norm.py + repulse_y * 100.0,
    )
    return round(bearing, 1), bearing_to_direction_label(bearing)


def _select_evasion_spots(
    norm: NormalizedTelemetry,
    spots: list[EvasionSpot],
    previous_spot_id: str | None,
    compromised_spot_ids: set[str] | None,
    has_heli: bool,
) -> tuple[tuple[EvasionSpot, float, float] | None, tuple[EvasionSpot, float, float] | None]:
    if norm.px is None or norm.py is None or norm.pz is None or norm.heading_deg is None:
        return None, None

    deep_cover_categories = {"subway_tunnel", "rail_tunnel", "road_tunnel", "parking_garage", "garage"}
    underground_categories = {"subway_tunnel", "rail_tunnel"}

    def _collect(max_distance: float) -> list[tuple[float, EvasionSpot, float, float]]:
        candidates: list[tuple[float, EvasionSpot, float, float]] = []
        for spot in spots:
            if spot.category == "mod_shop" or (spot.owner_protagonist and spot.owner_protagonist != norm.protagonist):
                continue
            if spot.requires_out_of_sight_vehicle and (not norm.in_vehicle or norm.in_sight is not False):
                continue
            if compromised_spot_ids and spot.spot_id in compromised_spot_ids:
                continue
            dx, dy, dz = spot.x - norm.px, spot.y - norm.py, spot.z - norm.pz
            distance = math.hypot(dx, dy)
            max_dz = 45.0 if spot.category in deep_cover_categories else 22.0
            if distance > max_distance or abs(dz) > max_dz:
                continue
            if any(math.hypot(spot.x - t.x, spot.y - t.y) <= 55.0 for t in norm.threats):
                continue

            bearing = compute_relative_bearing_deg_z_up(norm.px, norm.py, norm.heading_deg, spot.x, spot.y)
            dz_weight = 0.8 if spot.category in underground_categories else 2.5
            score = distance + abs(dz) * dz_weight + abs(bearing) * (0.35 if norm.in_vehicle else 0.1)
            if distance >= 1.0:
                for threat in norm.threats:
                    tx, ty = threat.x - norm.px, threat.y - norm.py
                    along = (dx * tx + dy * ty) / distance
                    if 0 < along < distance:
                        across = abs(dx * ty - dy * tx) / distance
                        score += max(0.0, 90.0 - across) * 4.5 * _threat_weight(threat.kind, threat.in_sight)
            if spot.category in underground_categories:
                score -= 110.0
            elif spot.category in ("road_tunnel", "parking_garage"):
                score -= 55.0
            if has_heli:
                score += -90.0 if spot.overhead_cover else 150.0
            if spot.spot_id == previous_spot_id:
                score -= 35.0
            candidates.append((score, spot, round(distance, 1), round(bearing, 1)))
        candidates.sort(key=lambda item: item[0])
        return candidates

    primary_dist = 450.0 if norm.in_vehicle else 220.0
    fallback_dist = 1400.0 if norm.in_vehicle else 600.0
    all_candidates = _collect(math.inf)
    if not all_candidates:
        return None, None

    nearby = [item for item in all_candidates if item[2] <= primary_dist and item[0] < primary_dist]
    if not nearby:
        nearby = [item for item in all_candidates if item[2] <= fallback_dist and item[0] < fallback_dist * 1.35]
    if not nearby:
        nearby = all_candidates

    _, p_spot, p_dist, p_bearing = nearby[0]
    primary = (p_spot, p_dist, p_bearing)

    backup: tuple[EvasionSpot, float, float] | None = None
    far_backup: tuple[EvasionSpot, float, float] | None = None
    near_backup: tuple[EvasionSpot, float, float] | None = None
    for _, c_spot, c_dist, c_bearing in all_candidates:
        if c_spot.spot_id == p_spot.spot_id:
            continue
        sep = math.hypot(c_spot.x - p_spot.x, c_spot.y - p_spot.y)
        if sep >= 120.0:
            far_backup = (c_spot, c_dist, c_bearing)
            break
        if near_backup is None:
            near_backup = (c_spot, c_dist, c_bearing)
    backup = far_backup or near_backup
    return primary, backup


def _select_nearby_cover(
    norm: NormalizedTelemetry,
    spots: list[EvasionSpot],
    previous_spot_id: str | None,
    compromised_spot_ids: set[str] | None,
    has_heli: bool,
) -> tuple[EvasionSpot, float, float] | None:
    primary, _ = _select_evasion_spots(norm, spots, previous_spot_id, compromised_spot_ids, has_heli)
    return primary


_HEX32_SESSION_RE = re.compile(r"[a-f0-9]{32}")


def request_mission_evasion_waypoint(
    session: str,
    x: float,
    y: float,
    *,
    waypoint_dir: Path | None = None,
) -> str:
    """Atomically write an in-game map waypoint request permitted during wanted evasion."""
    if not _HEX32_SESSION_RE.fullmatch(session):
        raise ValueError("Invalid waypoint session")
    token = uuid4().hex
    directory = waypoint_dir if waypoint_dir is not None else bridge_temp_dir(tempfile.gettempdir())
    destination = directory / f"sgg-waypoint-{session}.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(f".{token}.tmp")
    payload = {
        "id": token,
        "session": session,
        "created_ms": time.time_ns() // 1_000_000,
        "x": round(float(x), 3),
        "y": round(float(y), 3),
        "allow_mission": True,
        "explicit_request": True,
    }
    try:
        temp.write_text(json.dumps(payload, allow_nan=False), encoding="utf-8")
        temp.replace(destination)
    finally:
        temp.unlink(missing_ok=True)
    return token


def find_nearest_evasion_spot(
    px: float,
    py: float,
    pz: float,
    heading_deg: float,
    *,
    protagonist: str | None = None,
    in_vehicle: bool | None = True,
    threats: list[PoliceThreat] | None = None,
    spots: list[EvasionSpot] | None = None,
    exclude_spot_ids: set[str] | None = None,
) -> tuple[EvasionSpot, float, float] | None:
    """Locate the nearest reachable Story Mode evasion spot with distance and bearing."""
    pair = find_evasion_spot_pair(
        px,
        py,
        pz,
        heading_deg,
        protagonist=protagonist,
        in_vehicle=in_vehicle,
        threats=threats,
        spots=spots,
        exclude_spot_ids=exclude_spot_ids,
    )
    return pair[0]


def find_evasion_spot_pair(
    px: float,
    py: float,
    pz: float,
    heading_deg: float,
    *,
    protagonist: str | None = None,
    in_vehicle: bool | None = True,
    threats: list[PoliceThreat] | None = None,
    spots: list[EvasionSpot] | None = None,
    exclude_spot_ids: set[str] | None = None,
) -> tuple[tuple[EvasionSpot, float, float] | None, tuple[EvasionSpot, float, float] | None]:
    """Locate primary (#1) and backup (#2) reachable Story Mode evasion spots."""
    pool = spots if spots is not None else load_evasion_spots()
    if not pool:
        return None, None
    norm = NormalizedTelemetry(
        wanted_level=1,
        px=px,
        py=py,
        pz=pz,
        heading_deg=heading_deg,
        in_vehicle=in_vehicle,
        in_sight=False,
        health_ratio=None,
        armor_ratio=None,
        effective_health_ratio=None,
        vehicle_health_ratio=None,
        protagonist=protagonist,
        zone_name=None,
        waypoint=None,
        threats=threats or [],
    )
    primary, backup = _select_evasion_spots(norm, pool, None, exclude_spot_ids, has_heli=True)
    if primary is not None:
        return primary, backup

    ranked: list[tuple[float, EvasionSpot, float, float]] = []
    for spot in pool:
        if spot.category == "mod_shop" or (spot.owner_protagonist and protagonist and spot.owner_protagonist != protagonist):
            continue
        if exclude_spot_ids and spot.spot_id in exclude_spot_ids:
            continue
        dist = math.hypot(spot.x - px, spot.y - py)
        bearing = compute_relative_bearing_deg_z_up(px, py, heading_deg, spot.x, spot.y)
        ranked.append((dist, spot, round(dist, 1), round(bearing, 1)))
    ranked.sort(key=lambda item: item[0])
    if not ranked:
        return None, None
    p = ranked[0][1:]
    b = next((item[1:] for item in ranked[1:] if math.hypot(item[1].x - p[0].x, item[1].y - p[0].y) >= 120.0), None)
    if b is None and len(ranked) > 1:
        b = ranked[1][1:]
    return p, b


def nearest_shelter_guidance_from_frame(
    frame_or_dict: Any,
    *,
    waypoint_dir: Path | None = None,
    exclude_spot_ids: set[str] | None = None,
    allow_waypoint: bool = True,
    prefer_backup: bool = False,
    unverified_scope_note: bool = False,
) -> tuple[dict[str, Any], EvasionSpot, float, float, str | None] | None:
    """Resolve primary + backup shelter, optionally request in-game map waypoint, and format guidance."""
    if frame_or_dict is None:
        return None
    data = frame_or_dict.model_dump(mode="json") if hasattr(frame_or_dict, "model_dump") else frame_or_dict
    if not isinstance(data, dict):
        return None
    pose = data.get("pose") or {}
    pos = pose.get("position") or {}
    px = _parse_optional_float(pos.get("x"))
    py = _parse_optional_float(pos.get("y"))
    pz = _parse_optional_float(pos.get("z"))
    heading = _parse_optional_float(pose.get("heading_yaw_deg"))
    if px is None or py is None or pz is None or heading is None:
        return None
    ext = data.get("extensions") or {}
    primary, backup = find_evasion_spot_pair(
        px,
        py,
        pz,
        heading,
        protagonist=_clean_protagonist(ext.get("protagonist")),
        in_vehicle=_parse_optional_bool(ext.get("in_vehicle")),
        exclude_spot_ids=exclude_spot_ids,
    )
    if primary is None:
        return None
    if prefer_backup and backup is not None:
        spot, dist_m, bearing = backup
        alt_entry = primary
        title_prefix = "备选藏身点"
        lead_word = "备选"
        alt_word = "首选点"
    else:
        spot, dist_m, bearing = primary
        alt_entry = backup
        title_prefix = "最近藏身点"
        lead_word = "首选"
        alt_word = "备选点"
    dir_label = bearing_to_direction_label(bearing)
    session = ext.get("waypoint_session")
    wp_ready = ext.get("waypoint_ready") is True
    wp_token: str | None = None
    if allow_waypoint and wp_ready and isinstance(session, str) and _HEX32_SESSION_RE.fullmatch(session):
        try:
            wp_token = request_mission_evasion_waypoint(session, spot.x, spot.y, waypoint_dir=waypoint_dir)
        except (OSError, ValueError):
            wp_token = None
    if wp_token:
        wp_note = "已发送地图导航请求（待游戏回执确认）；也可先沿方向驶入遮蔽处等星标熄灭。"
    elif not allow_waypoint and unverified_scope_note:
        wp_note = "当前请求未校验有效游戏会话，仅提供方向指引，未写入地图导航。"
    elif not allow_waypoint:
        wp_note = "当前仅提供方向指引，未写入地图导航；如需设地图导航，请说「帮我导航到最近藏身点」或「换一个躲避点」。"
    else:
        wp_note = "请沿方向驶入遮蔽处等星标熄灭。"
    hint_tail = f"（{spot.entry_hint}）" if spot.entry_hint else ""
    alt_note = ""
    if alt_entry is not None:
        a_spot, a_dist, a_bearing = alt_entry
        alt_note = f" {alt_word}：{bearing_to_direction_label(a_bearing)}约 {a_dist:.0f} 米的「{a_spot.name}」。"
    hint_dict = {
        "game_id": "gta5",
        "title": f"{title_prefix} · {spot.name}",
        "body": f"推荐{lead_word}在{dir_label}约 {dist_m:.0f} 米的「{spot.name}」{hint_tail}。{wp_note}{alt_note}",
        "direction_deg": round(bearing, 1),
        "ttl_sec": 14,
    }
    return hint_dict, spot, dist_m, bearing, wp_token


def _format_wheel_ids_zh(wheel_ids: tuple[int, ...] | None) -> str:
    if not wheel_ids:
        return "未知轮位"
    names = {0: "左前", 1: "右前", 2: "左中", 3: "右中", 4: "左后", 5: "右后"}
    return "、".join(names.get(w, f"轮#{w}") for w in wheel_ids)


def _collect_evidence_and_uncertainties(
    norm: NormalizedTelemetry,
    nearest_police_m: float | None,
    approach_trend: str,
    lkp_distance_m: float | None,
    constraints: MissionEvasionConstraints,
) -> tuple[list[str], list[str]]:
    evidence: list[str] = []
    uncertainties: list[str] = []

    if norm.telemetry_missing:
        uncertainties.append("[未知] 未读取到有效遥测文件（可能未启用加载器或未进入故事模式）")
    elif norm.telemetry_stale:
        uncertainties.append("[未知] 遥测已超过 5 秒未更新，当前状态按保守策略处理")

    if not norm.telemetry_missing and (norm.px is None or norm.py is None):
        uncertainties.append("[未知] 缺少玩家实时世界坐标")

    if norm.wanted_level is not None:
        if norm.stars_flashing is True:
            evidence.append(f"[遥测] {norm.wanted_level} 星通缉，星标闪烁（警方搜索态）")
        elif norm.in_sight is True:
            evidence.append(f"[遥测] {norm.wanted_level} 星通缉，处于警方直接目击中")
        elif norm.in_sight is False:
            evidence.append(f"[遥测] {norm.wanted_level} 星通缉，暂无直接目击")
        else:
            evidence.append(f"[遥测] {norm.wanted_level} 星通缉")
            uncertainties.append("[未知] 缺少星标闪烁/警方视线状态")
    else:
        uncertainties.append("[未知] 未采集到通缉星级")

    if norm.in_vehicle is True:
        veh_parts = ["车内"]
        if norm.vehicle_health_ratio is not None:
            veh_parts.append(f"车血 {int(round(norm.vehicle_health_ratio * 100))}%")
        if norm.tyres_burst_count is not None:
            if norm.tyres_burst_count > 0:
                loc_txt = f"（{_format_wheel_ids_zh(norm.burst_wheel_ids)}）" if norm.burst_wheel_ids else ""
                veh_parts.append(f"爆胎 {norm.tyres_burst_count} 条{loc_txt}")
                if not norm.burst_wheel_ids:
                    uncertainties.append("[未知] 未提供具体爆胎轮位")
            else:
                veh_parts.append("轮胎完好")
        else:
            uncertainties.append("[未知] 未提供爆胎数量")
        if norm.speed_mps is not None:
            veh_parts.append(f"车速 {norm.speed_mps * 3.6:.0f} km/h")
        else:
            uncertainties.append("[未知] 未提供实时车速")
        if norm.is_vehicle_on_fire is True:
            veh_parts.append("车辆起火")
        if norm.is_vehicle_upside_down is True:
            veh_parts.append("车辆翻覆")
        evidence.append("[遥测] " + "，".join(veh_parts))
    elif norm.in_vehicle is False:
        evidence.append("[遥测] 当前处于步行状态")
    else:
        uncertainties.append("[未知] 无法确认当前在车内还是步行")

    if norm.threats:
        dist_txt = f"最近约 {nearest_police_m:.0f}m" if nearest_police_m is not None else "距离未明"
        trend_map = {"closing": "正在逼近", "opening": "正在拉开", "steady": "距离持平", "unknown": "趋势未明"}
        evidence.append(f"[遥测] 探测到 {len(norm.threats)} 个警力单位（{dist_txt}，{trend_map.get(approach_trend, '趋势未明')}）")
    else:
        uncertainties.append("[未知] 周边警力方位与距离未采集")

    if lkp_distance_m is not None:
        evidence.append(f"[状态追踪] 距上次被目击位置约 {lkp_distance_m:.0f}m")

    if constraints.preserve_vehicle:
        evidence.append(f"[任务约束] {constraints.preserve_vehicle_reason or '任务要求保留当前载具'}")

    uncertainties.append("[未知] 无周边道路拓扑、可用民用车及建筑物遮挡几何数据，请结合游戏小地图判断具体转向与掩体")
    return evidence, uncertainties


def _classify_phase(
    norm: NormalizedTelemetry,
    *,
    effective_speed: float | None,
    nearest_police_m: float | None,
    has_sweep: bool,
    was_searching: bool,
    constraints: MissionEvasionConstraints,
) -> EvasionPhase:
    if norm.telemetry_missing or norm.telemetry_stale or norm.wanted_level is None:
        return "telemetry_unavailable"
    if norm.wanted_level <= 0:
        return "clear"

    # Re-exposure interrupts searching immediately
    if was_searching and (norm.in_sight is True or norm.stars_flashing is False):
        return "re_exposed"

    if norm.in_vehicle is False:
        return "on_foot_evasion"

    if norm.in_vehicle is True:
        tyre_cnt = norm.tyres_burst_count
        veh_hp = norm.vehicle_health_ratio
        eng_hp = norm.engine_health
        critical_damage = (
            norm.is_vehicle_on_fire is True
            or norm.is_vehicle_upside_down is True
            or (tyre_cnt is not None and tyre_cnt >= 2)
            or (veh_hp is not None and veh_hp <= 0.25)
            or (eng_hp is not None and eng_hp <= 200.0)
        )
        drivable_damage = (
            not critical_damage
            and (
                (tyre_cnt is not None and tyre_cnt == 1)
                or (veh_hp is not None and veh_hp <= 0.55)
            )
        )
        if critical_damage:
            if (
                not constraints.preserve_vehicle
                and norm.is_vehicle_on_fire is not True
                and norm.is_vehicle_upside_down is not True
                and effective_speed is not None
                and effective_speed <= 9.5
                and not (norm.in_sight is True and nearest_police_m is not None and nearest_police_m <= 45.0)
            ):
                return "prepare_stop_and_exit"
            return "vehicle_critical"
        if drivable_damage:
            return "vehicle_damaged_drivable"

    # Searching vs breaking LOS vs actively tracked
    if norm.stars_flashing is True or (norm.in_sight is False and not has_sweep):
        return "police_searching"

    if norm.in_sight is True:
        if nearest_police_m is not None and nearest_police_m > 110.0 and not has_sweep:
            return "breaking_los"
        return "actively_tracked"

    # in_sight is None (unknown) -> conservative breaking_los
    return "breaking_los"


def _build_command_payload_tactical(
    arrow: str,
    banner_text: str,
    now_ms: int,
    bearing: float | None,
    gps_spot: EvasionSpot | None,
    ttl_ms: int = 3500,
) -> dict[str, Any]:
    if arrow in ("BAIL", "CAUTION"):
        color = [235, 75, 75, 225]
    elif arrow == "HOLD":
        color = [0, 200, 140, 215]
    else:
        color = [245, 165, 35, 215]
    return {
        "expires_at": now_ms + ttl_ms,
        "gps_target": {"x": gps_spot.x, "y": gps_spot.y, "z": gps_spot.z} if gps_spot else None,
        "hud_banner": {
            "arrow": arrow,
            "bearing_deg": bearing if arrow == "NAV" else None,
            "text": banner_text,
            "color": color,
        },
        "draw_3d_markers": [],
    }


def build_clear_command_payload(notification: str = "") -> dict[str, Any]:
    return {
        "expires_at": 0,
        "in_game_notification": notification,
        "gps_target": None,
        "hud_banner": None,
        "draw_3d_markers": [],
    }


def gtav_commands_path() -> Path:
    return bridge_temp_dir(tempfile.gettempdir()) / "gtav_ai_commands.json"


def write_gtav_commands_file(
    guidance: EvasionGuidance,
    commands_path: Path | None = None,
) -> Path | None:
    if not guidance.command_payload:
        return None
    if commands_path is None:
        commands_path = gtav_commands_path()
    commands_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = commands_path.with_name(f"{commands_path.name}.tmp")
    tmp_path.write_text(
        json.dumps(guidance.command_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp_path.replace(commands_path)
    return commands_path


def recommend_evasion(
    telemetry: dict[str, Any] | None,
    spots: list[EvasionSpot] | None = None,
    threats: list[PoliceThreat] | None = None,
    now_ms: int | None = None,
    previous_spot_id: str | None = None,
    hint_level: HintLevel = "direction",
    hud_ttl_sec: float = 5.0,
    speed_mps: float | None = None,
    compromised_spot_ids: set[str] | None = None,
    hold_cover_elapsed_sec: float | None = None,
    *,
    telemetry_stale: bool = False,
    constraints: MissionEvasionConstraints | None = None,
    was_searching: bool = False,
    searching_elapsed_sec: float | None = None,
    lkp_distance_m: float | None = None,
    approach_trend: str = "unknown",
    use_legacy_spot_navigation: bool = False,
) -> EvasionGuidance:
    """Produce real-time driving/on-foot guidance with optional legacy cover scoring."""
    active_constraints = constraints or MissionEvasionConstraints()
    norm = normalize_telemetry(telemetry, explicit_threats=threats, telemetry_stale=telemetry_stale)
    ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)

    effective_speed = speed_mps if speed_mps is not None else norm.speed_mps
    nearest_police_m, has_sweep, has_heli = _nearest_police_stats(norm)
    phase = _classify_phase(
        norm,
        effective_speed=effective_speed,
        nearest_police_m=nearest_police_m,
        has_sweep=has_sweep,
        was_searching=was_searching,
        constraints=active_constraints,
    )
    phase_label = PHASE_LABELS_ZH.get(phase, phase)
    evidence, uncertainties = _collect_evidence_and_uncertainties(
        norm, nearest_police_m, approach_trend, lkp_distance_m, active_constraints
    )

    if phase == "clear":
        return EvasionGuidance(
            wanted_level=0,
            phase="clear",
            phase_label=phase_label,
            primary_action="通缉已解除，回归当前任务或自由行驶。",
            rationale="通缉星级已归零。",
            avoid_actions=["避免再次冲撞警车或持武器引起新通缉"],
            reassess_triggers=["再次获得通缉星级时"],
            evidence=evidence,
            uncertainties=[],
            validity_sec=6.0,
            priority=10,
            short_instruction="当前未通缉，无需消星。",
            detail_instruction="通缉星级为 0。",
            hint_level=hint_level,
        )

    escape = compute_escape_bearing_deg(norm) if phase != "telemetry_unavailable" else None
    escape_bearing, escape_dir_label = escape or (None, None)
    searching_pressure = has_sweep or (nearest_police_m is not None and nearest_police_m <= 85.0) or approach_trend == "closing"
    just_lost = (searching_elapsed_sec is not None and searching_elapsed_sec < 7.0) or (
        lkp_distance_m is not None and lkp_distance_m < 70.0
    )
    foot_searching = phase == "on_foot_evasion" and norm.stars_flashing is True
    foot_pressure = has_sweep or (nearest_police_m is not None and nearest_police_m <= 70.0)
    cover = None
    backup_cover = None
    if (
        use_legacy_spot_navigation and spots and phase not in ("clear", "telemetry_unavailable")
        and not active_constraints.suppress_general_evasion
        and not active_constraints.preserve_allies
        and (norm.in_vehicle is True or not active_constraints.preserve_vehicle)
    ):
        cover, backup_cover = _select_evasion_spots(
            norm, spots, previous_spot_id, compromised_spot_ids, has_heli
        )
    cover_spot, cover_distance, nav_bearing = cover or (None, None, escape_bearing)
    backup_spot, backup_distance, backup_bearing = backup_cover or (None, None, None)
    direction_label = bearing_to_direction_label(nav_bearing) if nav_bearing is not None else None
    backup_dir_label = bearing_to_direction_label(backup_bearing) if backup_bearing is not None else None

    arrow = "NAV" if nav_bearing is not None else "NONE"
    holding_cover = bool(
        cover_spot is not None
        and cover_distance is not None
        and cover_distance <= cover_spot.trigger_radius_m
        and ((phase == "police_searching" and not searching_pressure) or (foot_searching and not foot_pressure))
    )
    if phase == "prepare_stop_and_exit" or (
        phase == "vehicle_critical" and (norm.is_vehicle_on_fire is True or norm.is_vehicle_upside_down is True)
    ):
        arrow = "BAIL"
    elif phase == "vehicle_critical":
        arrow = "CAUTION"
    elif holding_cover or (
        cover_spot is None and ((phase == "police_searching" and not (searching_pressure or just_lost)) or (foot_searching and not foot_pressure))
    ):
        arrow = "HOLD"

    if phase == "telemetry_unavailable":
        primary = "先观察游戏右上角星标是否闪烁，向小地图警车视线锥外的连续弯道或建筑后撤离。"
        rationale = "当前实时遥测缺失或已过期，不能凭猜测判断车损与警力距离。"
        avoid = ["不要盲目高速弃车", "不要在无遥测时误以为原地安全"]
        triggers = ["遥测恢复刷新", "确认星标进入闪烁或被重新目击"]
        short = primary
        validity = 3.0
        priority = 40
        banner = "遥测不足 · 保守避险"
    elif phase == "re_exposed":
        dir_tip = f"向战术远离方向（{escape_dir_label}，请以小地图实际道路为准）" if escape_dir_label else "立即向小地图警标反方向"
        if norm.in_vehicle is False:
            primary = f"已被重新目击！立刻{dir_tip}切入建筑拐角脱离视线，切勿原地停留。"
        else:
            primary = f"已被重新目击！立刻加速{dir_tip}拐过街区切断视线，不要继续停在原地。"
        rationale = "警方已重新确认你的位置，继续停留在原处会被迅速包围。"
        avoid = ["继续原地静止等待", "沿直线倒车或正面冲卡"]
        triggers = ["右上角星标重新开始闪烁", "车损恶化或血量过低"]
        short = primary
        validity = 2.5
        priority = 95
        banner = "再次暴露！立刻机动"
    elif phase == "vehicle_critical":
        if norm.is_vehicle_on_fire is True or norm.is_vehicle_upside_down is True:
            primary = "车辆起火/翻覆！立刻减速脱离车体并贴靠附近建筑掩体避险。"
            if active_constraints.preserve_vehicle:
                primary += "（警告：任务车辆濒临损毁，准备应对失败风险）"
            rationale = "起火或翻覆载具即将爆炸/彻底失去行动能力。"
            avoid = ["继续留在起火或翻覆车内"]
            triggers = ["成功下车进入步行状态", "进入安全掩体"]
            validity = 2.0
            priority = 98
            banner = "车辆危险！立即脱离"
        elif active_constraints.preserve_vehicle:
            primary = "任务要求保留此车！降低车速防失控，借建筑转角连续拐弯脱离警力直线视野。"
            rationale = f"{active_constraints.preserve_vehicle_reason or '任务绑定当前载具'}，不可直接弃车换乘。"
            avoid = ["擅自下车放弃任务载具", "高速急打方向导致翻车"]
            triggers = ["脱离直接视线（星标闪烁）", "车辆起火彻底损毁"]
            validity = 3.0
            priority = 85
            banner = "保车撤离！稳控切视线"
        elif effective_speed is not None and effective_speed >= 13.0:
            primary = "车辆严重受损但高速行驶中！先线性减速并靠向建筑遮挡侧，切勿高速直接跳车。"
            rationale = "高速跳车会触发硬直跌倒并严重掉血，易被近距警力集火。"
            avoid = ["高速时直接按 F 跳车", "在开阔直道停在警车枪线正前方"]
            triggers = ["车速降至可控低速（约 35 km/h 以下）", "脱离警车正面直线射击角度"]
            validity = 2.5
            priority = 90
            banner = "重损减速！禁高速跳车"
        elif norm.in_sight is True and nearest_police_m is not None and nearest_police_m <= 55.0:
            primary = "警力近距直视且载具重损！先借转角错开正面枪线并减速，找建筑遮挡后再准备下车。"
            rationale = "当前 55 米内有直视警力，直接原地停下下车极易在开门瞬间被击倒。"
            avoid = ["在警察正前方无遮挡停稳下车", "正面硬冲路障"]
            triggers = ["拐过建筑切出近距视线", "车速降稳"]
            validity = 2.5
            priority = 90
            banner = "近距受阻！切视线后减速"
        else:
            primary = "载具重损且机动性下降！靠向非警力一侧墙角或建筑阴影减速停稳，评估下车步行撤离。"
            rationale = "继续强行驾驶已受损车辆难以甩开追兵，需在受控状态下转入步行机动。"
            avoid = ["停在路中央开门", "持续空转轮胎暴露位置"]
            triggers = ["车速停稳", "安全下车转入步行状态"]
            validity = 3.0
            priority = 80
            banner = "重损控车！靠边准备下车"
        short = primary
    elif phase == "prepare_stop_and_exit":
        surv_hp = norm.effective_health_ratio if norm.effective_health_ratio is not None else norm.health_ratio
        if surv_hp is not None and surv_hp <= 0.40:
            primary = "车速已降稳，血量偏低：确认身旁有墙体/车体遮挡后再下车，下车即进掩体不要回身交火。"
        else:
            primary = "车速已降稳：在靠边遮挡处下车步行穿入建筑间小巷或院落，远离原车位置。"
        rationale = "原车已严重受损或暴露，低速靠边后转步行可利用窄通道摆脱警车追踪。"
        avoid = ["下车后站在原车旁或路中央", "未观察周围就直接横穿宽阔马路"]
        triggers = ["进入步行状态", "附近警察转向逼近当前车道"]
        short = primary
        validity = 3.0
        priority = 75
        banner = "减速就绪 · 遮挡下车"
    elif phase == "vehicle_damaged_drivable":
        tyre_cnt = norm.tyres_burst_count or 0
        wheel_txt = f"（{_format_wheel_ids_zh(norm.burst_wheel_ids)}）" if norm.burst_wheel_ids else ""
        if tyre_cnt == 1:
            primary = f"单轮爆胎{wheel_txt}但车辆仍可控！稳住油门减小急打方向幅度，先继续开车拐过路口脱离警察直接视线。"
            rationale = "单条爆胎时车身仍具防护与机动能力，贸然跳车反而失去掩护暴露在追击火力下。"
        else:
            primary = "车体中等受损但仍可行驶！减少碰撞并连续转向脱离警察直视，保持车体机动。"
            rationale = "当前尚无需立即弃车，先切出直接视线比盲目下车更安全。"
        avoid = ["仅因单轮爆胎就立刻高速弃车", "大幅度猛打方向导致连续甩尾撞墙"]
        if not active_constraints.preserve_vehicle:
            avoid.append("在警察直视范围内停车换车")
        triggers = ["再多一条轮胎爆胎或车血低于 25%", "成功脱离视线并降速至可控状态"]
        short = primary
        validity = 3.5
        priority = 65
        banner = "单轮受损仍可开 · 稳控切视线"
    elif phase == "on_foot_evasion":
        surv_hp = norm.effective_health_ratio if norm.effective_health_ratio is not None else norm.health_ratio
        dir_hint = f"朝战术远离方向（{escape_dir_label}，结合实际通路）" if escape_dir_label else "背离小地图警标方向"
        if norm.stars_flashing is True:
            if foot_pressure:
                primary = f"步行搜索态但警力逼近！贴建筑背光侧或翻越矮墙{dir_hint}静默转移，避开小地图扇形视线锥。"
            else:
                primary = "步行已脱离视线！贴近墙角、门廊或高层遮挡处保持静默观察小地图视线锥，勿轻易开枪。"
        else:
            hp_note = "生命较低，严禁正面交火！" if (surv_hp is not None and surv_hp <= 0.40) else "避免沿宽阔直路奔跑。"
            primary = f"步行被追击中！{hp_note}利用建筑拐角、院落与高低差{dir_hint}切断视线。"
            if has_heli:
                primary += "（高星有直升机，优先找有顶棚/屋檐遮挡处）"
        rationale = "步行目标体积小但缺乏装甲防护，利用建筑死角与垂直遮挡是切出视线的关键。"
        avoid = ["沿宽阔马路直线狂奔", "在被搜索期间主动开枪引警"]
        if active_constraints.preserve_vehicle:
            avoid.append("遗弃或远离任务指定载具过远")
        triggers = ["星标闪烁状态改变", "附近出现新的巡逻视线锥", "玩家肉眼确认视线外安全且任务允许的载具"]
        short = primary
        validity = 3.5
        priority = 70 if norm.in_sight is not False else 45
        banner = "步行避险 · 建筑死角脱线"
    elif phase == "police_searching":
        if searching_pressure:
            dir_hint = f"向战术远离方向（{escape_dir_label}，以实际道路为准）" if escape_dir_label else "向小地图视线锥空隙"
            primary = f"星标闪烁但警力正在靠近！不要原地停死，以中低速平稳{dir_hint}移出搜索扇区。"
            rationale = "警方仍会搜查最后目击区域并沿道路巡逻，警力逼近时必须主动让开巡逻路线。"
        elif just_lost:
            primary = "刚脱离视线（星标闪烁）！先温和离开最后目击点至少一个街区，再找建筑背面降低存在感。"
            rationale = "刚失联位置最容易被增援警车直接覆盖搜查。"
        else:
            primary = "已进入搜索态且周边压力较低！控制低车速或安静停靠视线盲区，紧盯小地图扇形视线锥按需微调。"
            rationale = "减少行驶声响和移动曝光，仅在巡逻视线锥扫来时平稳让位。"
        avoid = ["鸣笛、高速冲撞或主动开枪", "在警车视线锥扫向自己时静止不动"]
        if has_heli:
            avoid.append("停留在无顶棚遮挡的空旷地面（留意直升机探照/俯视）")
        triggers = ["警车距离缩短至 80 米内", "星标停止闪烁（重新暴露）", "通缉星级清零"]
        short = primary
        validity = 5.5
        priority = 35
        banner = "搜索态 · 避开小地图视线锥"
    elif phase == "breaking_los":
        dir_hint = f"战术远离方向为{escape_dir_label}（非道路路线，按实际路口切入）" if escape_dir_label else "优先切入横向支路或建筑群之间"
        primary = f"正在拉开警距！连续折向转向脱离警车正面朝向，{dir_hint}。"
        if has_heli:
            primary += "（注意 3 星+ 直升机视野，尽量避免长时间停在开阔道路）"
        rationale = "在星标转为闪烁前，必须先通过连续拐弯切断警方的直线视野与追踪路线。"
        avoid = ["在宽直主干道上和警车拼尾速", "倒车迎向追兵"]
        triggers = ["星标开始闪烁（转为搜索态）", "被近距包抄或载具受损"]
        short = primary
        validity = 3.5
        priority = 55
        banner = "切视线机动 · 连续转向"
    else:  # actively_tracked
        dir_hint = f"往战术远离方向（{escape_dir_label}，请依小地图路口转向）" if escape_dir_label else "往警标最少一侧的横向路口"
        if norm.in_vehicle is True:
            primary = f"{norm.wanted_level} 星直接目击追击中！保持车内机动，{dir_hint}连续拐弯切出警方视野。"
        else:
            primary = f"{norm.wanted_level} 星直接目击中！立刻贴建筑拐角向{escape_dir_label or '警力相反方向'}脱离直线视野。"
        if has_heli:
            primary += "（3 星+ 有直升机追踪，高机动变向并寻找有遮挡路段）"
        rationale = "车内机动与连续街区转弯能最快破坏警车和直升机的持续锁定。"
        avoid = ["在开阔路段突然下车", "直线行驶不做变向"]
        triggers = ["脱离视线使星标开始闪烁", "车辆爆胎或耐久大幅下降"]
        short = primary
        validity = 3.5
        priority = 70
        banner = f"{norm.wanted_level}星被目击 · 变向切视线"

    if cover_spot and phase not in ("vehicle_critical", "prepare_stop_and_exit"):
        backup_txt = (
            f" 备选②：{backup_dir_label}约 {backup_distance:.0f} 米「{backup_spot.name}」。"
            if backup_spot is not None and backup_dir_label is not None and backup_distance is not None
            else ""
        )
        if holding_cover:
            primary = f"已进入「{cover_spot.name}」掩蔽区内！保持隐蔽等待星标熄灭；若警方逼近立即撤离。{backup_txt}".strip()
        elif cover_distance is not None and cover_distance <= cover_spot.trigger_radius_m:
            primary = f"已接近「{cover_spot.name}」，往深处避开警车扇形视野！{backup_txt}".strip()
        else:
            primary = f"向{direction_label}的「{cover_spot.name}」靠近（约 {cover_distance:.0f} 米），借沿途拐角切断视线。{backup_txt}".strip()
        short = primary

    pack_tip = live_wanted_tip(norm, active_constraints, arrow, cover_spot.category if cover_spot else None)
    if pack_tip:
        tactic_id, tip_text = pack_tip
        rationale = f"{rationale}\n{tip_text}"
        evidence.append(f"[消星资料] wanted_escapes.json/{tactic_id}")

    if hint_level == "direction":
        detail = primary
    elif hint_level == "approach":
        detail = (
            f"【{phase_label}】{primary}\n"
            f"理由：{rationale}\n"
            f"避免：{'；'.join(avoid)}\n"
            f"重判条件：{'；'.join(triggers)}"
        )
    else:
        ev_txt = "；".join(evidence[:4]) if evidence else "无"
        un_txt = "；".join(uncertainties[:3]) if uncertainties else "无"
        detail = (
            f"【{phase_label}】{primary}\n"
            f"理由：{rationale}\n"
            f"避免：{'；'.join(avoid)}\n"
            f"重判条件：{'；'.join(triggers)}\n"
            f"证据：{ev_txt}\n"
            f"不确定性：{un_txt}\n"
            f"建议有效期：{validity:.1f} 秒"
        )

    cmd = {}
    if phase != "telemetry_unavailable":
        cmd = _build_command_payload_tactical(
            arrow, cover_spot.name if cover_spot else banner, ts_ms, nav_bearing,
            cover_spot if (cover_spot and norm.in_vehicle is True) else None,
        )
        if backup_spot is not None:
            cmd["backup_spot"] = {
                "spot_id": backup_spot.spot_id,
                "name": backup_spot.name,
                "x": backup_spot.x,
                "y": backup_spot.y,
                "z": backup_spot.z,
                "distance_m": backup_distance,
                "bearing_deg": backup_bearing,
                "direction_label": backup_dir_label,
            }
    hud_hint = {
        "game_id": "gta5",
        "hint_level": hint_level,
        "title": f"{norm.wanted_level or '?'}星 · {phase_label}",
        "body": detail,
        "direction_deg": nav_bearing if arrow == "NAV" else None,
        "ttl_sec": hud_ttl_sec,
        "source_ref": ("wanted_escapes.json" if pack_tip else "gtav_tactical_evasion_rules") if hint_level == "walkthrough" else None,
    }

    return EvasionGuidance(
        wanted_level=norm.wanted_level or 0,
        phase=phase,
        phase_label=phase_label,
        primary_action=primary,
        rationale=rationale,
        avoid_actions=avoid,
        reassess_triggers=triggers,
        evidence=evidence,
        uncertainties=uncertainties,
        validity_sec=validity,
        priority=priority,
        short_instruction=short,
        detail_instruction=detail,
        hint_level=hint_level,
        recommended_spot=cover_spot,
        backup_spot=backup_spot,
        distance_m=cover_distance if cover_spot else (round(nearest_police_m, 1) if nearest_police_m is not None else None),
        relative_bearing_deg=nav_bearing,
        direction_label=direction_label,
        backup_distance_m=backup_distance,
        backup_bearing_deg=backup_bearing,
        backup_direction_label=backup_dir_label,
        escape_bearing_deg=escape_bearing,
        escape_direction_label=escape_dir_label,
        hold_cover_elapsed_sec=round(searching_elapsed_sec, 1) if searching_elapsed_sec is not None else None,
        estimated_clear_remaining_sec=None,  # NEVER guarantee fixed countdown seconds
        command_payload=cmd,
        hud_hint=hud_hint,
        score_breakdown={},
    )


class EvasionTracker:
    """Stateful tick-level evasion tracker with hysteresis, prompt cooldown, and urgent preemption."""

    _URGENT_PHASES = {"clear", "re_exposed", "vehicle_critical", "telemetry_unavailable"}

    def __init__(
        self,
        spots: list[EvasionSpot] | None = None,
        compromised_ttl_ms: int = 20_000,
        *,
        hysteresis_ms: int = 1800,
        prompt_cooldown_ms: int = 2500,
    ) -> None:
        self.spots = spots if spots is not None else []
        self.compromised_ttl_ms = compromised_ttl_ms
        self.hysteresis_ms = hysteresis_ms
        self.prompt_cooldown_ms = prompt_cooldown_ms

        self.previous_spot_id: str | None = None
        self.last_phase: str = "clear"
        self._phase_since_ms: int = 0
        self._pending_phase: str | None = None
        self._pending_phase_since_ms: int = 0
        self._pending_ticks: int = 0
        self._last_prompt_change_ms: int = 0
        self._last_guidance: EvasionGuidance | None = None

        self._searching_since_ms: int | None = None
        self._last_seen_pos: tuple[float, float, float] | None = None
        self._last_pos: tuple[float, float, float] | None = None
        self._last_ts_ms: int | None = None
        self._last_in_vehicle: bool | None = None
        self.estimated_speed_mps: float | None = None
        self._police_dist_history: deque[tuple[int, float]] = deque(maxlen=6)
        self._compromised_until_ms: dict[str, int] = {}
        self._at_spot_exposed_since_ms: tuple[str, int] | None = None

    def mark_spot_compromised(self, spot_id: str, now_ms: int | None = None, duration_ms: int = 45_000) -> None:
        if not spot_id:
            return
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        self._compromised_until_ms[spot_id] = ts_ms + max(5_000, int(duration_ms))
        if self.previous_spot_id == spot_id:
            self.previous_spot_id = None
        if self._at_spot_exposed_since_ms and self._at_spot_exposed_since_ms[0] == spot_id:
            self._at_spot_exposed_since_ms = None

    def active_compromised_spot_ids(self, now_ms: int | None = None) -> set[str]:
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        self._compromised_until_ms = {
            sid: exp for sid, exp in self._compromised_until_ms.items() if exp > ts_ms
        }
        return set(self._compromised_until_ms.keys())

    def reset(self) -> None:
        self.previous_spot_id = None
        self.last_phase = "clear"
        self._phase_since_ms = 0
        self._pending_phase = None
        self._pending_phase_since_ms = 0
        self._pending_ticks = 0
        self._last_prompt_change_ms = 0
        self._last_guidance = None
        self._searching_since_ms = None
        self._last_seen_pos = None
        self._last_pos = None
        self._last_ts_ms = None
        self._last_in_vehicle = None
        self.estimated_speed_mps = None
        self._police_dist_history.clear()
        self._compromised_until_ms.clear()
        self._at_spot_exposed_since_ms = None

    def _update_velocity(self, norm: NormalizedTelemetry, ts_ms: int) -> float | None:
        if norm.speed_mps is not None:
            self.estimated_speed_mps = norm.speed_mps
        if norm.px is None or norm.py is None or norm.pz is None:
            return self.estimated_speed_mps
        curr_pos = (norm.px, norm.py, norm.pz)
        if norm.speed_mps is None and self._last_pos is not None and self._last_ts_ms is not None and ts_ms > self._last_ts_ms:
            dt_sec = (ts_ms - self._last_ts_ms) / 1000.0
            if 0.05 <= dt_sec <= 10.0:
                dist = math.sqrt(
                    (curr_pos[0] - self._last_pos[0]) ** 2
                    + (curr_pos[1] - self._last_pos[1]) ** 2
                    + (curr_pos[2] - self._last_pos[2]) ** 2
                )
                self.estimated_speed_mps = round(dist / dt_sec, 2)
        self._last_pos = curr_pos
        self._last_ts_ms = ts_ms
        return self.estimated_speed_mps

    def _update_approach_trend(self, nearest_dist: float | None, ts_ms: int) -> str:
        if nearest_dist is None:
            return "unknown"
        self._police_dist_history.append((ts_ms, nearest_dist))
        if len(self._police_dist_history) < 2:
            return "unknown"
        old_ts, old_d = self._police_dist_history[0]
        if (ts_ms - old_ts) < 350:
            return "unknown"
        delta = nearest_dist - old_d
        if delta <= -6.0:
            return "closing"
        if delta >= 6.0:
            return "opening"
        return "steady"

    def update(
        self,
        telemetry: dict[str, Any] | None,
        threats: list[PoliceThreat] | None = None,
        now_ms: int | None = None,
        hint_level: HintLevel = "direction",
        hud_ttl_sec: float = 5.0,
        *,
        telemetry_stale: bool = False,
        constraints: MissionEvasionConstraints | None = None,
        use_legacy_spot_navigation: bool = False,
    ) -> EvasionGuidance:
        ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
        norm = normalize_telemetry(telemetry, explicit_threats=threats, telemetry_stale=telemetry_stale)
        speed_mps = self._update_velocity(norm, ts_ms)
        nearest_dist, _, _ = _nearest_police_stats(norm)
        trend = self._update_approach_trend(nearest_dist, ts_ms)

        if norm.in_sight is True and norm.px is not None and norm.py is not None and norm.pz is not None:
            self._last_seen_pos = (norm.px, norm.py, norm.pz)

        lkp_dist: float | None = None
        if self._last_seen_pos is not None and norm.px is not None and norm.py is not None:
            lkp_dist = math.hypot(norm.px - self._last_seen_pos[0], norm.py - self._last_seen_pos[1])

        was_searching = (
            self.last_phase == "police_searching"
            and self._searching_since_ms is not None
            and (ts_ms - self._searching_since_ms) >= 1200
        )
        searching_elapsed = (
            max(0.0, (ts_ms - self._searching_since_ms) / 1000.0)
            if self._searching_since_ms is not None
            else None
        )

        # Auto-blacklist compromised/swarmed spots so the player always gets a fresh route
        self._compromised_until_ms = {
            sid: exp for sid, exp in self._compromised_until_ms.items() if exp > ts_ms
        }
        if (norm.wanted_level or 0) > 0 and self.previous_spot_id and self.spots:
            prev_spot = next((s for s in self.spots if s.spot_id == self.previous_spot_id), None)
            if prev_spot is not None:
                police_at_spot = any(math.hypot(prev_spot.x - t.x, prev_spot.y - t.y) <= 55.0 for t in norm.threats)
                player_dist_spot = (
                    math.hypot(prev_spot.x - norm.px, prev_spot.y - norm.py)
                    if norm.px is not None and norm.py is not None
                    else None
                )
                exposed_near_spot = (
                    player_dist_spot is not None
                    and player_dist_spot <= max(55.0, prev_spot.trigger_radius_m + 20.0)
                    and (norm.in_sight is True or self.last_phase == "re_exposed")
                )
                stayed_exposed = False
                if (
                    player_dist_spot is not None
                    and player_dist_spot <= prev_spot.trigger_radius_m
                    and norm.stars_flashing is False
                ):
                    if self._at_spot_exposed_since_ms and self._at_spot_exposed_since_ms[0] == prev_spot.spot_id:
                        stayed_exposed = (ts_ms - self._at_spot_exposed_since_ms[1]) >= 10_000
                    else:
                        self._at_spot_exposed_since_ms = (prev_spot.spot_id, ts_ms)
                else:
                    self._at_spot_exposed_since_ms = None
                if police_at_spot or exposed_near_spot or stayed_exposed:
                    self.mark_spot_compromised(prev_spot.spot_id, now_ms=ts_ms, duration_ms=35_000)

        candidate = recommend_evasion(
            telemetry=telemetry,
            spots=self.spots,
            threats=threats,
            now_ms=ts_ms,
            hint_level=hint_level,
            hud_ttl_sec=hud_ttl_sec,
            speed_mps=speed_mps,
            previous_spot_id=self.previous_spot_id,
            compromised_spot_ids=set(self._compromised_until_ms.keys()),
            telemetry_stale=telemetry_stale,
            constraints=constraints,
            was_searching=was_searching,
            searching_elapsed_sec=searching_elapsed,
            lkp_distance_m=lkp_dist,
            approach_trend=trend,
            use_legacy_spot_navigation=use_legacy_spot_navigation,
        )

        if candidate.phase == "clear":
            was_wanted = self.last_phase not in ("clear", "telemetry_unavailable")
            self.reset()
            if was_wanted:
                candidate.command_payload = build_clear_command_payload("通缉已解除")
            self._last_guidance = candidate
            return candidate

        # Hysteresis / preemption filter against rapid single-frame flip-flopping
        final = candidate
        locomotion_changed = (
            norm.in_vehicle is not None
            and self._last_in_vehicle is not None
            and norm.in_vehicle != self._last_in_vehicle
        )
        if self._last_guidance is not None and self.last_phase != "clear" and candidate.phase != self.last_phase:
            is_urgent_preempt = (
                locomotion_changed
                or candidate.phase in self._URGENT_PHASES
                or candidate.priority >= self._last_guidance.priority + 20
                or (self.last_phase == "telemetry_unavailable" and candidate.phase != "telemetry_unavailable")
            )
            if is_urgent_preempt:
                self._pending_phase = None
                self._pending_ticks = 0
            else:
                if self._pending_phase != candidate.phase:
                    self._pending_phase = candidate.phase
                    self._pending_phase_since_ms = ts_ms
                    self._pending_ticks = 1
                else:
                    self._pending_ticks += 1

                elapsed_pending = ts_ms - self._pending_phase_since_ms
                if elapsed_pending < self.hysteresis_ms and self._pending_ticks < 3:
                    # Keep previous phase/action to prevent frame-by-frame flicker
                    kept = self._last_guidance
                    final = EvasionGuidance(
                        wanted_level=candidate.wanted_level,
                        phase=kept.phase,
                        phase_label=kept.phase_label,
                        primary_action=kept.primary_action,
                        rationale=kept.rationale,
                        avoid_actions=list(kept.avoid_actions),
                        reassess_triggers=list(kept.reassess_triggers),
                        evidence=candidate.evidence,
                        uncertainties=candidate.uncertainties,
                        validity_sec=kept.validity_sec,
                        priority=kept.priority,
                        short_instruction=kept.short_instruction,
                        detail_instruction=kept.detail_instruction,
                        hint_level=hint_level,
                        recommended_spot=candidate.recommended_spot,
                        backup_spot=candidate.backup_spot,
                        distance_m=candidate.distance_m,
                        relative_bearing_deg=candidate.relative_bearing_deg,
                        direction_label=candidate.direction_label,
                        backup_distance_m=candidate.backup_distance_m,
                        backup_bearing_deg=candidate.backup_bearing_deg,
                        backup_direction_label=candidate.backup_direction_label,
                        escape_bearing_deg=candidate.escape_bearing_deg,
                        escape_direction_label=candidate.escape_direction_label,
                        hold_cover_elapsed_sec=candidate.hold_cover_elapsed_sec,
                        estimated_clear_remaining_sec=None,
                        command_payload=candidate.command_payload,
                        hud_hint=candidate.hud_hint,
                    )
                else:
                    self._pending_phase = None
                    self._pending_ticks = 0
        else:
            self._pending_phase = None
            self._pending_ticks = 0

        # Prompt text cooldown inside same phase so minor fluctuations don't spam HUD text
        if (
            self._last_guidance is not None
            and final.phase == self.last_phase
            and final.phase not in self._URGENT_PHASES
            and final.recommended_spot is None and self._last_guidance.recommended_spot is None
            and final.direction_label == self._last_guidance.direction_label
            and final.command_payload.get("hud_banner", {}).get("arrow")
            == self._last_guidance.command_payload.get("hud_banner", {}).get("arrow")
            and (ts_ms - self._last_prompt_change_ms) < self.prompt_cooldown_ms
            and final.primary_action != self._last_guidance.primary_action
        ):
            final.primary_action = self._last_guidance.primary_action
            final.short_instruction = self._last_guidance.short_instruction
            if hint_level == self._last_guidance.hint_level:
                final.detail_instruction = self._last_guidance.detail_instruction
                final.hud_hint = dict(self._last_guidance.hud_hint)

        if final.phase != self.last_phase or self._last_guidance is None:
            self._phase_since_ms = ts_ms
            self._last_prompt_change_ms = ts_ms
        elif final.primary_action != self._last_guidance.primary_action:
            self._last_prompt_change_ms = ts_ms

        if final.phase == "police_searching":
            if self._searching_since_ms is None:
                self._searching_since_ms = ts_ms
        else:
            self._searching_since_ms = None

        self.last_phase = final.phase
        self.previous_spot_id = final.recommended_spot.spot_id if final.recommended_spot else None
        self._last_guidance = final
        if norm.in_vehicle is not None:
            self._last_in_vehicle = norm.in_vehicle
        return final
