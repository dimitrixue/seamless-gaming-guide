from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import math
import re
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

import aiohttp

from core.adapter_base import BaseGameAdapter
from core.file_bridge import bridge_file_candidates
from core.interfaces import LocalAdvisory, safe_print
from core.models import (
    Capabilities,
    CoordSystem,
    EconomyState,
    HudHint,
    ObjectiveState,
    Pose,
    RegionState,
    SessionState,
    SourceInfo,
    TelemetryFrame,
    Vec3,
    VitalsState,
    validate_telemetry_dict,
)


from .curated_evasion import (
    CuratedEvasionRouter,
    DEFAULT_CURATED_ROUTES_PATH,
    RUNTIME_CURATED_ROUTES_PATH,
)
from .demo_routes import (
    CONTROL_STATE_PATH,
    CUSTOM_ROUTE_PATH,
    DEFAULT_ROUTE_PATH,
    LongStretchEscapeTracker,
)
from . import evasion_copilot
from .evasion_copilot import (
    _HEX32_SESSION_RE,
    _parse_optional_bool,
    _parse_optional_float,
    compute_relative_bearing_deg_z_up,
    request_mission_evasion_waypoint,
    to_unified_telemetry_frame,
)
from .mission_guidance import MissionCoordinator
from .rag_retriever import ASSASSINATION_KEYS, SCRIPT_TO_APPROACH, resolve_catalog_key, story_knowledge


GTA5_COORD_SYSTEM = CoordSystem(
    up_axis="z",
    handedness="right",
    unit="meter",
    yaw_zero="north_+y",
)


def _legacy_extension(value: Any) -> Any:
    def is_scalar(item: Any) -> bool:
        return isinstance(item, (str, bool)) or _parse_optional_float(item) is not None

    if isinstance(value, dict):
        scalars = {key: item for key, item in value.items() if is_scalar(item)}
        return dict(list(scalars.items())[:8]) or None
    if isinstance(value, list):
        return [{"name": item["name"]} for item in value[:12]
                if isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]]
    return value if is_scalar(value) else None


_PROTAGONIST_ZH = {
    "Michael": "麦克",
    "Franklin": "富兰克林",
    "Trevor": "崔佛",
}

# Verified coordinates from GTA V mission script armenian3.c (Complications / 节外生枝)
_MICHAEL_HOUSE_CENTER = (-813.29, 179.30, 71.08)
_MICHAEL_DRIVEWAY_GATE = (-846.16, 158.17, 65.73)
_MICHAEL_FRONT_WALL_CLIMB = (-836.50, 162.50, 68.50)
_ARMENIAN3_GARDENER = (-835.38, 184.72, 70.84)
_ARMENIAN3_GARDENER_TRUCK = (-800.18, 164.97, 70.53)
_ARMENIAN3_BATHROOM_WINDOW = (-802.73, 167.50, 77.58)
_ARMENIAN3_GARAGE_DOOR = (-806.28, 186.02, 72.62)
_ARMENIAN3_JIMMYS_SUV = (-811.15, 187.61, 71.47)
_SIMEON_SHOWROOM_WINDOW = (-56.13, -1097.60, 25.16)

# Verified coordinates from GTA V mission script jewelry_setup1.c (Casing the Jewel Store / 侦察珠宝店)
_VANGELICO_DOOR = (-631.96, -236.33, 38.21)
_VANGELICO_CENTER = (-623.00, -230.00, 38.05)
_VANGELICO_ONE_SHOT_SPOT = (-623.80, -231.20, 38.05)
_VANGELICO_ONE_SHOT_TARGET = (-621.00, -224.30, 39.80)
_VANGELICO_ROOF_STAIRS = (-593.59, -292.35, 40.69)
_VANGELICO_ROOF_MID = (-591.83, -291.39, 49.33)
_VANGELICO_ROOF_VANTAGE = (-625.88, -216.63, 58.43)
_VANGELICO_ROOF_VENT = (-622.43, -233.66, 58.17)
_GARMENT_FACTORY = (715.0, -975.0, 24.1)

_GENERIC_BLIP_NAMES = {"", "destination", "blip", "marker", "objective", "target", "waypoint"}
_BLIP_ROLE_DEFAULTS = {
    "Destination_Route": ("前往任务目标", "accent", 1),
    "Vehicle_Or_Item_Target": ("目标载具/物品", "warning", 2),
    "Enemy_Target": ("敌对目标", "danger", 3),
    "Ally_Target": ("队友/关键人物", "safe", 4),
}


def _format_l1_gold_only(briefing: str, mission_title: str | None = None) -> str:
    gold_items: list[str] = []
    other_lines: list[str] = []
    for raw_line in briefing.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("金牌："):
            rest = line.split("：", 1)[1]
            gold_items.extend(seg.strip() for seg in rest.split("；") if seg.strip())
        else:
            other_lines.append(line)
    if gold_items:
        rows = [f"★ 金牌：{item}" for item in gold_items]
    else:
        rows = other_lines or ([f"完成「{mission_title}」"] if mission_title else ["查看左侧金牌要求"])
    rows.append("继续切换下一层查看文字提示")
    return "\n".join(rows)


def _finite_xyz(entry: Any) -> tuple[float, float, float] | None:
    if not isinstance(entry, dict):
        return None
    x = _parse_optional_float(entry.get("x"))
    y = _parse_optional_float(entry.get("y"))
    z = _parse_optional_float(entry.get("z"))
    if x is None or y is None:
        return None
    if x == 0.0 and y == 0.0 and (z is None or z == 0.0):
        return None
    return x, y, (0.0 if z is None else z)


def _valid_objectives(raw: dict[str, Any], px: float, py: float, max_dist: float = 8000.0) -> list[tuple[dict[str, Any], float, float, float, float]]:
    items: list[tuple[dict[str, Any], float, float, float, float]] = []
    for obj in raw.get("active_objectives") or []:
        xyz = _finite_xyz(obj)
        if xyz is None:
            continue
        tx, ty, tz = xyz
        dist = math.hypot(tx - px, ty - py)
        if dist > max_dist:
            continue
        items.append((obj, tx, ty, tz, dist))
    return items


