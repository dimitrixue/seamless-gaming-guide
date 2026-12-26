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
from core.interfaces import LocalAdvisory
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
    nearest_shelter_guidance_from_frame,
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

    # 1. Active police evasion takes priority when wanted
    wanted = ext.get("wanted_level")
    if isinstance(wanted, int) and wanted > 0 and coord and coord.evasion and coord.evasion.active:
        ev = coord.evasion
        ev_bearing = ev.relative_bearing_deg if ev.relative_bearing_deg is not None else ev.escape_bearing_deg
        if ev_bearing is not None:
            if ev.recommended_spot is not None:
                spot = ev.recommended_spot
                spot_hint = spot.entry_hint or ev.primary_action or "前往掩蔽点摆脱警方视线"
                label = (
                    f"最近避险点 · {spot.name}"
                    if auto_waypoint_active
                    else f"首选避险点 · {spot.name}"
                )
                backup_txt = ""
                if (
                    ev.backup_spot is not None
                    and ev.backup_direction_label is not None
                    and ev.backup_distance_m is not None
                ):
                    backup_txt = f"备选②: {ev.backup_spot.name}（{ev.backup_direction_label} {ev.backup_distance_m:.0f}m）"
                if auto_waypoint_active and backup_txt:
                    sub = f"已设地图导航 · {backup_txt}"
                elif auto_waypoint_active:
                    sub = f"已设地图导航 · {spot_hint[:32]}"
                elif backup_txt:
                    sub = backup_txt
                else:
                    sub = spot_hint[:40]
                dz_spot = spot.z - pz
                vertical = "上层" if dz_spot >= 2.5 else ("下层" if dz_spot <= -2.5 else "")
                return {
                    "label": label,
                    "sub": sub,
                    "category_label": "避险",
                    "spot_id": spot.spot_id,
                    "bearing_deg": round(float(ev_bearing), 1),
                    "distance_m": round(float(ev.distance_m), 1) if ev.distance_m is not None else None,
                    "vertical": vertical,
                    "tone": "danger",
                }
            return {
                "label": "脱警避险方向",
                "sub": "朝远离警方视线方向转弯撤离",
                "category_label": "避险",
                "bearing_deg": round(float(ev_bearing), 1),
                "distance_m": None,
                "vertical": "",
                "tone": "danger",
            }

    is_mission = raw.get("is_mission_active") is True
    objs = _valid_objectives(raw, px, py) if is_mission else []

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

    # 4. Freeroam player map waypoint fallback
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

    def __init__(
        self,
        source: Path | None = None,
        *,
        escape_route_path: Path | None = None,
        escape_state_path: Path | None = None,
        waypoint_dir: Path | None = None,
    ) -> None:
        self.source = source
        self.coordinator = MissionCoordinator()
        self.escape_tracker = LongStretchEscapeTracker(
            route_path=escape_route_path or CUSTOM_ROUTE_PATH,
            default_route_path=DEFAULT_ROUTE_PATH,
            state_path=escape_state_path or CONTROL_STATE_PATH,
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

    def _clear_waypoint_authorizations(self, *, clear_exclusions: bool = False) -> None:
        self._last_auto_evasion_wp = None
        self._last_auto_wp_name = None
        self._last_evasion_wp_reminder = None
        self._manual_shelter_override = None
        self._pending_wp_session = None
        self._pending_wp_token = None
        self._confirmed_wp_token = None
        self._rejected_wp_token = None
        if clear_exclusions:
            self._manual_excluded_spot_ids.clear()
            self._observed_auto_spot = None

    def _sync_receipt(self, session: str | None, receipt: Any) -> None:
        if (
            not isinstance(receipt, str)
            or not self._pending_wp_token
            or not self._pending_wp_session
            or session != self._pending_wp_session
        ):
            return
        if receipt == f"sent:{self._pending_wp_token}":
            self._confirmed_wp_token = self._pending_wp_token
            self._rejected_wp_token = None
        elif receipt == f"rejected:{self._pending_wp_token}":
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

    def observe_frame(self, frame: TelemetryFrame) -> None:
        """Sync session changes, cutscenes, receipt ownership, displayed auto spot, and manual wanted nav."""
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
        self._sync_receipt(sid, ext.get("waypoint_receipt"))

        wanted_val = ext.get("wanted_level")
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
    def _classify_shelter_intent(question: str) -> tuple[Literal["none", "find", "backup", "switch"], bool]:
        """Classify shelter queries into (mode, allow_waypoint); read-only inquiries never authorize writes."""
        cleaned = re.sub(r"[\s，,。\.！!？\?：:；;、\"'“”‘’（）()\[\]【】]+", "", question.casefold())
        if not cleaned:
            return "none", False
        shelter_noun = r"(?:藏身点|避险点|躲避点|消星点|藏身处|避险处|躲避处|躲避隧道|消星隧道|安全隧道|避险隧道|掩蔽点)"
        nav_noun = r"(?:避险导航|藏身导航|躲避导航|消星导航)"

        # Explicit imperative waypoint-write SWITCH commands
        switch_write_patterns = (
            rf"^(?:请|帮我|给我|快|再|麻烦)?(?:换一个|换个|切到下一个|换下一个|换另一个|切到另一个|改去另一个|找下一个|找另一个|切换){shelter_noun}$",
            r"^(?:请|帮我|给我|快|再|麻烦)?(?:换一个|换个|切到|切换|设|设置|导航到|导航去|带我去)备选(?:躲避点|藏身点|避险点|消星点|点)$",
            r"^(?:请|帮我|给我|快|再)?(?:换一个|换个)(?:地方)?(?:躲|藏|消星)$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in switch_write_patterns):
            return "switch", True

        # Explicit imperative waypoint-write FIND/NAV commands
        find_write_patterns = (
            rf"^(?:请|帮我|给我|快|麻烦)?(?:标|标出|标记|设|设置|开启|打开|导航到|导航去|带我去|开导航到|定位)(?:一下)?(?:最近的?|附近的?|一个)?(?:{shelter_noun}|{nav_noun})$",
            rf"^(?:请|帮我|给我|快|麻烦)(?:找|查找)(?:一下)?(?:最近的?|附近的?|一个)?(?:{shelter_noun}|躲藏点|隧道|掩体)$",
            rf"^(?:请|帮我|给我|快|麻烦)?(?:定位|导航到|导航去|带我去)(?:最近的?|附近的?)(?:躲藏点|隧道|掩体)$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in find_write_patterns):
            return "find", True

        # Read-only BACKUP inquiries (MUST NOT write waypoint or mutate exclusions)
        backup_readonly_patterns = (
            r"^(?:请问)?(?:还有什么|有什么|看看|看下|查一下)?备选(?:躲避点|藏身点|避险点|消星点|点)(?:在哪|在哪里|在哪儿|是什么|吗)?$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in backup_readonly_patterns):
            return "backup", False

        # Read-only FIND inquiries (MUST NOT write waypoint or mutate exclusions)
        find_readonly_patterns = (
            rf"^(?:请问|现在|我现在)?(?:最近的?|附近的?){shelter_noun}(?:在哪|在哪里|在哪儿|怎么走|方向|是什么)?$",
            r"^(?:我现在|现在|请问)?(?:去哪|去哪里|去哪儿|往哪|往哪里)(?:躲|藏|躲避|消星|甩警|避险)$",
            rf"^(?:请|帮我|给我|请问)?(?:推荐|指一下|指引|查一下|看看)(?:一下)?(?:最近的?|附近的?|一个)?{shelter_noun}$",
        )
        if any(re.fullmatch(pat, cleaned) for pat in find_readonly_patterns):
            return "find", False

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

    def answer_question(
        self,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool = True,
    ) -> HudHint | None:
        if frame is not None:
            self.observe_frame(frame)
        q = question.casefold().strip()
        shelter_intent, wants_waypoint = self._classify_shelter_intent(q)
        if shelter_intent != "none":
            if not self._has_valid_pose_and_heading(frame):
                return HudHint(
                    game_id="gta5",
                    title="遥测位置数据不足",
                    body="暂未收到有效的玩家坐标或朝向，无法定位或切换避险点，请待游戏遥测恢复后重试。",
                    ttl_sec=8,
                )
            can_write = bool(wants_waypoint and allow_side_effects)
            wants_switch = shelter_intent == "switch"
            if can_write and wants_switch:
                ext_cur = (frame.extensions or {}) if frame is not None else {}
                raw_cur_sid = ext_cur.get("waypoint_session") or ext_cur.get("source_session")
                cur_sid = raw_cur_sid.strip() if isinstance(raw_cur_sid, str) and raw_cur_sid.strip() else None
                if self._manual_shelter_override is not None:
                    old_spot = self._manual_shelter_override[0]
                    self.coordinator.evasion_tracker.mark_spot_compromised(old_spot.spot_id)
                    self._manual_excluded_spot_ids.add(old_spot.spot_id)
                if (
                    self.coordinator.evasion_tracker._last_guidance is not None
                    and self.coordinator.evasion_tracker._last_guidance.recommended_spot is not None
                ):
                    old_spot = self.coordinator.evasion_tracker._last_guidance.recommended_spot
                    self.coordinator.evasion_tracker.mark_spot_compromised(old_spot.spot_id)
                    self._manual_excluded_spot_ids.add(old_spot.spot_id)
                if self._manual_shelter_override is None:
                    if self._observed_auto_spot is not None:
                        obs_spot_id, obs_sid = self._observed_auto_spot
                        if obs_sid is None or cur_sid is None or obs_sid == cur_sid:
                            self.coordinator.evasion_tracker.mark_spot_compromised(obs_spot_id)
                            self._manual_excluded_spot_ids.add(obs_spot_id)
                    frame_spot_id = self._resolve_observed_auto_spot_id(frame)
                    if frame_spot_id:
                        self.coordinator.evasion_tracker.mark_spot_compromised(frame_spot_id)
                        self._manual_excluded_spot_ids.add(frame_spot_id)
                exclude_ids = (
                    set(self._manual_excluded_spot_ids)
                    | self.coordinator.evasion_tracker.active_compromised_spot_ids()
                )
            elif can_write:
                self._manual_excluded_spot_ids.clear()
                self._observed_auto_spot = None
                exclude_ids = self.coordinator.evasion_tracker.active_compromised_spot_ids()
            else:
                exclude_ids = (
                    set(self._manual_excluded_spot_ids)
                    | self.coordinator.evasion_tracker.active_compromised_spot_ids()
                )
            resolved = nearest_shelter_guidance_from_frame(
                frame,
                waypoint_dir=self._waypoint_dir,
                exclude_spot_ids=exclude_ids or None,
                allow_waypoint=can_write,
                prefer_backup=(shelter_intent == "backup"),
                unverified_scope_note=(wants_waypoint and not allow_side_effects),
            )
            if resolved is None and wants_switch:
                return HudHint(
                    game_id="gta5",
                    title="附近避险点已遍历",
                    body="附近可用避险点已全部排除，未再重选旧点；建议先拉开距离或按小地图盲区机动。",
                    ttl_sec=8,
                )
            if resolved is not None:
                hint_dict, spot, _, _, wp_token = resolved
                if can_write:
                    ext = (frame.extensions or {}) if frame else {}
                    raw_sid = ext.get("waypoint_session") or ext.get("source_session")
                    sid = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else ""
                    if wp_token:
                        self._last_auto_evasion_wp = (sid, round(spot.x, 1), round(spot.y, 1), time.monotonic())
                        self._last_auto_wp_name = spot.name
                        self._pending_wp_session = sid
                        self._pending_wp_token = wp_token
                        self._confirmed_wp_token = None
                        self._rejected_wp_token = None
                    self._manual_shelter_override = (spot, time.monotonic() + 25.0, wp_token, sid or None)
                return HudHint.model_validate(hint_dict)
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
        # Legacy plugins can report a loaded cutscene during normal driving.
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
                guidance_bearing=coord.evasion.relative_bearing_deg if coord.primary_source != "mission" else None,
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

        # Read-only evasion recommendation tracking; map waypoints are written ONLY on explicit user requests
        # (e.g. explicitly activated fixed escape route, explicit shelter/switch query, or explicit L3 tier nav).
        ext_f = frame["extensions"]
        wanted_val = ext_f.get("wanted_level")
        escape_wp_status: str | None = None
        spot_switched_voice: str | None = None
        if not paused and isinstance(wanted_val, int) and wanted_val > 0:
            if escape_state is not None and not escape_state.get("cleared"):
                target_xy = escape_state.get("target_xy")
                session_id = raw.get("source_session")
                if (
                    isinstance(target_xy, (tuple, list))
                    and len(target_xy) == 2
                    and raw.get("waypoint_ready") is True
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
            elif coord and coord.evasion and coord.evasion.recommended_spot is not None:
                spot = coord.evasion.recommended_spot
                ext_f["evasion_recommended_spot_id"] = spot.spot_id
                prev_spot_name = self._last_recommended_spot_name
                if prev_spot_name and prev_spot_name != spot.name:
                    spot_switched_voice = spot.name
                self._last_recommended_spot_name = spot.name
            else:
                ext_f["evasion_recommended_spot_id"] = None
                self._last_recommended_spot_name = None
        else:
            self._last_auto_evasion_wp = None
            self._last_auto_wp_name = None
            self._last_recommended_spot_name = None
            self._last_evasion_wp_reminder = None

        # 0ms proactive voice coaching on key wanted evasion transitions
        if coord and not paused and isinstance(wanted_val, int) and wanted_val > 0:
            curr_flashing = (raw.get("player_status") or {}).get("stars_flashing") is True
            curr_ev_phase = coord.evasion.phase
            voice_rem = None
            if curr_ev_phase == "vehicle_critical" and self._prev_evasion_phase != "vehicle_critical":
                voice_rem = {
                    "key": "evasion_veh_critical",
                    "text": "车快报废了，减速换车或步行钻巷子。",
                    "cooldown_sec": 20.0,
                }
            elif curr_ev_phase == "re_exposed" and self._prev_evasion_phase != "re_exposed":
                voice_rem = {
                    "key": "evasion_reexposed",
                    "text": "被重新发现了，立刻拐弯切视线。",
                    "cooldown_sec": 18.0,
                }
            elif curr_flashing and self._prev_stars_flashing is False:
                voice_rem = {
                    "key": "evasion_flashing",
                    "text": "已脱离视线，找掩体别回大路。",
                    "cooldown_sec": 18.0,
                }
            elif spot_switched_voice:
                voice_rem = {
                    "key": "evasion_spot_switched",
                    "text": f"已切换新避险点，前往{spot_switched_voice}。",
                    "cooldown_sec": 12.0,
                }
            self._prev_stars_flashing = curr_flashing
            self._prev_evasion_phase = curr_ev_phase
            if voice_rem is not None:
                ext_f["voice_reminder"] = voice_rem
        else:
            if (not active and not paused and wanted_val == 0 and self._prev_evasion_phase
                    and escape_state is None):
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
