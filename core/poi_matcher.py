from __future__ import annotations

import math
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.models import TelemetryFrame, Vec3, compute_relative_bearing_deg


class PoiEntry(BaseModel):
    """Static point-of-interest anchor inside a game's knowledge pack."""

    model_config = ConfigDict(extra="allow")

    poi_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = "landmark"
    chapter: int | None = None
    zone_id: str | int
    position: Vec3
    trigger_radius: float = Field(default=8.0, gt=0)
    priority: int = 0
    ref_card_id: str | None = None
    summary: str | None = None
    tags: list[str] = Field(default_factory=list)


class MatchedPoi(BaseModel):
    """Distance- and bearing-enriched POI or live interactable match."""

    model_config = ConfigDict(extra="forbid")

    poi_id: str
    name: str
    category: str
    source: str
    distance_m: float
    relative_bearing_deg: float | None = None
    direction_label: str | None = None
    in_trigger_zone: bool = False
    zone_id: str | None = None
    position: Vec3 | None = None
    ref_card_id: str | None = None
    summary: str | None = None


class PoiMatchResult(BaseModel):
    """Result of matching current TelemetryFrame pose against POIs and live entities."""

    model_config = ConfigDict(extra="forbid")

    zone_id: str | None = None
    zone_display_name: str | None = None
    triggered_pois: list[MatchedPoi] = Field(default_factory=list)
    nearby_pois: list[MatchedPoi] = Field(default_factory=list)
    nearby_live_interactables: list[MatchedPoi] = Field(default_factory=list)


def bearing_to_direction_label(bearing_deg: float) -> str:
    """Convert signed relative bearing [-180, 180] into a concise Chinese directional phrase."""
    angle = ((bearing_deg + 180.0) % 360.0) - 180.0
    abs_deg = round(abs(angle))
    if abs_deg <= 20:
        return "正前方"
    if abs_deg >= 160:
        return "正后方"
    side = "右" if angle > 0 else "左"
    if abs_deg <= 65:
        return f"{side}前方 {abs_deg}°"
    if abs_deg <= 115:
        return f"{side}侧 {abs_deg}°"
    return f"{side}后方 {abs_deg}°"


def zones_match(
    frame_zone_id: str | int | None,
    target_zone_id: str | int | None,
    zone_group_divisor: int | None = None,
) -> bool:
    """Match two zone IDs either by integer group divisor or exact string equality."""
    if frame_zone_id is None or target_zone_id is None:
        return False
    if zone_group_divisor is not None and zone_group_divisor > 0:
        try:
            return int(frame_zone_id) // zone_group_divisor == int(target_zone_id) // zone_group_divisor
        except (TypeError, ValueError):
            pass
    return str(frame_zone_id) == str(target_zone_id)


def _distance_3d(a: Vec3, b: Vec3) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def _observer_yaw_deg(frame: TelemetryFrame) -> float | None:
    if frame.pose is None:
        return None
    if frame.pose.camera is not None and frame.pose.camera.yaw_deg is not None:
        return frame.pose.camera.yaw_deg
    return frame.pose.heading_yaw_deg


def match_pois(
    frame: TelemetryFrame,
    pois: list[PoiEntry],
    zone_names: dict[str, str] | None = None,
    zone_group_divisor: int | None = None,
    max_distance: float = 120.0,
    limit: int = 12,
) -> PoiMatchResult:
    """Match static POIs and live interactables with anti-spoiler chapter and zone filtering."""
    zone_id = str(frame.region.zone_id) if frame.region and frame.region.zone_id is not None else None
    zone_display = None
    if zone_id is not None and zone_names:
        zone_display = zone_names.get(zone_id)
    if zone_display is None and frame.region and frame.region.zone_name:
        zone_display = frame.region.zone_name

    observer_pos = frame.pose.position if frame.pose else None
    coord_sys = frame.pose.coord_system if frame.pose else None
    observer_yaw = _observer_yaw_deg(frame)

    current_chapter: int | None = None
    if frame.region and isinstance(frame.region.chapter, int):
        current_chapter = frame.region.chapter

    triggered: list[MatchedPoi] = []
    nearby: list[MatchedPoi] = []

    if observer_pos is not None:
        for poi in pois:
            if current_chapter is not None and poi.chapter is not None and poi.chapter > current_chapter:
                continue
            if zone_id is not None and not zones_match(zone_id, poi.zone_id, zone_group_divisor):
                continue

            dist = round(_distance_3d(observer_pos, poi.position), 2)
            if dist > max_distance:
                continue

            rel_bearing: float | None = None
            dir_label: str | None = None
            if observer_yaw is not None and coord_sys is not None:
                rel_bearing = round(
                    compute_relative_bearing_deg(observer_pos, observer_yaw, poi.position, coord_sys),
                    1,
                )
                dir_label = bearing_to_direction_label(rel_bearing)

            in_zone = dist <= poi.trigger_radius
            matched = MatchedPoi(
                poi_id=poi.poi_id,
                name=poi.name,
                category=poi.category,
                source="static_poi",
                distance_m=dist,
                relative_bearing_deg=rel_bearing,
                direction_label=dir_label,
                in_trigger_zone=in_zone,
                zone_id=str(poi.zone_id),
                position=poi.position,
                ref_card_id=poi.ref_card_id,
                summary=poi.summary,
            )
            if in_zone:
                triggered.append(matched)
            nearby.append(matched)

    triggered.sort(key=lambda item: item.distance_m)
    nearby.sort(key=lambda item: item.distance_m)

    live_matches: list[MatchedPoi] = []
    if observer_pos is not None and frame.entities and frame.entities.nearby_interactables:
        for idx, entity in enumerate(frame.entities.nearby_interactables):
            if entity.position is None:
                continue
            ent_zone = getattr(entity, "stage_id", None)
            if zone_id is not None and ent_zone is not None and not zones_match(zone_id, ent_zone, zone_group_divisor):
                continue
            dist = entity.distance
            if dist is None:
                dist = round(_distance_3d(observer_pos, entity.position), 2)
            if dist > max_distance:
                continue
            rel_bearing = None
            dir_label = None
            if observer_yaw is not None and coord_sys is not None:
                rel_bearing = round(
                    compute_relative_bearing_deg(observer_pos, observer_yaw, entity.position, coord_sys),
                    1,
                )
                dir_label = bearing_to_direction_label(rel_bearing)
            live_matches.append(
                MatchedPoi(
                    poi_id=f"live:{entity.id or idx}",
                    name=entity.name or str(entity.id or "未知物品"),
                    category=entity.kind or "interactable",
                    source="live_entity",
                    distance_m=round(float(dist), 2),
                    relative_bearing_deg=rel_bearing,
                    direction_label=dir_label,
                    in_trigger_zone=dist <= 5.0,
                    zone_id=str(ent_zone) if ent_zone is not None else None,
                    position=entity.position,
                    summary=f"数量 {getattr(entity, 'count', 1)}" if getattr(entity, "count", None) else None,
                )
            )
    live_matches.sort(key=lambda item: item.distance_m)

    return PoiMatchResult(
        zone_id=zone_id,
        zone_display_name=zone_display,
        triggered_pois=triggered,
        nearby_pois=nearby[:limit],
        nearby_live_interactables=live_matches[:limit],
    )