def _build_objective_nav(
    raw: dict[str, Any],
    frame: dict[str, Any],
    coord: Any,
    mission_key: str | None,
    *,
    inside_yard: bool = False,
    gardener_done: bool = False,
    jewelry_visited_store: bool = False,
    jewelry_visited_roof: bool = False,
    auto_waypoint_active: bool = False,
) -> dict[str, Any] | None:
    ext = frame.get("extensions") or {}
    if ext.get("is_cutscene_active") is True or ext.get("telemetry_stale") is True:
        return None
    pose = frame.get("pose") or {}
    pos = pose.get("position")
    heading = _parse_optional_float(pose.get("heading_yaw_deg"))
    if not isinstance(pos, dict) or heading is None:
        return None
    px = _parse_optional_float(pos.get("x"))
    py = _parse_optional_float(pos.get("y"))
    pz = _parse_optional_float(pos.get("z"))
    if px is None or py is None or pz is None:
        return None

    def make_nav(
        label: str,
        sub: str,
        tx: float,
        ty: float,
        tz: float | None,
        tone: str,
        dist_override: float | None = None,
        *,
        category_label: str = "目标",
        requires_request: bool = False,
        min_tier: int | None = None,
        map_waypoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        bearing = round(compute_relative_bearing_deg_z_up(px, py, heading, tx, ty), 1)
        dist_m = round(dist_override if dist_override is not None else math.hypot(tx - px, ty - py), 1)
        dz = (tz - pz) if tz is not None else 0.0
        vertical = "上层" if dz >= 2.5 else ("下层" if dz <= -2.5 else "")
        nav: dict[str, Any] = {
            "label": label,
            "sub": sub,
            "category_label": category_label,
            "bearing_deg": bearing,
            "distance_m": dist_m,
            "vertical": vertical,
            "tone": tone,
        }
        if requires_request:
            nav["requires_request"] = True
        if min_tier is not None:
            nav["min_tier"] = min_tier
        if map_waypoint is not None:
            nav["map_waypoint"] = map_waypoint
        return nav

    is_mission = raw.get("is_mission_active") is True
    objs = _valid_objectives(raw, px, py) if is_mission else []
    wanted = ext.get("wanted_level")
    # Passive wanted standby: never surface automatic evasion compass/spot or freeroam waypoint during pursuit.

    # 2. Precision stage-aware landmarks for Complications (armenian3 / 节外生枝)
    if is_mission and mission_key == "armenian3":
        enemies = [item for item in objs if item[0].get("role") == "Enemy_Target"]
        if enemies:
            _, tx, ty, tz, dist = min(enemies, key=lambda x: x[4])
            return make_nav("西米恩 · 格斗反击", "空格闪避后立刻反击，不受伤拿金牌", tx, ty, tz, "danger", dist, category_label="交战", min_tier=2)

        in_vehicle = ext.get("in_vehicle")
        veh_model = str(raw.get("vehicle_model") or "").upper()
        interior_id = int(raw.get("interior_id") or 0)
        dist_house = math.hypot(px - _MICHAEL_HOUSE_CENTER[0], py - _MICHAEL_HOUSE_CENTER[1])

        if in_vehicle is False and dist_house <= 85.0:
            if interior_id != 0:
                if pz >= 74.8:
                    return make_nav(
                        "下楼前往车库内门",
                        "保持潜行出浴室，经楼梯下到一楼大厅进车库",
                        *_ARMENIAN3_GARAGE_DOOR,
                        "accent",
                        category_label="潜行",
                        requires_request=True,
                        min_tier=2,
                    )
                if px > -807.2:
                    return make_nav(
                        "一楼车库内门",
                        "避开客厅厨房人员，从走廊内门进入车库",
                        *_ARMENIAN3_GARAGE_DOOR,
                        "accent",
                        category_label="潜行",
                        requires_request=True,
                        min_tier=2,
                    )
                veh_blips = [item for item in objs if item[0].get("role") == "Vehicle_Or_Item_Target" and item[4] <= 30.0]
                if veh_blips:
                    _, tx, ty, tz, dist = veh_blips[0]
                    return make_nav("吉米的黄色越野车", "上车倒出车库，开回西米恩车行", tx, ty, tz, "safe", dist, category_label="潜行", requires_request=True, min_tier=2)
                return make_nav("吉米的黄色越野车", "上车倒出车库，开回西米恩车行", *_ARMENIAN3_JIMMYS_SUV, "safe", category_label="潜行", requires_request=True, min_tier=2)

            dist_truck = math.hypot(px - _ARMENIAN3_GARDENER_TRUCK[0], py - _ARMENIAN3_GARDENER_TRUCK[1])
            dist_gardener = math.hypot(px - _ARMENIAN3_GARDENER[0], py - _ARMENIAN3_GARDENER[1])
            if pz >= 73.2 or (dist_truck <= 4.8 and pz >= 71.8):
                return make_nav(
                    "二楼敞开的浴室窗",
                    "沿低屋檐走到敞开窗户处翻进浴室",
                    *_ARMENIAN3_BATHROOM_WINDOW,
                    "safe",
                    category_label="潜行",
                    requires_request=True,
                    min_tier=2,
                )
            if not inside_yard and not gardener_done:
                return make_nav(
                    "车道旁矮墙（翻墙入口）",
                    "翻墙进院后按 Ctrl 潜行，先去西侧草坪击昏园丁拿金牌",
                    *_MICHAEL_FRONT_WALL_CLIMB,
                    "accent",
                    category_label="潜行",
                    requires_request=True,
                    min_tier=2,
                )
            if not gardener_done:
                return make_nav(
                    "巡逻园丁（背后潜行击昏 · 金牌）",
                    "按 Ctrl 潜行绕到园丁背后，按左键/R 无声击昏拿金牌",
                    *_ARMENIAN3_GARDENER,
                    "safe" if dist_gardener <= 4.5 else "danger",
                    dist_gardener,
                    category_label="潜行",
                    requires_request=True,
                    min_tier=2,
                )
            return make_nav(
                "园丁皮卡（爬车顶上屋檐）",
                "已过园丁！贴墙绕到侧院皮卡旁，爬车顶再上低屋檐",
                *_ARMENIAN3_GARDENER_TRUCK,
                "warning",
                category_label="潜行",
                requires_request=True,
                min_tier=2,
            )

        routes = [item for item in objs if item[0].get("role") == "Destination_Route"]
        shop_route = next(
            (item for item in routes if math.hypot(item[1] - _SIMEON_SHOWROOM_WINDOW[0], item[2] - _SIMEON_SHOWROOM_WINDOW[1]) <= 120.0),
            None,
        )
        if in_vehicle is True and (veh_model == "BJXL" or shop_route is not None):
            tx, ty, tz = (shop_route[1], shop_route[2], shop_route[3]) if shop_route else _SIMEON_SHOWROOM_WINDOW
            dist_shop = math.hypot(px - _SIMEON_SHOWROOM_WINDOW[0], py - _SIMEON_SHOWROOM_WINDOW[1])
            if dist_shop <= 140.0:
                return make_nav("西米恩车行橱窗（直接撞破）", "不要停车！直接开车冲破车行玻璃橱窗", tx, ty, tz, "warning", min_tier=2)
            return make_nav("驶向西米恩车行", "沿导航开回车行，到店前直接撞进展示玻璃", tx, ty, tz, "accent", min_tier=2)

        house_route = next(
            (item for item in routes if math.hypot(item[1] - _MICHAEL_DRIVEWAY_GATE[0], item[2] - _MICHAEL_DRIVEWAY_GATE[1]) <= 120.0),
            None,
        )
        if in_vehicle is True and house_route is not None:
            return make_nav(
                "前往麦克家（车道门外）",
                "驶至门外下车，从车道旁矮墙翻入潜行",
                house_route[1],
                house_route[2],
                house_route[3],
                "accent",
                house_route[4],
                min_tier=2,
            )

    # 2b. Precision photo vantage & rooftop landmarks for Casing the Jewel Store (jewelry_setup1 / 侦察珠宝店)
    if is_mission and mission_key == "jewelry_setup1":
        interior_id = int(raw.get("interior_id") or 0)
        in_vehicle = ext.get("in_vehicle")
        dist_store = math.hypot(px - _VANGELICO_CENTER[0], py - _VANGELICO_CENTER[1])
        dist_zone = math.hypot(px - (-610.0), py - (-255.0))
        wp_session = raw.get("source_session")
        can_wp = (
            raw.get("waypoint_ready") is True
            and isinstance(wp_session, str)
            and bool(_HEX32_SESSION_RE.fullmatch(wp_session))
        )

        def _l3_wp(tx: float, ty: float) -> dict[str, Any] | None:
            if not can_wp:
                return None
            return {"session": wp_session, "x": tx, "y": ty, "min_tier": 2}

        if interior_id != 0 and dist_store <= 25.0:
            dist_spot = math.hypot(px - _VANGELICO_ONE_SHOT_SPOT[0], py - _VANGELICO_ONE_SHOT_SPOT[1])
            if dist_spot > 2.8:
                return make_nav(
                    "金牌一拍三机位（店内中后部）",
                    "站到此机位后朝北侧墙角，一张拍齐键盘+摄像头+通风口",
                    *_VANGELICO_ONE_SHOT_SPOT,
                    "warning",
                    dist_spot,
                    min_tier=2,
                )
            return make_nav(
                "对准三处安防设施拍照",
                "右键拍照同框收入：警报键盘 + 上方摄像头 + 天花板通风口",
                *_VANGELICO_ONE_SHOT_TARGET,
                "safe",
                min_tier=2,
            )

        if interior_id == 0 and dist_zone <= 250.0 and ((pz >= 52.5) or (jewelry_visited_store and not jewelry_visited_roof)):
            if pz < 42.0:
                return make_nav(
                    "对面工地楼梯入口",
                    "过马路进斜对面施工通道，顺黄色楼梯上脚手架（切至 L3 发送地图导航请求）",
                    *_VANGELICO_ROOF_STAIRS,
                    "warning",
                    min_tier=2,
                    map_waypoint=_l3_wp(_VANGELICO_ROOF_STAIRS[0], _VANGELICO_ROOF_STAIRS[1]),
                )
            if pz < 52.5:
                return make_nav(
                    "上层天台通道",
                    "继续沿梯子与屋顶阶梯爬至高处天台",
                    *_VANGELICO_ROOF_MID,
                    "warning",
                    min_tier=2,
                    map_waypoint=_l3_wp(_VANGELICO_ROOF_MID[0], _VANGELICO_ROOF_MID[1]),
                )
            if math.hypot(px - _VANGELICO_ROOF_VANTAGE[0], py - _VANGELICO_ROOF_VANTAGE[1]) > 4.0:
                return make_nav(
                    "天台最佳拍摄机位",
                    "走到天台边缘拍摄点，准备俯拍对面珠宝店屋顶",
                    *_VANGELICO_ROOF_VANTAGE,
                    "accent",
                    min_tier=2,
                    map_waypoint=_l3_wp(_VANGELICO_ROOF_VANTAGE[0], _VANGELICO_ROOF_VANTAGE[1]),
                )
            return make_nav(
                "拍摄屋顶空调通风口",
                "朝箭头方向举相机放大，拍下灰色矩形空调通风口",
                *_VANGELICO_ROOF_VENT,
                "safe",
                min_tier=2,
            )

        if jewelry_visited_roof and in_vehicle is True:
            routes = [item for item in objs if item[0].get("role") == "Destination_Route"]
            if routes:
                _, tx, ty, tz, dist = min(routes, key=lambda x: x[4])
                return make_nav(
                    "返回莱斯特制衣厂（选方案）",
                    "推荐选「智取(Smart)」+ 黑客佩奇，收益最高",
                    tx,
                    ty,
                    tz,
                    "accent",
                    dist,
                    min_tier=2,
                )
            return make_nav(
                "返回莱斯特制衣厂（选方案）",
                "推荐选「智取(Smart)」+ 黑客佩奇，收益最高",
                *_GARMENT_FACTORY,
                "accent",
                min_tier=2,
            )

        if not jewelry_visited_store and (dist_store <= 120.0 or any(item[0].get("role") == "Destination_Route" and math.hypot(item[1] - _VANGELICO_DOOR[0], item[2] - _VANGELICO_DOOR[1]) <= 40.0 for item in objs)):
            return make_nav(
                "范吉利科珠宝店正门",
                "带好特制眼镜进店，先走中后部站位一拍三拿金牌",
                *_VANGELICO_DOOR,
                "accent",
                min_tier=2,
            )

    # 3. Generic mission objective selection across all missions (up to 8km)
    if is_mission and objs:
        def rank(item: tuple[dict[str, Any], float, float, float, float]) -> tuple[int, int, float]:
            obj, _, _, _, dist = item
            role = str(obj.get("role") or "")
            if role == "Enemy_Target" and dist <= 120.0:
                return (0, 0, dist)
            gps = 0 if obj.get("has_gps_route") else 1
            role_prio = _BLIP_ROLE_DEFAULTS.get(role, ("任务目标", "accent", 5))[2]
            return (gps + 1, role_prio, dist)

        best_obj, tx, ty, tz, dist = min(objs, key=rank)
        role = str(best_obj.get("role") or "")
        default_label, tone, _ = _BLIP_ROLE_DEFAULTS.get(role, ("任务目标", "accent", 5))
        raw_name = str(best_obj.get("name") or "").strip()
        label = default_label if raw_name.lower() in _GENERIC_BLIP_NAMES else f"{default_label} · {raw_name}"
        sub = "按绿色车辆/物品标记接近并交互" if role == "Vehicle_Or_Item_Target" else (
            "留意红点位置，依托掩体接战" if role == "Enemy_Target" else
            "跟随队友标记或保持安全距离" if role == "Ally_Target" else
            "沿实时指引方向前往任务标记"
        )
        return make_nav(
            label,
            sub,
            tx,
            ty,
            tz,
            tone,
            dist,
            category_label="交战" if role == "Enemy_Target" else "目标",
            min_tier=2,
        )

    # 4. Freeroam player map waypoint fallback (kept silent during active wanted pursuit until requested)
    if isinstance(wanted, int) and wanted > 0 and not is_mission:
        return None
    raw_wp = raw.get("waypoint")
    if isinstance(raw_wp, dict):
        wx = _parse_optional_float(raw_wp.get("x"))
        wy = _parse_optional_float(raw_wp.get("y"))
        wz = _parse_optional_float(raw_wp.get("z"))
        if wx is not None and wy is not None and not (wx == 0.0 and wy == 0.0):
            return make_nav("地图导航路点", "按方向前往已标记的地图路点", wx, wy, wz, "accent", category_label="路点")

    return None


def _extract_hud_status_parts(frame: dict[str, Any], coord: Any) -> dict[str, Any]:
    ext = frame.get("extensions") or {}
    protagonist_en = str(ext.get("protagonist") or "").title()
    protagonist_zh = _PROTAGONIST_ZH.get(protagonist_en, "")
    region = frame.get("region") or {}
    zone = region.get("zone_name") or region.get("sub_zone") or region.get("zone_id") or ""
    zone_str = str(zone).strip() if isinstance(zone, str) else ""
    in_vehicle = ext.get("in_vehicle")
    locomotion = "驾驶中" if in_vehicle is True else ("步行" if in_vehicle is False else "")
    wanted = ext.get("wanted_level")
    valid_wanted = type(wanted) is int and 0 <= wanted <= 5
    evasion_obj = coord.evasion if coord and getattr(coord, "evasion", None) else None
    evasion_phase = str(evasion_obj.phase or "") if evasion_obj else ""
    evasion_label = str(evasion_obj.phase_label or "").strip() if evasion_obj else ""
    return {
        "protagonist_en": protagonist_en,
        "protagonist_zh": protagonist_zh,
        "zone": zone_str,
        "locomotion": locomotion,
        "wanted": wanted if valid_wanted else None,
        "evasion_phase": evasion_phase,
        "evasion_label": evasion_label,
    }


def _build_hud_status_chips(frame: dict[str, Any], coord: Any) -> list[dict[str, Any]]:
    parts = _extract_hud_status_parts(frame, coord)
    chips: list[dict[str, Any]] = []
    if parts["protagonist_zh"]:
        chips.append({
            "text": parts["protagonist_zh"],
            "tone": parts["protagonist_en"].lower(),
            "emphasis": True,
        })
    if parts["zone"]:
        chips.append({
            "text": parts["zone"],
            "tone": "normal",
        })
    if parts["locomotion"]:
        chips.append({
            "text": parts["locomotion"],
            "tone": "muted",
        })
    wanted = parts["wanted"]
    if wanted is not None:
        is_pulsing = wanted > 0 and parts["evasion_phase"] in ("police_searching", "breaking_los")
        chips.append({
            "text": f"{wanted}星",
            "tone": "danger" if wanted > 0 else "muted",
            "meter": {
                "value": wanted,
                "max": 5,
                "filled": "★",
                "empty": "☆",
            },
            "pulse": is_pulsing,
        })
        if wanted > 0 and parts["evasion_label"]:
            chips.append({
                "text": parts["evasion_label"],
                "tone": "warning" if parts["evasion_phase"] in ("police_searching", "breaking_los") else "danger",
            })
    return chips


def _build_hud_status_and_accent(frame: dict[str, Any], coord: Any) -> tuple[str, str]:
    parts = _extract_hud_status_parts(frame, coord)
    protagonist_en = parts["protagonist_en"]
    protagonist_zh = parts["protagonist_zh"]
    zone = parts["zone"]
    locomotion = parts["locomotion"]
    wanted = parts["wanted"]
    is_wanted = wanted is not None and wanted > 0
    if is_wanted:
        evasion_phase = parts["evasion_label"]
        wanted_txt = f"{wanted}星" + (f" · {evasion_phase}" if evasion_phase else "")
    elif wanted == 0:
        wanted_txt = "0星"
    else:
        wanted_txt = ""
    status_line = " · ".join(filter(None, (protagonist_zh, zone, locomotion, wanted_txt))) or "在线遥测"

    if is_wanted:
        accent_key = "wanted"
    elif protagonist_zh:
        accent_key = protagonist_en.lower()
    elif frame.get("objective"):
        accent_key = "mission_gold"
    else:
        accent_key = "franklin"
    return status_line, accent_key


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = (_parse_optional_float(data.get(axis)) for axis in "xyz")
    if x is not None and y is not None and z is not None:
        return Vec3(x=x, y=y, z=z)
    return None


class Gta5Adapter(BaseGameAdapter):
    """Bridge locally exported Story Mode telemetry into the common frame."""

    game_id = "gta5"
    supports_voice_navigation = True

    @staticmethod
    def decode_legacy_telemetry(text: str) -> dict[str, Any] | None:
        """Only repair the old raw bridge's waypoint.z F2 formatting defect."""
        repaired, count = re.subn(r'("z"\s*:\s*)F2(?=\s*})', r'\g<1>null', text)
        if count != 1:
            return None
        try:
            payload = json.loads(repaired, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except ValueError:
            return None
        if not isinstance(payload, dict) or payload.get("adapter_game_id") != "gta5":
            return None
        raw = payload.get("raw")
        if not isinstance(raw, dict) or not isinstance(raw.get("location"), dict) or not isinstance(raw.get("player_status"), dict):
            return None
        wp = raw.get("waypoint")
        if not isinstance(wp, dict) or wp.get("z", "missing") is not None:
            return None
        # Ensure the replacement occurred in waypoint.z, not an unrelated nested object.
        expected = dict(raw)
        expected["waypoint"] = {**wp, "z": "__OLD_F2__"}
        marked = re.sub(r'("z"\s*:\s*)F2(?=\s*})', r'\g<1>"__OLD_F2__"', text)
        try:
            return payload if json.loads(marked).get("raw") == expected else None
        except ValueError:
            return None

    def navigation_side_effects_allowed(self, frame: TelemetryFrame | None) -> bool:
        if not self._has_valid_pose_and_heading(frame):
            return False
        ext = frame.extensions or {}
        sid = ext.get("waypoint_session") or ext.get("source_session")
        return bool(
            isinstance(sid, str) and _HEX32_SESSION_RE.fullmatch(sid)
            and (self._source_session is None or sid == self._source_session)
            and ext.get("telemetry_stale") is not True
            and not (frame.meta and frame.meta.error)
            and ext.get("is_cutscene_active") is not True
            and ext.get("waypoint_write_blocked_cutscene") is not True
            and ext.get("is_player_control_on") is not False
            and ext.get("is_dead") is not True
            and not (frame.vitals and frame.vitals.health is not None and frame.vitals.health <= 0)
            and not (frame.session and (frame.session.in_cutscene or frame.session.paused or frame.session.in_menu))
        )

    def __init__(
        self,
        source: Path | None = None,
        *,
        escape_route_path: Path | None = None,
        escape_state_path: Path | None = None,
        waypoint_dir: Path | None = None,
        curated_routes_path: Path | None = None,
        curated_custom_routes_path: Path | None = None,
    ) -> None:
        self.source = source
        self.coordinator = MissionCoordinator()
        self.escape_tracker = LongStretchEscapeTracker(
            route_path=escape_route_path or CUSTOM_ROUTE_PATH,
            default_route_path=DEFAULT_ROUTE_PATH,
            state_path=escape_state_path or CONTROL_STATE_PATH,
        )
        self.curated_evasion = CuratedEvasionRouter(
            default_path=curated_routes_path or DEFAULT_CURATED_ROUTES_PATH,
            custom_path=(
                curated_custom_routes_path
                if curated_custom_routes_path is not None
                else (None if curated_routes_path is not None else RUNTIME_CURATED_ROUTES_PATH)
            ),
        )
        self._waypoint_dir = waypoint_dir
        self._last_briefing: tuple[str, str | None] | None = None
        self._source_session: str | None = None
        self._legacy_session = uuid4().hex
        self._attempt = 0
        self._stock_task: str | None = None
        self._recent_stock: tuple[str, float] | None = None
        self._armenian3_inside_yard = False
        self._armenian3_near_gardener = False
        self._armenian3_gardener_done = False
        self._jewelry_visited_store = False
        self._jewelry_visited_roof = False
        self._last_demo_stage_push: tuple[str | None, int, str] | None = None
        self._last_escape_push: tuple[str, int] | None = None
        self._last_curated_stage_push: tuple[str, int] | None = None
        self._last_auto_evasion_wp: tuple[str, float, float, float] | None = None
        self._last_auto_wp_name: str | None = None
        self._last_recommended_spot_name: str | None = None
        self._last_evasion_wp_reminder: tuple[str, str] | None = None
        self._manual_shelter_override: tuple[Any, float, str | None, str | None] | None = None
        self._manual_excluded_spot_ids: set[str] = set()
        self._observed_auto_spot: tuple[str, str | None] | None = None
        self._observed_session: str | None = None
        self._pending_wp_session: str | None = None
        self._pending_wp_token: str | None = None
        self._confirmed_wp_token: str | None = None
        self._rejected_wp_token: str | None = None
        self._prev_stars_flashing: bool | None = None
        self._prev_evasion_phase: str | None = None
        self._curated_authorized_session: str | None = None
        self._wp_retry_count = 0
        self._wp_retry_last_mono = -1e9
        self._wp_retry_blocked = False
        self._wp_failed = False
        self._wp_target_matches = False
        self._spoken_voice_cue_id: str | None = None
        self._active_reroute_notice: tuple[int, str, str, str, str, str, str] | None = None

    def _clear_waypoint_authorizations(self, *, clear_exclusions: bool = False) -> None:
        self._curated_authorized_session = None
        self._wp_retry_count = 0
        self._wp_retry_blocked = False
        self._wp_failed = False
        self._wp_target_matches = False
        self._last_auto_evasion_wp = None
        self._last_auto_wp_name = None
        self._last_evasion_wp_reminder = None
        self._last_curated_stage_push = None
        self._spoken_voice_cue_id = None
        self._active_reroute_notice = None
        self._manual_shelter_override = None
        self._pending_wp_session = None
        self._pending_wp_token = None
        self._confirmed_wp_token = None
        self._rejected_wp_token = None
        if clear_exclusions:
            self.curated_evasion.reset(clear_history=True)
            self._manual_excluded_spot_ids.clear()
            self._observed_auto_spot = None
        else:
            self.curated_evasion.deactivate()

    def _sync_receipt(self, session: str | None, receipt: Any) -> None:
        if (
            self._wp_retry_blocked
            or not isinstance(receipt, str)
            or not self._pending_wp_token
            or not self._pending_wp_session
            or session != self._pending_wp_session
        ):
            return
        if receipt == f"sent:{self._pending_wp_token}":
            self._wp_failed = False
            self._confirmed_wp_token = self._pending_wp_token
            self._rejected_wp_token = None
        elif receipt == f"rejected:{self._pending_wp_token}":
            self._wp_failed = True
            self._rejected_wp_token = self._pending_wp_token
            self._confirmed_wp_token = None

    def _build_manual_override_nav(
        self,
        spot_ov: Any,
        ov_token: str | None,
        px_f: float,
        py_f: float,
        pz_f: float | None,
        hdg_f: float,
        *,
        backup_ov_txt: str = "",
    ) -> dict[str, Any]:
        dz_ov = (spot_ov.z - pz_f) if pz_f is not None else 0.0
        vert_ov = "上层" if dz_ov >= 2.5 else ("下层" if dz_ov <= -2.5 else "")
        if ov_token and self._confirmed_wp_token == ov_token:
            wp_prefix = "已设地图导航"
        elif ov_token and self._rejected_wp_token == ov_token:
            wp_prefix = "导航请求未生效"
        elif ov_token:
            wp_prefix = "已发送导航请求（待确认）"
        else:
            wp_prefix = "避险引导"
        return {
            "label": f"最近避险点 · {spot_ov.name}",
            "sub": (
                f"{wp_prefix}{backup_ov_txt}"
                if backup_ov_txt
                else f"{wp_prefix} · {(spot_ov.entry_hint or '驶入掩蔽处等星标熄灭')[:28]}"
            ),
            "spot_id": spot_ov.spot_id,
            "bearing_deg": round(compute_relative_bearing_deg_z_up(px_f, py_f, hdg_f, spot_ov.x, spot_ov.y), 1),
            "distance_m": round(math.hypot(spot_ov.x - px_f, spot_ov.y - py_f), 1),
            "vertical": vert_ov,
            "tone": "danger",
        }

    @staticmethod
    def _resolve_observed_auto_spot_id(frame: TelemetryFrame | None) -> str | None:
        if frame is None:
            return None
        ext = frame.extensions or {}
        direct_id = ext.get("evasion_recommended_spot_id")
        if isinstance(direct_id, str) and direct_id.strip():
            return direct_id.strip()
        nav = ext.get("hud_objective_nav")
        if isinstance(nav, dict):
            nav_sid = nav.get("spot_id")
            if isinstance(nav_sid, str) and nav_sid.strip():
                return nav_sid.strip()
            label = str(nav.get("label") or "").strip()
            for prefix in ("首选避险点 · ", "最近避险点 · "):
                if label.startswith(prefix):
                    spot_name = label[len(prefix):].strip()
                    if spot_name:
                        for candidate in evasion_copilot.load_evasion_spots():
                            if candidate.name == spot_name:
                                return candidate.spot_id
        return None

    def _waypoint_receipt_prefix(self) -> str:
        if self._wp_retry_blocked:
            return "地图自动恢复已取消"
        if self._pending_wp_token and self._confirmed_wp_token == self._pending_wp_token and self._wp_target_matches:
            return "已设地图导航"
        if self._pending_wp_token and self._confirmed_wp_token == self._pending_wp_token:
            return "当前地图目标未确认"
        if self._wp_failed or (self._pending_wp_token and self._rejected_wp_token == self._pending_wp_token):
            return "导航请求未生效"
        if self._pending_wp_token:
            return "已发送导航请求（待确认）"
        return ""

    def _observe_player_waypoint(self, ext: dict[str, Any]) -> None:
        """Check every incoming sample, before receipt handling or retry throttles."""
        self._wp_target_matches = False
        prev = self._last_auto_evasion_wp
        wp = ext.get("waypoint")
        if prev is None or not isinstance(wp, dict):
            return
        x, y = _parse_optional_float(wp.get("x")), _parse_optional_float(wp.get("y"))
        if x is None or y is None:
            return
        if math.hypot(x - prev[1], y - prev[2]) > 8.0:
            self._wp_retry_blocked = True
            self._confirmed_wp_token = None
            self._pending_wp_token = self._pending_wp_session = None
            self._rejected_wp_token = None
            self._wp_failed = True
        elif not self._wp_retry_blocked:
            self._wp_target_matches = True

    def _navigation_text(self, text: str, *, preview: bool = False) -> str:
        confirmed = not preview and self._waypoint_receipt_prefix() == "已设地图导航"
        if confirmed:
            return text
        return re.sub(r"(?:先)?(?:跟着|沿|跟随)?(?:地面)?紫线", "按引路人箭头指引", text)

    @staticmethod
    def _parse_interior_id(value: Any) -> int | None:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _extract_nearby_police(frame: TelemetryFrame | None) -> list[dict[str, Any]]:
        if frame is None:
            return []
        ext = frame.extensions or {}
        raw_pol = ext.get("nearby_police")
        if isinstance(raw_pol, list) and raw_pol:
            return [p for p in raw_pol if isinstance(p, dict)]
        entities = frame.entities
        hostiles = entities.nearby_hostiles if entities is not None else None
        if not hostiles:
            return []
        out: list[dict[str, Any]] = []
        for h in hostiles:
            pos = getattr(h, "position", None)
            if pos is None:
                continue
            item: dict[str, Any] = {"x": float(pos.x), "y": float(pos.y), "z": float(pos.z)}
            status = getattr(h, "status", None)
            if status == "in_sight":
                item["in_sight"] = True
            elif status == "lost":
                item["in_sight"] = False
            out.append(item)
        return out

    def _curated_voice_cue(self, state: Any) -> tuple[str, str] | None:
        notice = self._active_reroute_notice
        if (
            notice is not None
            and not state.arrived_final
            and notice[:3] == (self.curated_evasion.activation_seq, state.route.route_id, state.stage.stage_id)
        ):
            return notice[3], notice[4]
        text = (
            state.stage.arrived_voice_prompt
            if state.arrived_final and state.stage.arrived_voice_prompt
            else state.stage.voice_prompt
        )
        text = str(text or "").strip()
        if not text:
            return None
        if not state.arrived_final and re.search(r"已到达|已到|已抵达|静待消星|到达安全点", text):
            text = state.hud_body
        phase = "arrived" if state.arrived_final else "stage"
        cue_id = f"{self.game_id}:{self.curated_evasion.bound_session}:{self.curated_evasion.activation_seq}:{state.route.route_id}:{state.stage.stage_id}:{phase}"
        return cue_id, self._navigation_text(text)

    def _write_curated_stage(self, state: Any, ext: dict[str, Any], session: str | None, *, in_cutscene: bool) -> str | None:
        self._observe_player_waypoint(ext)
        if self.curated_evasion.degraded_reason:
            return None
        if not state.stage.write_map_waypoint:
            self._pending_wp_session = self._pending_wp_token = None
            self._confirmed_wp_token = self._rejected_wp_token = None
            return None
        if not session or session != self._curated_authorized_session or session != self.curated_evasion.bound_session:
            return None
        if in_cutscene or ext.get("is_cutscene_active") is True or ext.get("waypoint_write_blocked_cutscene") is True or ext.get("is_dead") is True or ext.get("telemetry_stale") is True:
            return None
        if ext.get("is_player_control_on") is False or ext.get("waypoint_ready") is not True:
            self._wp_failed = True
            return None
        if not _HEX32_SESSION_RE.fullmatch(session) or self._wp_retry_blocked:
            return None
        target = (session, round(state.stage.x, 1), round(state.stage.y, 1))
        prev = self._last_auto_evasion_wp
        changed = prev is None or prev[:3] != target
        now = time.monotonic()
        if changed:
            self._wp_retry_count = 0
            self._wp_failed = False
        else:
            if self._pending_wp_token and self._confirmed_wp_token != self._pending_wp_token and now - prev[3] >= 15.0:
                self._wp_failed = True
            if not self._wp_failed or self._wp_retry_count >= 2 or now - self._wp_retry_last_mono < 2.0:
                return self._pending_wp_token
        self._last_auto_evasion_wp = (*target, now)
        self._wp_retry_last_mono = now
        try:
            token = request_mission_evasion_waypoint(session, float(state.stage.x), float(state.stage.y), waypoint_dir=self._waypoint_dir)
        except (OSError, ValueError):
            self._wp_failed = True
            self._wp_retry_last_mono = now
            if not changed:
                self._wp_retry_count += 1
            return None
        if not changed:
            self._wp_retry_count += 1
        self._wp_retry_last_mono = now
        self._wp_failed = False
        self._last_auto_evasion_wp = (*target, now)
        self._last_auto_wp_name = state.stage.label
        self._pending_wp_session, self._pending_wp_token = session, token
        self._confirmed_wp_token = self._rejected_wp_token = None
        self._wp_target_matches = False
        return token

    def _apply_curated_evasion(
        self,
        ext_f: dict[str, Any],
        px: float | None,
        py: float | None,
        pz: float | None,
        heading: float | None,
        *,
        session: str | None,
        waypoint_ready: bool,
        wanted_level: int | None,
        in_cutscene: bool,
        interior_id: int | None = None,
        stars_flashing: bool | None = None,
        in_police_sight: bool | None = None,
        evasion_phase: str | None = None,
        nearby_police: Any = None,
    ) -> tuple[dict[str, Any] | None, bool]:
        if not self.curated_evasion.active:
            return None, False
        if in_cutscene:
            self.curated_evasion.deactivate()
            self._clear_waypoint_authorizations(clear_exclusions=False)
            return None, False
        if px is None or py is None or pz is None or heading is None:
            self.curated_evasion.invalidate_position()
            ext_f["hud_objective_nav"] = None
            ext_f.pop("proactive_voice_prompt", None)
            ext_f["proactive_voice_stage"] = "position-unavailable"
            ext_f["guidance_title"] = "位置暂不可用"
            for key in ("guidance_direction", "guidance_approach", "guidance_walkthrough", "guidance_reminder"):
                ext_f[key] = "等待位置恢复后按箭头指引前进，重新确认到点状态。"
            return None, False
        state = self.curated_evasion.evaluate(
            px,
            py,
            pz,
            heading,
            session=session,
            wanted_level=wanted_level,
            in_cutscene=in_cutscene,
            interior_id=interior_id,
            stars_flashing=stars_flashing,
            in_police_sight=in_police_sight,
            evasion_phase=evasion_phase,
            nearby_police=nearby_police,
        )
        if state is None:
            if self.curated_evasion.degraded_reason:
                ext_f["guidance_title"] = "临时机动 · 暂无安全候选"
                for key in ("guidance_direction", "guidance_approach", "guidance_walkthrough", "guidance_reminder"):
                    ext_f[key] = self.curated_evasion.degraded_reason
                ext_f["hud_objective_nav"] = None
                ext_f.pop("proactive_voice_prompt", None)
                ext_f["proactive_voice_stage"] = "degraded"
                self._pending_wp_session = self._pending_wp_token = None
                self._confirmed_wp_token = self._rejected_wp_token = None
                self._active_reroute_notice = None
                return None, False
            self._clear_waypoint_authorizations(clear_exclusions=True)
            return None, True

        if state.rerouted_reason == "respotted":
            cue_id = f"{self.game_id}:{session}:{self.curated_evasion.activation_seq}:{state.route.route_id}:{state.stage.stage_id}:respotted"
            cue_text = f"被警察再次发现了，马上撤离，改去{state.route.short_name}，先跟着导航走。"
            r_title = f"再次被发现 · 改去{state.route.short_name}"
            r_body = f"当前藏身点已暴露，已自动改道前往「{state.route.short_name}」，先跟着导航撤离。"
            self._active_reroute_notice = (
                self.curated_evasion.activation_seq,
                state.route.route_id,
                state.stage.stage_id,
                cue_id,
                cue_text,
                r_title,
                r_body,
            )
            self._spoken_voice_cue_id = None
            safe_print(
                f"[gta5-evasion] re-spotted! rerouting {state.previous_route_id} -> {state.route.route_id} "
                f"({state.route.short_name}) wanted={wanted_level} flashing={stars_flashing} "
                f"in_sight={in_police_sight} phase={evasion_phase}"
            )
        elif (
            self._active_reroute_notice is not None
            and (
                state.arrived_final
                or self._active_reroute_notice[:3]
                != (self.curated_evasion.activation_seq, state.route.route_id, state.stage.stage_id)
            )
        ):
            self._active_reroute_notice = None

        ext_f["waypoint_ready"] = waypoint_ready
        self._write_curated_stage(state, ext_f, session, in_cutscene=in_cutscene)
        confirmed = self._waypoint_receipt_prefix() == "已设地图导航"
        wp_prefix = self._waypoint_receipt_prefix() if state.stage.write_map_waypoint else ""
        if not confirmed:
            wp_prefix = (wp_prefix + " · " if wp_prefix else "") + "按引路人箭头指引"

        active_notice = self._active_reroute_notice
        eff_title = active_notice[5] if active_notice is not None else state.hud_title
        eff_body = active_notice[6] if active_notice is not None else state.hud_body
        safe_arrival = state.arrived_final and (wanted_level == 0 or (in_police_sight is not True and (stars_flashing is True or in_police_sight is False)))
        if state.arrived_final and not safe_arrival:
            eff_title = f"{state.route.short_name} · 已到达点位但仍被目击"
            eff_body = "已到达点位但仍被目击，注意遮蔽或准备撤离。"
        if self.curated_evasion.degraded_reason:
            eff_title, eff_body = "临时机动 · 暂无安全候选", self.curated_evasion.degraded_reason
        if not confirmed:
            eff_body = self._navigation_text(eff_body)
        nav = dict(state.nav)
        nav["tone"] = "safe" if safe_arrival else "danger"
        if not confirmed:
            nav["sub"] = self._navigation_text(str(nav.get("sub", "")))
        if active_notice is not None:
            nav["label"] = f"被发现改道 · {state.route.short_name}"
            ext_f["evasion_rerouted_reason"] = "respotted"
        else:
            ext_f.pop("evasion_rerouted_reason", None)
        if wp_prefix:
            nav["sub"] = f"{wp_prefix} · {nav.get('sub', '')}"[:48]
        ext_f["evasion_route_id"] = state.route.route_id
        ext_f["evasion_stage_id"] = state.stage.stage_id
        ext_f["evasion_stage_index"] = state.stage_index + 1
        ext_f["evasion_stage_total"] = state.total_stages
        ext_f["evasion_recommended_spot_id"] = state.stage.stage_id
        ext_f["guidance_title"] = eff_title
        ext_f["guidance_direction"] = eff_body
        ext_f["guidance_l1_gold"] = None
        ext_f["guidance_approach"] = eff_body
        ext_f["guidance_walkthrough"] = eff_body
        ext_f["guidance_bearing"] = state.bearing_deg
        ext_f["guidance_has_evidence"] = True
        ext_f["guide_tier_sticky"] = False
        cue = self._curated_voice_cue(state)
        ext_f["proactive_voice_context"] = f"{self.game_id}:{session}:{self.curated_evasion.activation_seq}"
        arrival_phase = "safe" if safe_arrival else ("exposed" if state.arrived_final else "approach")
        ext_f["proactive_voice_stage"] = f"{state.stage.stage_id}:{arrival_phase}"
        if state.arrived_final and not safe_arrival:
            cue = None
        if cue is not None:
            ext_f["proactive_voice_prompt"] = {"id": cue[0], "text": cue[1], "context": ext_f["proactive_voice_context"], "priority": "urgent" if active_notice is not None else "normal"}
        else:
            ext_f.pop("proactive_voice_prompt", None)
        cur_sig = (self.curated_evasion.activation_seq, state.route.route_id, state.stage_index, state.arrived_final, safe_arrival)
        if cur_sig != self._last_curated_stage_push:
            self._last_curated_stage_push = cur_sig
            ext_f["guidance_reminder_title"] = eff_title
            ext_f["guidance_reminder"] = eff_body
        if self.curated_evasion.degraded_reason:
            ext_f.pop("proactive_voice_prompt", None)
            return None, False
        return nav, False

    def observe_frame(self, frame: TelemetryFrame) -> None:
        """Sync session changes, cutscenes, receipt ownership, and active curated multi-stage evasion nav."""
        ext = frame.extensions or {}
        raw_sid = ext.get("waypoint_session") or ext.get("source_session")
        sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
        if sid is not None and sid != self._observed_session:
            if self._observed_session is not None:
                self.coordinator.evasion_tracker.reset()
                self._clear_waypoint_authorizations(clear_exclusions=True)
            self._observed_session = sid
        in_cutscene = ext.get("is_cutscene_active") is True or (
            frame.session is not None and frame.session.in_cutscene is True
        )
        if in_cutscene:
            self._clear_waypoint_authorizations(clear_exclusions=False)
        self._observe_player_waypoint(ext)
        self._sync_receipt(sid, ext.get("waypoint_receipt"))

        wanted_val = ext.get("wanted_level")
        if self.curated_evasion.active and not in_cutscene:
            if self._has_valid_pose_and_heading(frame):
                pos = frame.pose.position
                updated_ext = dict(ext)
                prev_reminder = updated_ext.get("guidance_reminder")
                nav_payload, just_cleared = self._apply_curated_evasion(
                    updated_ext,
                    float(pos.x),
                    float(pos.y),
                    float(pos.z),
                    float(frame.pose.heading_yaw_deg),
                    session=sid,
                    waypoint_ready=(ext.get("waypoint_ready") is True),
                    wanted_level=wanted_val if isinstance(wanted_val, int) and not isinstance(wanted_val, bool) else None,
                    in_cutscene=in_cutscene,
                    interior_id=self._parse_interior_id(ext.get("interior_id")),
                    stars_flashing=_parse_optional_bool(ext.get("stars_flashing")),
                    in_police_sight=_parse_optional_bool(ext.get("in_police_sight")),
                    evasion_phase=ext.get("evasion_phase") if isinstance(ext.get("evasion_phase"), str) else None,
                    nearby_police=self._extract_nearby_police(frame),
                )
                if just_cleared:
                    updated_ext["hud_objective_nav"] = None
                    updated_ext.pop("evasion_route_id", None)
                    updated_ext.pop("evasion_stage_id", None)
                    updated_ext.pop("evasion_stage_index", None)
                    updated_ext.pop("evasion_stage_total", None)
                    updated_ext.pop("proactive_voice_prompt", None)
                    if not updated_ext.get("guide_context_reset_hint"):
                        updated_ext["guide_context_reset_hint"] = {
                            "title": "通缉已解除 · 自由探索",
                            "body": "通缉已解除，追击已结束。可以继续自由探索，或打开地图选择下一个目的地。",
                        }
                    frame.extensions = updated_ext
                elif nav_payload is not None:
                    updated_ext["hud_objective_nav"] = nav_payload
                    frame.extensions = updated_ext
                    if updated_ext.get("guidance_reminder") and updated_ext.get("guidance_reminder") != prev_reminder:
                        adv = self.build_local_advisory(frame)
                        if adv is not None:
                            updated_ext["local_advisory"] = adv.model_dump(exclude_none=True)
                            frame.extensions = updated_ext
                else:
                    updated_ext["hud_objective_nav"] = None
                    frame.extensions = updated_ext
            else:
                self._apply_curated_evasion(frame.extensions, None, None, None, None,
                    session=sid, waypoint_ready=False, wanted_level=wanted_val, in_cutscene=False)
            return

        if self._manual_shelter_override is None and not in_cutscene:
            auto_spot_id = self._resolve_observed_auto_spot_id(frame)
            if auto_spot_id:
                self._observed_auto_spot = (auto_spot_id, sid)
            elif isinstance(wanted_val, int) and not isinstance(wanted_val, bool) and wanted_val == 0:
                self._observed_auto_spot = None

        if self._manual_shelter_override is None or in_cutscene:
            return
        spot_ov, exp_mono, ov_token, ov_session = self._manual_shelter_override
        if ov_session and sid and ov_session != sid:
            self._manual_shelter_override = None
            return
        if time.monotonic() > exp_mono:
            self._manual_shelter_override = None
            return
        if not (isinstance(wanted_val, int) and not isinstance(wanted_val, bool) and wanted_val > 0):
            return
        if not self._has_valid_pose_and_heading(frame):
            return
        pos = frame.pose.position
        px_f, py_f, pz_f = float(pos.x), float(pos.y), float(pos.z)
        hdg_f = float(frame.pose.heading_yaw_deg)
        ov_compromised = any(
            isinstance(p, dict)
            and isinstance(p.get("x"), (int, float))
            and isinstance(p.get("y"), (int, float))
            and math.hypot(spot_ov.x - float(p["x"]), spot_ov.y - float(p["y"])) <= 55.0
            for p in (ext.get("nearby_police") or [])
        )
        if math.hypot(spot_ov.x - px_f, spot_ov.y - py_f) <= 25.0 and ext.get("in_police_sight") is True:
            ov_compromised = True
        if ov_compromised:
            self.coordinator.evasion_tracker.mark_spot_compromised(spot_ov.spot_id)
            self._manual_excluded_spot_ids.add(spot_ov.spot_id)
            self._manual_shelter_override = None
            return
        existing_nav = ext.get("hud_objective_nav")
        backup_ov_txt = ""
        if isinstance(existing_nav, dict) and spot_ov.name in str(existing_nav.get("label") or ""):
            existing_sub = str(existing_nav.get("sub") or "")
            idx = existing_sub.find(" · 备选②:")
            if idx >= 0:
                backup_ov_txt = existing_sub[idx:]
        nav_payload = self._build_manual_override_nav(
            spot_ov,
            ov_token,
            px_f,
            py_f,
            pz_f,
            hdg_f,
            backup_ov_txt=backup_ov_txt,
        )
        frame.extensions = {**ext, "hud_objective_nav": nav_payload}

    @staticmethod
    def _has_valid_pose_and_heading(frame: TelemetryFrame | None) -> bool:
        if frame is None or frame.pose is None or frame.pose.position is None:
            return False
        pos = frame.pose.position
        hdg = frame.pose.heading_yaw_deg
        if hdg is None or not math.isfinite(float(hdg)):
            return False
        return all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))
            for v in (pos.x, pos.y, pos.z)
        )

    @staticmethod
    def _normalize_evasion_asr_text(cleaned: str) -> str:
        """Normalize common offline Chinese ASR homophones for GTA V wanted-evasion phrases."""
        replacements = (
            ("被统计", "被通缉"),
            ("被通鸡", "被通缉"),
            ("被同级", "被通缉"),
            ("被通机", "被通缉"),
            ("被通气", "被通缉"),
            ("被通牢", "被通缉"),
            ("被冲击", "被通缉"),
            ("被终极", "被通缉"),
            ("被通牵", "被通缉"),
            ("通牵", "通缉"),
            ("终极了", "通缉了"),
            ("通鸡", "通缉"),
            ("通牢", "通缉"),
            ("小星", "消星"),
            ("消心", "消星"),
            ("销星", "消星"),
            ("肖星", "消星"),
            ("晓星", "消星"),
            ("笑星", "消星"),
            ("消兴", "消星"),
            ("消行", "消星"),
            ("削星", "消星"),
            ("帮我相信", "帮我消星"),
            ("给我相信", "给我消星"),
            ("去相信", "去消星"),
            ("网友消息", "帮我消星"),
            ("甩井", "甩警"),
            ("闭险点", "避险点"),
            ("地跌", "地铁"),
            ("施工洞", "施工隧道"),
            ("帮我消息", "帮我消星"),
            ("消消息", "消星"),
            ("降声", "藏身"),
            ("藏分", "藏身"),
            ("藏神", "藏身"),
            ("藏生", "藏身"),
            ("藏声", "藏身"),
            ("藏升", "藏身"),
            ("藏身店", "藏身点"),
            ("藏身地", "藏身点"),
            ("避险店", "避险点"),
            ("躲避店", "躲避点"),
            ("消星店", "消星点"),
            ("小时候都曾停车场", "小首尔多层停车场"),
            ("小时候多层停车场", "小首尔多层停车场"),
        )
        out = cleaned
        for wrong, right in replacements:
            if wrong in out:
                out = out.replace(wrong, right)
        return out

    @staticmethod
    def _evasion_query_guard(question: str) -> str | None:
        text = re.sub(r"\s+", "", question.casefold())
        if re.search(r"不要|别(?!的)|不需要|不想|不用|无需|没有被通缉|没被通缉|取消|不换|不去|不消|不导航", text):
            return "reject"
        if re.search(r"惩罚|什么后果|为什么|有什么影响|多久|几分钟|多长时间|多少秒|几秒|多少分钟|是什么意思|有什么区别|武器店|换车|换枪|换武器|换角色|切枪|切换武器|切角色|换衣服|切换视角|换电台|躲避点是什么|消星点是什么|避险点是什么|藏身点是什么|怎么设置导航|掩体怎么用|使用掩体|收集点|收集品|碎片|股票|暗杀", text):
            return "information"
        if re.search(r"在哪里|在哪儿|在哪|什么位置|是什么|怎么用", text):
            return "preview"
        return None

    @staticmethod
    def _classify_shelter_intent(
        question: str,
        *,
        wanted_level: int | None = None,
    ) -> tuple[Literal["none", "find", "backup", "switch"], bool]:
        """Classify shelter/evasion queries into (mode, allow_waypoint); read-only inquiries never authorize writes."""
        raw_cleaned = re.sub(r"[\s，,。\.！!？\?：:；;、\"'“”‘’（）()\[\]【】]+", "", question.casefold())
        if not raw_cleaned:
            return "none", False
        cleaned = Gta5Adapter._normalize_evasion_asr_text(raw_cleaned)
        guard = Gta5Adapter._evasion_query_guard(cleaned)
        if guard in ("reject", "information"):
            return "none", False
        if guard == "preview":
            return ("find", False) if re.search(r"藏身|避险|消星|躲避|停车|车库|隧道|地铁|下水道|阿尔塔|卡森|军团广场|小首尔", cleaned) else ("none", False)

        # Reject negated, meta, and non-evasion mechanic queries upfront.
        if re.search(r"(?:不要|别|不想|不用|无需|取消)(?:再)?(?:设置|设|开|开启|导航|去|找|换|消星|避险|躲避|藏身)", cleaned):
            return "none", False
        if re.search(r"(?:使用掩体|掩体怎么用|躲避点是什么|消星点是什么|怎么设置导航|收集点|收集品|碎片|股票|暗杀)", cleaned):
            return "none", False

        shelter_noun = r"(?:藏身点|避险点|躲避点|消星点|藏身处|避险处|躲避处|躲避隧道|消星隧道|安全隧道|避险隧道|掩蔽点|藏身|躲藏)"
        spot_noun = r"(?:地下停车库|地下停车场|停车库|停车场|排洪水道|排洪涵洞|河道|下水道|水道|地铁洞口|地铁隧道|地铁口|车库)"
        nav_noun = r"(?:避险导航|藏身导航|躲避导航|消星导航)"

        # Read-only BACKUP inquiries FIRST (MUST NOT write waypoint or mutate exclusions)
        backup_readonly_patterns = (
            r"^(?:请问)?(?:还有什么|有什么|看看|看下|查一下)?备选(?:躲避点|藏身点|避险点|消星点|点)(?:在哪|在哪里|在哪儿|是什么|吗)?$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in backup_readonly_patterns):
            return "backup", False

        # Read-only FIND inquiries BEFORE flexible triggers (MUST NOT write waypoint or mutate exclusions)
        find_readonly_patterns = (
            rf"^(?:请问|现在|我现在)?(?:最近的?|附近的?){shelter_noun}(?:在哪|在哪里|在哪儿|怎么走|方向|是什么)?$",
            r"^(?:我现在|现在|请问)?(?:去哪|去哪里|去哪儿|往哪|往哪里)(?:躲|藏|躲避|消星|甩警|避险)$",
            rf"^(?:请|帮我|给我|请问)?(?:推荐|指一下|指引|查一下|看看)(?:一下)?(?:最近的?|附近的?|一个)?{shelter_noun}$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in find_readonly_patterns):
            return "find", False
        if re.fullmatch(r"藏身点|避险点|躲避点|消星点|逃跑路线", cleaned):
            return "find", False

        # Imperative waypoint-write SWITCH commands (flexible to handle natural ASR fillers)
        if re.search(
            rf"(?:换|切|改去|改到)(?:一下|一换|成)?(?:到)?(?:一个|个|下个|下一个|另一个|不同|别的|其他)?(?:备选|地方|{shelter_noun}|{spot_noun}|点)",
            cleaned,
        ) or re.search(
            rf"(?:下一个|下个|另一个|别的|其他)(?:一个)?(?:备选|地方|{shelter_noun}|{spot_noun}|点)",
            cleaned,
        ) or re.search(r"(?:换一个|换个)(?:地方)?(?:躲|藏|消星)", cleaned) or re.search(
            r"(?:设|设置|导航到|导航去|带我去)备选(?:躲避点|藏身点|避险点|消星点|点)", cleaned
        ):
            return "switch", True

        # Natural voice/text evasion activation & waypoint-write commands (flexible & tolerant of ASR fillers)
        has_evade_action = bool(
            re.search(
                r"(?:消星|消一下星|消个星|把星消|掉星|去警星|清警星|甩掉警察|甩开警察|甩警|甩掉警车|甩开警车|摆脱警察|摆脱警车|躲开警察|躲警察|躲警车|避开警察|脱警|逃脱警察|逃避警察|带我逃|帮我逃|快带我逃|去哪躲警察|躲一下警察)",
                cleaned,
            )
        )
        has_wanted_phrase = bool(
            re.search(
                r"(?:被通缉|通缉了|有通缉|触发通缉|被警察追|警察追我|警察来了|有警察|被警车追|警车追我|被条子追|条子来了|[一二两三四五1-5]星通缉|[一二两三四五1-5]星了|警星)",
                cleaned,
            )
        )
        has_imperative_nav = bool(
            re.search(
                rf"(?:标|标出|标记|设|设置|开启|打开|导航|带我去|带我|定位|找一下|帮我找|给我找|找个|找一个|去|想要|需要)(?:一下|到|去)?(?:最近的?|最新的?|附近的?|一个|个|安全的地方)?(?:{shelter_noun}|{nav_noun}|{spot_noun}|躲藏点|隧道|掩体|躲一下|藏起来|逃跑)",
                cleaned,
            )
        )
        if has_evade_action or has_wanted_phrase or has_imperative_nav:
            return "find", True

        # Flexible fallback for any natural evasion / hideout / escape speech (both 0-star practice and wanted)
        if re.search(
            r"(?:找.*(?:藏身点|避险点|躲避点|消星点)|带我躲|帮我躲|去躲|想躲|快躲|带我藏|帮我藏|躲一躲|藏一藏|怎么逃跑|怎么甩警|怎么摆脱)",
            cleaned,
        ):
            return "find", True
        if re.search(r"藏身点|避险点|躲避点|逃跑路线", cleaned):
            return "find", False

        if isinstance(wanted_level, int) and wanted_level > 0 and re.fullmatch(
            r"(?:帮我导航|给我导航|开导航|开启导航|开始导航|直接导航|导航导航|导航|带路|带我走|带我跑|带我逃|带我躲|帮我躲|怎么逃|怎么甩|帮我消|给我消|带我消|帮我|给我|帮帮我|救救我|救救|快跑|怎么办|快点)", cleaned
        ):
            return "find", True

        return "none", False

    def _reset_demo_progress(self) -> None:
        self._armenian3_inside_yard = False
        self._armenian3_near_gardener = False
        self._armenian3_gardener_done = False
        self._jewelry_visited_store = False
        self._jewelry_visited_roof = False
        self._last_demo_stage_push = None
        self._last_escape_push = None
        self._last_recommended_spot_name = None
        self._clear_waypoint_authorizations(clear_exclusions=True)
        self._prev_stars_flashing = None
        self._prev_evasion_phase = None

    def _handle_curated_evasion_query(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool,
        is_voice: bool,
    ) -> tuple[HudHint, str | None] | None:
        q = self._normalize_evasion_asr_text(re.sub(r"[\s，,。.!！?？：:；;、]+", "", question.casefold()))
        ext_pre = (frame.extensions or {}) if frame is not None else {}
        wanted_pre = ext_pre.get("wanted_level")
        wanted_hint = wanted_pre if isinstance(wanted_pre, int) and not isinstance(wanted_pre, bool) else None
        shelter_intent, wants_waypoint = self._classify_shelter_intent(q, wanted_level=wanted_hint)
        guard = self._evasion_query_guard(q)
        if guard in ("reject", "information"):
            return None
        named_route_id = self.curated_evasion.match_route_id(q)
        if named_route_id and guard == "preview":
            shelter_intent, wants_waypoint = "find", False
        if (
            named_route_id
            and guard != "preview"
            and shelter_intent == "none"
            and re.search(r"(?:带我去|导航去|导航到|导航|去|前往|帮我找|换到|改去)", q)
        ):
            if shelter_intent == "none":
                shelter_intent = "find"
            wants_waypoint = True
        if (
            shelter_intent in ("none", "find")
            and self.curated_evasion.active
            and guard != "preview"
            and re.fullmatch(r"(?:这个|这里|我)?(?:找不到|进不去|开不进|换一个|换个|换点|切换藏身点|下一个|另一个|换个地方)", q)
            and not re.search(
                r"(?:不要|别|不想|不用|不换|取消|换车|换枪|换武器|换角色|切枪|切换武器|切角色|换衣服|切换视角|换电台)", q
            )
        ):
            shelter_intent, wants_waypoint = "switch", True
        if is_voice:
            safe_print(
                f"[gta5-voice] q={question!r} intent={shelter_intent} write={wants_waypoint} "
                f"allow_side_effects={allow_side_effects} wanted={wanted_hint}"
            )
        if shelter_intent == "none":
            return None
        if not self._has_valid_pose_and_heading(frame):
            return (
                HudHint(
                    game_id="gta5",
                    title="遥测位置数据不足",
                    body="暂未收到有效的玩家坐标或朝向，无法定位或切换避险点，请待游戏遥测恢复后重试。",
                    ttl_sec=8,
                ),
                None,
            )

        assert frame is not None and frame.pose is not None and frame.pose.position is not None
        pos = frame.pose.position
        px, py, pz = float(pos.x), float(pos.y), float(pos.z)
        heading = float(frame.pose.heading_yaw_deg)
        ext = frame.extensions or {}
        raw_sid = ext.get("waypoint_session") or ext.get("source_session")
        sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else None
        wanted_raw = ext.get("wanted_level")
        wanted_level = wanted_raw if isinstance(wanted_raw, int) and not isinstance(wanted_raw, bool) else None
        can_write = bool(wants_waypoint and allow_side_effects and self.navigation_side_effects_allowed(frame))

        if not can_write:
            preview = self.curated_evasion.preview_route(
                px,
                py,
                pz,
                heading,
                backup=(shelter_intent == "backup"),
                route_id=named_route_id,
                nearby_police=self._extract_nearby_police(frame),
            )
            if preview is None:
                return (
                    HudHint(
                        game_id="gta5",
                        title="暂无可用消星点",
                        body="当前未找到备选消星点，请先按小地图拉开距离。",
                        ttl_sec=8,
                    ),
                    None,
                )
            label_prefix = "备选消星点" if shelter_intent == "backup" else "最近藏身点"
            vert_note = f"（{preview.vertical_label}）" if preview.vertical_label else ""
            body = (
                f"{preview.route.display_name}：{preview.direction_label}约 {preview.distance_m:.0f} 米{vert_note}。"
                f"{self._navigation_text(preview.hud_body, preview=True)}"
            )
            if wants_waypoint and not allow_side_effects:
                body += "\n（未校验当前实时上下文，未写入游戏地图路点。）"
            return (
                HudHint(
                    game_id="gta5",
                    title=f"{label_prefix} · {preview.route.short_name}",
                    body=body,
                    direction_deg=preview.bearing_deg,
                    ttl_sec=12,
                ),
                None,
            )

        wants_switch = shelter_intent == "switch"
        target_route_id = named_route_id
        if (
            target_route_id is None
            and not wants_switch
            and self.curated_evasion.active
            and self.curated_evasion.active_route_id
            and not re.search(r"(?:最近|重新|重选|再选|换|别的|另一个|其他)", q)
        ):
            # Repeated "帮我消星"/"导航" while already evading keeps the currently chosen hideout.
            target_route_id = self.curated_evasion.active_route_id
        interior_id = self._parse_interior_id(ext.get("interior_id"))
        nearby_police = self._extract_nearby_police(frame)
        self._active_reroute_notice = None
        self._curated_authorized_session = sid
        self._wp_retry_blocked = False
        state = (
            self.curated_evasion.switch_next(
                px, py, pz, heading, session=sid, wanted_level=wanted_level, exhaust_without_cycle=False,
                route_id=target_route_id, interior_id=interior_id, nearby_police=nearby_police,
            )
            if wants_switch
            else self.curated_evasion.activate(
                px, py, pz, heading, session=sid, wanted_level=wanted_level, route_id=target_route_id,
                interior_id=interior_id, nearby_police=nearby_police,
            )
        )
        if state is None:
            return (
                HudHint(
                    game_id="gta5",
                    title="附近避险点已遍历",
                    body="当前精选消星点已全部遍历，未再重选旧点；请先拉开距离或按小地图盲区机动。",
                    ttl_sec=8,
                ),
                None,
            )

        # A new explicit command is fresh authorization, including a deliberate retry.
        self._last_auto_evasion_wp = None
        self._pending_wp_session = self._pending_wp_token = None
        self._confirmed_wp_token = self._rejected_wp_token = None
        self._wp_target_matches = False
        wp_token = self._write_curated_stage(state, ext, sid, in_cutscene=False)
        if is_voice:
            safe_print(
                f"[gta5-voice-wp] route={state.route.route_id} stage={state.stage_index + 1}/{state.total_stages} "
                f"target=({state.stage.x:.1f},{state.stage.y:.1f},{state.stage.z:.1f}) "
                f"waypoint={'sent:' + wp_token if wp_token else ('SKIP_ARROW_ONLY' if not state.stage.write_map_waypoint else 'NOT_SENT')} "
                f"session={sid} waypoint_ready={ext.get('waypoint_ready')!r}",
                flush=True,
            )
        safe_arrival = state.arrived_final and (wanted_level == 0 or (ext.get("in_police_sight") is not True and (ext.get("stars_flashing") is True or ext.get("in_police_sight") is False)))
        self._last_curated_stage_push = (
            self.curated_evasion.activation_seq,
            state.route.route_id,
            state.stage_index,
            state.arrived_final,
            safe_arrival,
        )
        cue = self._curated_voice_cue(state) if not state.arrived_final or safe_arrival else None
        if is_voice and cue is not None:
            context = f"{self.game_id}:{sid}:{self.curated_evasion.activation_seq}"
            frame.extensions["proactive_voice_context"] = context
            frame.extensions["proactive_voice_prompt"] = {"id": cue[0], "text": cue[1], "context": context, "priority": "normal"}
        display_title = state.hud_title if not state.arrived_final else (f"{state.route.short_name} · 已到达安全点" if safe_arrival else f"{state.route.short_name} · 已到达点位但仍被目击")
        display_body = state.hud_body if not state.arrived_final else ("已到达安全点，静待消星。" if safe_arrival else "已到达点位但仍被目击，注意遮蔽或准备撤离。")
        display_body = self._navigation_text(display_body)

        vert_note = f"（{state.vertical_label}）" if state.vertical_label else ""
        if state.route.hide_stage_counter:
            body = (
                f"{state.route.display_name}：{state.direction_label}约 {state.distance_m:.0f} 米{vert_note}。\n{display_body}"
            )
        else:
            body = (
                f"{state.route.display_name}，第 {state.stage_index + 1}/{state.total_stages} 段："
                f"{state.direction_label}约 {state.distance_m:.0f} 米{vert_note}。\n{display_body}"
            )
        if not state.stage.write_map_waypoint:
            body += "\n当前路段由引路人语音与屏幕箭头直接指引。"
            spoken = (cue[1] if cue is not None else "跟着屏幕箭头和语音指引走。") if is_voice else None
        elif wp_token:
            body += "\n已发送地图导航请求，请在游戏内确认生效。"
            spoken = (cue[1] if cue is not None else "收到，跟着导航走。") if is_voice else None
        else:
            if ext.get("waypoint_ready") is not True:
                body += "\n当前遥测未开放路点写入，请先按 HUD 箭头前往入口。"
            else:
                body += "\n地图路点请求未能写入，请先按 HUD 箭头前往入口。"
            spoken = (cue[1] if cue is not None else "已找到藏身点，请跟着屏幕箭头走。") if is_voice else None
        hint = HudHint(
            game_id="gta5",
            title=display_title,
            body=body,
            direction_deg=state.bearing_deg,
            ttl_sec=14,
        )
        return hint, spoken

    def answer_voice_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = True,
    ) -> tuple[HudHint, str | None] | HudHint | None:
        curated_reply = self._handle_curated_evasion_query(
            question,
            frame,
            allow_side_effects=allow_side_effects,
            is_voice=True,
        )
        if curated_reply is not None:
            return curated_reply
        return self.answer_question(question, frame, allow_side_effects=allow_side_effects)

    def answer_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = True,
    ) -> HudHint | None:
        curated_reply = self._handle_curated_evasion_query(
            question,
            frame,
            allow_side_effects=allow_side_effects,
            is_voice=False,
        )
        if curated_reply is not None:
            return curated_reply[0]
        q = question.casefold().strip()
        data = story_knowledge()
        market = data["stock_market"]
        missions = data["missions"]
        active = (frame.extensions or {}).get("mission_key") if frame else None
        if not active and self._recent_stock and time.monotonic() < self._recent_stock[1]:
            active = self._recent_stock[0]
        words = set(re.findall("[a-z]+", q))
        matches = set()
        ticker = False
        for candidate in ASSASSINATION_KEYS:
            mission = missions[candidate]
            for word in (*mission["stock_keywords"], *mission["aliases"], mission["name"]):
                if word.isascii() and word.isupper() and word.lower() in words:
                    ticker = True
                    matches.add(candidate)
                elif not word.isupper() and word.casefold() in q:
                    matches.add(candidate)
        if not (ticker or re.search(r"炒股|股票|股市|股价|买.*股|投资组合|反弹股|bawsaq|lcn|21亿", q)
                or ((matches or active in ASSASSINATION_KEYS or "暗杀" in q or "莱斯特" in q)
                    and re.search(r"买|卖|抄底|止盈|涨|跌|反弹|收益|回报|峰值|赚钱|投资|错过|重玩", q))):
            return None
        key = next(iter(matches)) if len(matches) == 1 else None
        if not matches and active in ASSASSINATION_KEYS and not re.search("全部|顺序|五个|五次", q):
            key = active
        title = "莱斯特 · 炒股顺序"
        body = market["overview"]
        if re.search(r"离线|断网|打不开|进不去|连不上|不可用|维护|不刷新|没网|单机版", q):
            title, body = "交易所不可用", market["offline"]
        elif key:
            mission = missions[key]
            title = mission["title_zh"] + " · 股票"
            body = "\n".join(row["timing"] + " " + row["action"] for row in mission["stock_guide"])
            if re.search(r"错过|忘了|没买|重玩", q):
                body += "\n" + market["missed"]
            elif re.search(r"卖|多久|几天|峰|收益|涨幅|回报|现在", q):
                body += "\n" + market["peak"]
            else:
                body += "\n三位主角分开操作，按各自投资组合的实际涨幅判断。"
        elif re.search(r"错过|忘了|没买|重玩", q):
            title, body = "错过买点", market["missed"]
        elif re.search(r"卖|多久|几天|峰|收益|回报|涨幅", q):
            title, body = "怎么判断卖点", market["peak"]
        elif re.search(r"手机|怎么操作|账户|持仓|在哪买|怎么买|三人|三位|角色", q):
            title, body = "手机交易与角色切换", market["trade"]
        return HudHint(game_id=self.game_id, title=title, body=body, ttl_sec=18)

    def read_raw(self) -> dict[str, Any] | None:
        try:
            raw = json.loads((self.source or _default_source()).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        native = "location" in raw or "active_mission_script" in raw
        frame = self._transform_shvdn(raw) if native else self._transform_flat(raw)
        if not native:
            source = raw.get("source_session")
            frame.extensions["guide_scope"] = json.dumps([
                source if isinstance(source, str) and source else self._legacy_session,
                "flat", raw.get("mission_name") or None,
            ], separators=(",", ":"))
        if native and isinstance(raw.get("source_session"), str):
            frame.extensions["source_session"] = raw["source_session"]
        collected = raw.get("collected_item_ids")
        if isinstance(collected, list):
            frame.extensions["collected_item_ids"] = [item for item in collected if isinstance(item, str) and item]
            status = raw.get("collection_status")
            if isinstance(status, str):
                frame.extensions["collection_status"] = status
        if raw.get("waypoint_ready") is True and native:
            frame.extensions["waypoint_ready"] = True
            frame.extensions["waypoint_session"] = raw.get("source_session")
            frame.extensions["waypoint_receipt"] = raw.get("waypoint_receipt")
            letters = sum(key.startswith("letter_scrap_") for key in frame.extensions.get("collected_item_ids", []))
            if raw.get("letters_active") is False and not letters:
                frame.extensions["waypoint_note"] = "暂未检测到信件脚本。若碎片未出现，可完成《有借有还》后再试。"
            elif isinstance(collected, list) and "packages" not in str(raw.get("collection_status")):
                frame.extensions["waypoint_note"] = f"信件碎片已收集 {letters}/50。列表已隐藏确认完成的点位。"
        elif raw.get("waypoint_ready") is False and native:
            frame.extensions["waypoint_ready"] = False
        return frame

    def _transform_shvdn(self, raw: dict[str, Any]) -> TelemetryFrame:
        if "schema_version" in raw or "pose" in raw:
            raise ValueError("Expected a raw SHVDN frame")
        for field in ("location", "player_status"):
            if raw.get(field) is not None and not isinstance(raw[field], dict):
                raise ValueError(f"SHVDN {field} must be an object")
        source_session = raw.get("source_session")
        if not isinstance(source_session, str) or not source_session:
            source_session = self._legacy_session
        if source_session != self._source_session:
            prev_session = self._source_session
            self.coordinator = MissionCoordinator()
            self._last_briefing = None
            self._source_session = source_session
            self._observed_session = source_session
            self._attempt = 0
            self._recent_stock = None
            self._stock_task = None
            if prev_session is not None:
                self.escape_tracker.invalidate(deactivate_file=True)
            self._reset_demo_progress()
        script = str(raw.get("active_mission_script") or "")
        active = raw.get("is_mission_active") is True
        key = resolve_catalog_key(script) if active else None
        entry = story_knowledge().get("missions", {}).get(key, {})
        raw_cutscene_active = raw.get("is_cutscene_active") is True
        # Keep legacy presentation compatibility, but contradictory flags never grant writes.
        if raw.get("is_cutscene_active") is True and raw.get("is_player_control_on") is True:
            raw = dict(raw, is_cutscene_active=False)
        paused = raw.get("is_cutscene_active") is True

        raw_for_coord = dict(raw)
        if active and not paused:
            loc = raw.get("location") if isinstance(raw.get("location"), dict) else {}
            px = _parse_optional_float(loc.get("x"))
            py = _parse_optional_float(loc.get("y"))
            pz = _parse_optional_float(loc.get("z"))
            interior_id = int(raw.get("interior_id") or 0)
            veh_str = str((raw.get("player_status") or {}).get("vehicle") or "")
            in_veh = False if veh_str.strip().lower() == "on foot" else (True if veh_str else None)
            if key == "armenian3" and px is not None and py is not None and pz is not None:
                dist_house = math.hypot(px - _MICHAEL_HOUSE_CENTER[0], py - _MICHAEL_HOUSE_CENTER[1])
                if dist_house <= 85.0:
                    if interior_id != 0 or (in_veh is False and pz >= 69.9 and px >= -838.0):
                        self._armenian3_inside_yard = True
                    if in_veh is False and interior_id == 0 and (self._armenian3_inside_yard or pz >= 73.2):
                        dist_gardener = math.hypot(px - _ARMENIAN3_GARDENER[0], py - _ARMENIAN3_GARDENER[1])
                        dist_truck = math.hypot(px - _ARMENIAN3_GARDENER_TRUCK[0], py - _ARMENIAN3_GARDENER_TRUCK[1])
                        if dist_gardener <= 6.0:
                            self._armenian3_near_gardener = True
                        if (self._armenian3_near_gardener and dist_gardener > 5.5) or px > -816.0 or dist_truck <= 16.0 or pz >= 73.2:
                            self._armenian3_gardener_done = True
                raw_for_coord["_demo_inside_yard"] = self._armenian3_inside_yard
                raw_for_coord["_demo_gardener_done"] = self._armenian3_gardener_done
            elif key == "jewelry_setup1" and px is not None and py is not None and pz is not None:
                if interior_id != 0 and math.hypot(px - _VANGELICO_CENTER[0], py - _VANGELICO_CENTER[1]) <= 25.0:
                    self._jewelry_visited_store = True
                if pz >= 40.0 and math.hypot(px - (-608.0), py - (-255.0)) <= 75.0:
                    self._jewelry_visited_store = True
                if pz >= 54.0 and math.hypot(px - _VANGELICO_ROOF_VANTAGE[0], py - _VANGELICO_ROOF_VANTAGE[1]) <= 6.5:
                    self._jewelry_visited_roof = True
                raw_for_coord["_demo_jewelry_visited_store"] = self._jewelry_visited_store
                raw_for_coord["_demo_jewelry_visited_roof"] = self._jewelry_visited_roof

        coord = self.coordinator.evaluate(raw_for_coord) if not paused else None
        mission = coord.mission if coord else None
        goal = mission.current_goal if mission and mission.stage_confidence == "confirmed" and mission.stage_id else None
        objective_id = mission.stage_id if goal and key else None
        title = entry.get("title_zh")
        frame = to_unified_telemetry_frame(
            raw, chapter=entry.get("chapter") or self.coordinator.story_chapter, mission_key=key,
            objective_id=objective_id, objective_text=title,
        )
        frame["extensions"]["waypoint_write_blocked_cutscene"] = raw_cutscene_active
        if raw.get("transport") == "http_push":
            frame["source"]["transport"] = "http_push"
        route = SCRIPT_TO_APPROACH.get(script.lower())
        if frame["objective"] and key:
            quest_ids = [key] + ([f"{key}:{route}"] if route else [])
            frame["objective"]["sub_objectives"] = [{"id": item, "kind": "quest"} for item in quest_ids]
        if coord:
            if coord.reset_reason:
                self._attempt += 1
                if self.escape_tracker.active:
                    self.escape_tracker.invalidate(deactivate_file=True)
                self._reset_demo_progress()
            pending = active and not objective_id and mission.phase != "failure_or_retry"
            reminder = mission.reminder if not coord.evasion.active else None
            reminder_title = None
            reminder_kind = None
            if not active:
                self._last_briefing = None
                self._last_demo_stage_push = None
                if self._stock_task and not self._recent_stock:
                    self._recent_stock = (self._stock_task, time.monotonic() + 120)
                if self._recent_stock and time.monotonic() >= self._recent_stock[1]:
                    self._stock_task = self._recent_stock = None
                if self._stock_task and not coord.evasion.active and not reminder:
                    previous = story_knowledge()["missions"][self._stock_task]
                    reminder_title = previous["title_zh"] + " · 股票"
                    reminder = "若任务已完成，请检查投资组合。\n" + previous["stock_guide"][1]["action"]
                    self._stock_task = None
            elif key and mission.briefing and self._last_briefing != (key, route):
                self._last_briefing = (key, route)
                self._last_demo_stage_push = (key, self._attempt, mission.substage_label)
                reminder_title = "任务红线与金牌"
                reminder_kind = "briefing"
                reminder = "\n".join(filter(None, (reminder, mission.briefing)))
            elif key == "jewelry_setup1" and mission.stage_confidence == "confirmed" and not coord.evasion.active:
                stage_sig = (key, self._attempt, mission.substage_label)
                if stage_sig != self._last_demo_stage_push:
                    self._last_demo_stage_push = stage_sig
                    reminder_title = mission.substage_label
                    reminder = mission.next_action
            if active:
                self._recent_stock = None
                self._stock_task = key if key in ASSASSINATION_KEYS else None
            frame["extensions"].update(
                mission_approach=route,
                mission_briefing=mission.briefing or None,
                mission_stage_label=mission.substage_label,
                evasion_phase=coord.evasion.phase,
                evasion_action=coord.evasion.primary_action if coord.evasion.active else None,
                preserve_vehicle_reason=mission.constraints.preserve_vehicle_reason,
                guidance_title=coord.hud_title,
                guidance_l1_title=(
                    f"{title} · 金牌目标"
                    if title and active and not coord.evasion.active and not pending and mission.briefing
                    else ("任务金牌目标" if active and not coord.evasion.active and not pending and mission.briefing else coord.hud_title)
                ),
                guidance_direction=coord.l1_text,
                guidance_l1_gold=(
                    _format_l1_gold_only(mission.briefing, title)
                    if active and not coord.evasion.active and not pending and mission.briefing
                    else None
                ),
                guidance_approach=coord.l2_text,
                guidance_walkthrough=coord.l3_text,
                guidance_bearing=None,
                guidance_source=mission.source_ref,
                guidance_has_evidence=active or not mission.knowledge_gap or coord.evasion.wanted_level > 0 or bool(reminder),
                guidance_reminder=reminder,
                guidance_reminder_title=reminder_title,
                guidance_reminder_kind=reminder_kind,
                guide_tier_sticky=bool(active and not coord.evasion.active and not pending and mission.briefing),
                stage_confidence=mission.stage_confidence,
                objective_stage=goal,
                guide_objective_pending=pending,
            )
        frame["extensions"]["guide_scope"] = json.dumps(
            [self._source_session, self._attempt, script if active else None], separators=(",", ":"),
        )
        status_line, accent_key = _build_hud_status_and_accent(frame, coord)
        status_chips = _build_hud_status_chips(frame, coord)
        frame["extensions"]["hud_status_line"] = status_line
        frame["extensions"]["hud_status_chips"] = status_chips
        frame["extensions"]["hud_accent_key"] = accent_key

        # Update waypoint receipt state with strict (session, token) ownership before formatting nav text
        frame["extensions"]["waypoint"] = _legacy_extension(raw.get("waypoint"))
        self._observe_player_waypoint(frame["extensions"])
        self._sync_receipt(source_session, raw.get("waypoint_receipt"))

        # Sync external escape-route state first so cutscene invalidation also clears newly armed disk state
        self.escape_tracker.sync_external_control(current_session=source_session)

        # Cutscene invalidates active waypoint / escape-route authorization so expired requests never replay after cutscene
        if paused:
            if self.escape_tracker.active:
                self.escape_tracker.invalidate(deactivate_file=True)
            self._clear_waypoint_authorizations(clear_exclusions=False)

        # Fixed escape route priority for The Long Stretch (overrides generic evasion during demo)
        escape_state: dict[str, Any] | None = None
        if self.escape_tracker.active and not paused:
            ext_f = frame["extensions"]
            pos_f = (frame.get("pose") or {}).get("position") or {}
            heading_f = _parse_optional_float((frame.get("pose") or {}).get("heading_yaw_deg"))
            escape_state = self.escape_tracker.evaluate(
                _parse_optional_float(pos_f.get("x")),
                _parse_optional_float(pos_f.get("y")),
                _parse_optional_float(pos_f.get("z")),
                heading_f,
                in_vehicle=ext_f.get("in_vehicle"),
                wanted_level=ext_f.get("wanted_level"),
                stars_flashing=(raw.get("player_status") or {}).get("stars_flashing"),
            )

        # Passive wanted standby: DO NOT auto-recommend spots, auto-write waypoints, or emit proactive voice reminders.
        # Only explicitly activated escape routes or curated voice-triggered evasion routes show navigation & write waypoints.
        ext_f = frame["extensions"]
        wanted_val = ext_f.get("wanted_level")
        escape_wp_status: str | None = None
        if not paused and isinstance(wanted_val, int) and wanted_val > 0:
            if escape_state is not None and not escape_state.get("cleared"):
                target_xy = escape_state.get("target_xy")
                session_id = raw.get("source_session")
                if (
                    isinstance(target_xy, (tuple, list))
                    and len(target_xy) == 2
                    and raw.get("waypoint_ready") is True
                    and raw.get("is_player_control_on") is not False
                    and not raw_cutscene_active
                    and (raw.get("player_status") or {}).get("is_dead") is not True
                    and isinstance(session_id, str)
                    and _HEX32_SESSION_RE.fullmatch(session_id)
                ):
                    wp_x, wp_y = float(target_xy[0]), float(target_xy[1])
                    wp_name = str(escape_state.get("target_label") or escape_state["hud_title"])
                    target_sig = (session_id, round(wp_x, 1), round(wp_y, 1))
                    prev_wp = self._last_auto_evasion_wp
                    # Write once per explicit escape-route stage target; never re-overwrite player waypoints on a timer.
                    if prev_wp is None or prev_wp[:3] != target_sig:
                        try:
                            tok = request_mission_evasion_waypoint(
                                session_id,
                                wp_x,
                                wp_y,
                                waypoint_dir=self._waypoint_dir,
                            )
                            self._last_auto_evasion_wp = (target_sig[0], target_sig[1], target_sig[2], time.monotonic())
                            self._last_auto_wp_name = wp_name
                            self._pending_wp_session = session_id
                            self._pending_wp_token = tok
                            self._confirmed_wp_token = None
                            self._rejected_wp_token = None
                            escape_wp_status = "pending"
                        except (OSError, ValueError):
                            pass
                    else:
                        if self._pending_wp_token and self._confirmed_wp_token == self._pending_wp_token:
                            escape_wp_status = "confirmed"
                        elif self._pending_wp_token and self._rejected_wp_token == self._pending_wp_token:
                            escape_wp_status = "rejected"
                        else:
                            escape_wp_status = "pending"
            else:
                ext_f["evasion_recommended_spot_id"] = None
                self._last_recommended_spot_name = None
        else:
            if not self.curated_evasion.active:
                self._last_auto_evasion_wp = None
                self._last_auto_wp_name = None
            self._last_recommended_spot_name = None
            self._last_evasion_wp_reminder = None

        # Track wanted phase solely for clean wanted->0 reset hint; NEVER emit proactive voice reminders.
        curated_just_cleared = False
        if coord and not paused and isinstance(wanted_val, int) and wanted_val > 0:
            self._prev_stars_flashing = (raw.get("player_status") or {}).get("stars_flashing") is True
            self._prev_evasion_phase = coord.evasion.phase
        else:
            had_wanted = bool(self._prev_evasion_phase)
            if (not active and not paused and wanted_val == 0 and had_wanted and escape_state is None):
                ext_f["guide_context_reset_hint"] = {
                    "title": "通缉已解除 · 自由探索",
                    "body": "通缉已解除，追击已结束。可以继续自由探索，或打开地图选择下一个目的地。",
                }
            if not paused and wanted_val == 0 and self.curated_evasion.active and self.curated_evasion.activated_while_wanted:
                pos_f = (frame.get("pose") or {}).get("position") or {}
                _, curated_just_cleared = self._apply_curated_evasion(
                    ext_f,
                    _parse_optional_float(pos_f.get("x")),
                    _parse_optional_float(pos_f.get("y")),
                    _parse_optional_float(pos_f.get("z")),
                    _parse_optional_float((frame.get("pose") or {}).get("heading_yaw_deg")),
                    session=source_session,
                    waypoint_ready=(raw.get("waypoint_ready") is True),
                    wanted_level=0,
                    in_cutscene=paused,
                    interior_id=self._parse_interior_id(raw.get("interior_id")),
                )
                if curated_just_cleared and not active and escape_state is None and not ext_f.get("guide_context_reset_hint"):
                    ext_f["guide_context_reset_hint"] = {
                        "title": "通缉已解除 · 自由探索",
                        "body": "通缉已解除，追击已结束。可以继续自由探索，或打开地图选择下一个目的地。",
                    }
            self._prev_stars_flashing = None
            self._prev_evasion_phase = None

        nav_payload = _build_objective_nav(
            raw,
            frame,
            coord,
            key,
            inside_yard=self._armenian3_inside_yard,
            gardener_done=self._armenian3_gardener_done,
            jewelry_visited_store=self._jewelry_visited_store,
            jewelry_visited_roof=self._jewelry_visited_roof,
            auto_waypoint_active=(escape_wp_status == "confirmed"),
        )

        # Active curated nine-hideout multi-stage evasion navigation (explicitly triggered via voice/command)
        if escape_state is None and not paused and self.curated_evasion.active:
            pos_f = (frame.get("pose") or {}).get("position") or {}
            raw_ps = raw.get("player_status") if isinstance(raw.get("player_status"), dict) else {}
            curated_nav, cleared_now = self._apply_curated_evasion(
                ext_f,
                _parse_optional_float(pos_f.get("x")),
                _parse_optional_float(pos_f.get("y")),
                _parse_optional_float(pos_f.get("z")),
                _parse_optional_float((frame.get("pose") or {}).get("heading_yaw_deg")),
                session=source_session,
                waypoint_ready=(raw.get("waypoint_ready") is True),
                wanted_level=wanted_val if isinstance(wanted_val, int) and not isinstance(wanted_val, bool) else None,
                in_cutscene=paused,
                interior_id=self._parse_interior_id(raw.get("interior_id")),
                stars_flashing=_parse_optional_bool(raw_ps.get("stars_flashing")),
                in_police_sight=_parse_optional_bool(raw_ps.get("in_police_sight")),
                evasion_phase=(coord.evasion.phase if coord and getattr(coord, "evasion", None) else None),
                nearby_police=raw.get("nearby_police"),
            )
            if cleared_now and not active and wanted_val == 0 and not ext_f.get("guide_context_reset_hint"):
                ext_f["guide_context_reset_hint"] = {
                    "title": "通缉已解除 · 自由探索",
                    "body": "通缉已解除，追击已结束。可以继续自由探索，或打开地图选择下一个目的地。",
                }
            nav_payload = curated_nav

        if escape_state is None and self._manual_shelter_override is not None:
            spot_ov, exp_mono, ov_token, ov_session = self._manual_shelter_override
            if ov_session and source_session and ov_session != source_session:
                self._manual_shelter_override = None
                spot_ov = None
            ov_compromised = spot_ov is not None and any(
                isinstance(p, dict)
                and isinstance(p.get("x"), (int, float))
                and isinstance(p.get("y"), (int, float))
                and math.hypot(spot_ov.x - float(p["x"]), spot_ov.y - float(p["y"])) <= 55.0
                for p in (raw.get("nearby_police") or [])
            )
            pos_f = (frame.get("pose") or {}).get("position") or {}
            px_f = _parse_optional_float(pos_f.get("x"))
            py_f = _parse_optional_float(pos_f.get("y"))
            hdg_f = _parse_optional_float((frame.get("pose") or {}).get("heading_yaw_deg"))
            if (
                spot_ov is not None
                and px_f is not None
                and py_f is not None
                and math.hypot(spot_ov.x - px_f, spot_ov.y - py_f) <= 25.0
                and (raw.get("player_status") or {}).get("in_police_sight") is True
            ):
                ov_compromised = True
            if spot_ov is None:
                pass
            elif ov_compromised:
                self.coordinator.evasion_tracker.mark_spot_compromised(spot_ov.spot_id)
                self._manual_excluded_spot_ids.add(spot_ov.spot_id)
                self._manual_shelter_override = None
            elif time.monotonic() > exp_mono:
                self._manual_shelter_override = None
            elif isinstance(wanted_val, int) and wanted_val > 0:
                if px_f is not None and py_f is not None and hdg_f is not None:
                    pz_f = _parse_optional_float(pos_f.get("z"))
                    backup_ov_txt = ""
                    if (
                        coord
                        and coord.evasion
                        and coord.evasion.backup_spot is not None
                        and coord.evasion.backup_direction_label is not None
                        and coord.evasion.backup_distance_m is not None
                    ):
                        backup_ov_txt = f" · 备选②: {coord.evasion.backup_spot.name}（{coord.evasion.backup_direction_label} {coord.evasion.backup_distance_m:.0f}m）"
                    nav_payload = self._build_manual_override_nav(
                        spot_ov,
                        ov_token,
                        px_f,
                        py_f,
                        pz_f,
                        hdg_f,
                        backup_ov_txt=backup_ov_txt,
                    )
            # Note: at 0 stars within TTL, preserve _manual_shelter_override & _manual_excluded_spot_ids across frames
            # so consecutive "换一个躲避点" still remembers and excludes the previously selected spot.

        if escape_state is not None:
            nav_payload = escape_state["nav"]
            if escape_wp_status and isinstance(nav_payload, dict):
                prefix = (
                    "已设地图导航"
                    if escape_wp_status == "confirmed"
                    else ("导航请求未生效" if escape_wp_status == "rejected" else "已发送导航请求（待确认）")
                )
                if not str(nav_payload.get("sub") or "").startswith(prefix):
                    nav_payload = dict(nav_payload, sub=f"{prefix} · {nav_payload.get('sub', '')}"[:40])
            ext_f["guidance_title"] = escape_state["hud_title"]
            ext_f["guidance_direction"] = escape_state["l1"]
            ext_f["guidance_l1_gold"] = None
            ext_f["guidance_approach"] = escape_state["l2"]
            ext_f["guidance_walkthrough"] = escape_state["l3"]
            ext_f["mission_stage_label"] = escape_state["hud_title"]
            ext_f["guidance_has_evidence"] = True
            ext_f["guide_tier_sticky"] = False
            ext_f["hud_accent_key"] = "mission_gold" if escape_state["cleared"] else "wanted"
            esc_key = (str(escape_state["stage"]), int(escape_state["step_index"]))
            if esc_key != self._last_escape_push:
                self._last_escape_push = esc_key
                ext_f["guidance_reminder_title"] = escape_state["hud_title"]
                ext_f["guidance_reminder"] = escape_state["hud_body"]
        else:
            self._last_escape_push = None

        frame["extensions"]["hud_objective_nav"] = nav_payload
        return validate_telemetry_dict(frame)

    def build_local_advisory(self, frame: TelemetryFrame) -> LocalAdvisory | None:
        ext = frame.extensions or {}
        if not ext.get("guidance_has_evidence") or ext.get("is_cutscene_active"):
            return None
        l1_gold = ext.get("guidance_l1_gold")
        l1_title = ext.get("guidance_l1_title")
        direction_body = (
            l1_gold.strip()
            if isinstance(l1_gold, str) and l1_gold.strip()
            else ext["guidance_direction"]
        )
        direction_title = (
            l1_title.strip()
            if isinstance(l1_title, str) and l1_title.strip()
            else None
        )
        return LocalAdvisory(
            title=ext["guidance_title"],
            title_direction=direction_title,
            direction=direction_body,
            approach=ext["guidance_approach"],
            walkthrough=ext["guidance_walkthrough"],
            direction_deg=ext.get("guidance_bearing"),
            source_ref=ext.get("guidance_source"),
            reminder=ext.get("guidance_reminder"),
            reminder_title=ext.get("guidance_reminder_title"),
            reminder_kind=ext.get("guidance_reminder_kind"),
        )

    def _transform_flat(self, raw: dict[str, Any]) -> TelemetryFrame:
        pos = _vec3(raw.get("position"))
        health, max_health, armor, heading = (
            _parse_optional_float(raw.get(field)) for field in ("health", "max_health", "armor", "heading_yaw_deg")
        )
        chapter = raw.get("chapter")
        chapter = chapter if type(chapter) is int and 1 <= chapter <= 6 else None
        mission_name = raw.get("mission_name") or None
        zone_id, zone_name = raw.get("zone_code") or None, raw.get("zone_name") or None
        ratio = (
            health / max_health
            if health is not None and max_health is not None and max_health > 0
            else None
        )
        currencies = {key: value for key in ("cash", "bank")
                      if (value := _parse_optional_float(raw.get(key))) is not None}

        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter="scripthookv_bridge",
                transport=raw.get("transport") or "http_push",
                engine="RAGE",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=heading is not None,
                camera=False,
                vitals=any(value is not None for value in (health, max_health, armor)),
                objective=mission_name is not None,
                region=any(value is not None for value in (zone_id, zone_name, chapter)),
                economy=bool(currencies),
                entities=False,
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=raw.get("mode") or "story",
                in_combat=_parse_optional_bool(raw.get("in_combat")),
            ).model_dump(mode="json"),
            "region": RegionState(
                zone_id=zone_id, zone_name=zone_name, chapter=chapter,
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=heading,
                coord_system=GTA5_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra={"armor": armor} if armor is not None else None,
            ).model_dump(mode="json"),
            "objective": ObjectiveState(current_text=mission_name).model_dump(mode="json") if mission_name else None,
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "extensions": {
                "wanted_level": raw.get("wanted_level"),
                "in_vehicle": raw.get("in_vehicle"),
                "vehicle_name": raw.get("vehicle_name"),
                "waypoint": _legacy_extension(raw.get("waypoint")),
                "stocks": _legacy_extension(raw.get("stocks")),
            },
        }
        return validate_telemetry_dict(frame_dict)



def _default_source() -> Path:
    paths = bridge_file_candidates("gtav_ai_telemetry.json")
    return next((path for path in paths if path.is_file()), paths[0])


def _fresh_frame(raw: dict[str, Any] | None) -> bool:
    ts = (raw or {}).get("timestamp")
    if not isinstance(ts, (float, int)) or isinstance(ts, bool):
        return False
    seconds = ts / 1000.0 if ts > 1e11 else ts
    return -2.0 <= time.time() - seconds < 5.0


async def run_bridge(adapter: Gta5Adapter, server_url: str, interval: float) -> None:
    base = server_url.rstrip("/")
    last_timestamp = None
    stale_sent = True
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as client:
        while True:
            raw = adapter.read_raw()
            try:
                if raw and _fresh_frame(raw) and raw["timestamp"] != last_timestamp:
                    frame = adapter.transform(raw)
                    advisory = adapter.build_local_advisory(frame)
                    if advisory is not None:
                        frame.extensions["local_advisory"] = advisory.model_dump(exclude_none=True)
                    async with client.post(f"{base}/api/v1/telemetry", json=frame.model_dump(mode="json")) as response:
                        response.raise_for_status()
                    last_timestamp = raw["timestamp"]
                    stale_sent = False
                elif not _fresh_frame(raw) and not stale_sent:
                    # A gap retires the dialogue, but is not a mission completion.
                    stale = adapter._transform_flat({}).model_copy(update={"extensions": {"telemetry_stale": True}})
                    async with client.post(f"{base}/api/v1/telemetry", json=stale.model_dump(mode="json")) as response:
                        response.raise_for_status()
                    stale_sent = True
                    last_timestamp = None
            except (aiohttp.ClientError, TimeoutError) as exc:
                # Retry the latest sample and avoid posting a backlog after a network interruption.
                print(f"[gta5] Local server: {exc}", flush=True)
                await asyncio.sleep(1.0)
            await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="GTA V Story Mode telemetry bridge")
    parser.add_argument("--source", type=Path, help="Override the SHVDN telemetry file")
    parser.add_argument("--server", default="http://127.0.0.1:17890")
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument("--once", action="store_true", help="Convert one frame to JSON without opening a server connection")
    args = parser.parse_args()
    adapter = Gta5Adapter(source=args.source)
    if args.once:
        raw = adapter.read_raw()
        if raw is None:
            parser.error("No readable GTA telemetry frame")
        print(adapter.transform(raw).model_dump_json(indent=2))
        return
    try:
        asyncio.run(run_bridge(adapter, args.server, max(0.2, args.interval)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
