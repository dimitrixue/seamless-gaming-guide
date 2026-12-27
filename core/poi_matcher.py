from __future__ import annotations

import html
import math
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.models import CoordSystem, EntityEntry, TelemetryFrame, Vec3, compute_relative_bearing_deg


class PoiEntry(BaseModel):
    """Static point-of-interest anchor inside a game's knowledge pack."""

    model_config = ConfigDict(extra="allow")

    poi_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = "landmark"
    item_ids: list[int | str] = Field(default_factory=list)
    item_names: list[str] = Field(default_factory=list)
    chapter: int | None = None
    zone_id: str | int
    across_zones: bool = False
    position: Vec3
    trigger_radius: float = Field(default=8.0, gt=0)
    priority: int = 0
    ref_card_id: str | None = None
    summary: str | None = None
    tags: list[str] = Field(default_factory=list)
    live_entity_id: str | int | None = None
    require_live_state: bool = False


class MatchedPoi(BaseModel):
    """Distance- and bearing-enriched POI or live interactable match."""

    model_config = ConfigDict(extra="forbid")

    poi_id: str
    name: str
    category: str
    source: str
    distance_m: float
    entity_id: str | int | None = None
    relative_bearing_deg: float | None = None
    direction_label: str | None = None
    vertical_label: str | None = None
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


class CollectibleNavItem(BaseModel):
    """Real-time directional navigation entry for an uncollected item/object."""

    model_config = ConfigDict(extra="forbid")

    item_id: str
    name: str
    kind: str
    kind_label: str
    distance_m: float
    horizontal_m: float | None = None
    height_delta_m: float | None = None
    direction_label: str
    arrow: str
    vertical_label: str | None = None
    is_nearby: bool = False
    zone_id: str | None = None


class CollectibleNavCounter(BaseModel):
    """Region-level counter for collectibles without exact 3D coordinates."""

    model_config = ConfigDict(extra="forbid")

    kind: str
    name: str
    kind_label: str
    remaining_count: int


class CollectibleNavSnapshot(BaseModel):
    """Snapshot of all uncollected items in the player's current region."""

    model_config = ConfigDict(extra="forbid")

    zone_id: str | None = None
    zone_display_name: str | None = None
    total_remaining: int = 0
    zone_complete: bool = False
    items: list[CollectibleNavItem] = Field(default_factory=list)
    counters: list[CollectibleNavCounter] = Field(default_factory=list)


class SpatialAnchor(BaseModel):
    """Anchor metadata used by the HUD to dynamically re-evaluate inline {{loc:...}} tokens."""

    model_config = ConfigDict(extra="forbid")

    poi_id: str
    name: str
    source: Literal["static_poi", "live_entity"] = "static_poi"
    entity_id: str | int | None = None
    zone_id: str | None = None
    position: Vec3
    trigger_radius: float = 2.5
    bearing_step_deg: float = Field(default=0, ge=0, le=180)
    missing_is_collected: bool = True


def _live_id(value: object) -> str | None:
    return (str(value).strip() or None) if value is not None else None


def bearing_to_direction_label(bearing_deg: float) -> str:
    """Convert signed relative bearing [-180, 180] into an 8-way Chinese direction label (no degrees)."""
    angle = ((bearing_deg + 180.0) % 360.0) - 180.0
    abs_deg = abs(angle)
    if abs_deg <= 22.5:
        return "正前方"
    if abs_deg > 157.5:
        return "正后方"
    side = "右" if angle > 0 else "左"
    if abs_deg <= 67.5:
        return f"{side}前方"
    if abs_deg <= 112.5:
        return f"{side}侧"
    return f"{side}后方"


def bearing_to_arrow(bearing_deg: float) -> str:
    """Convert signed relative bearing [-180, 180] into an 8-way Unicode arrow."""
    angle = ((bearing_deg + 180.0) % 360.0) - 180.0
    abs_deg = abs(angle)
    if abs_deg <= 22.5:
        return "↑"
    if abs_deg > 157.5:
        return "↓"
    right = angle > 0
    if abs_deg <= 67.5:
        return "↗" if right else "↖"
    if abs_deg <= 112.5:
        return "→" if right else "←"
    return "↘" if right else "↙"


def vertical_delta_to_label(
    observer_pos: Vec3 | None,
    target_pos: Vec3 | None,
    coord_sys: CoordSystem | None,
    threshold_m: float = 1.8,
) -> str | None:
    """Return '上方'/'下方' when vertical separation exceeds threshold_m, else None."""
    if observer_pos is None or target_pos is None:
        return None
    up_axis = coord_sys.up_axis if coord_sys is not None else "y"
    delta = (target_pos.z - observer_pos.z) if up_axis == "z" else (target_pos.y - observer_pos.y)
    if delta >= threshold_m:
        return "上方"
    if delta <= -threshold_m:
        return "下方"
    return None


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


def resolve_zone_display_name(
    zone_id: str | int | None,
    zone_names: dict[str, str] | None = None,
    zone_group_divisor: int | None = None,
    fallback_name: str | None = None,
) -> str | None:
    """Resolve localized zone name by exact ID, group base ID, same-group match, then fallback."""
    if zone_id is not None and zone_names:
        zid_str = str(zone_id)
        if zid_str in zone_names:
            return zone_names[zid_str]
        if zone_group_divisor is not None and zone_group_divisor > 0:
            try:
                base_id = str((int(zid_str) // zone_group_divisor) * zone_group_divisor)
                if base_id in zone_names:
                    return zone_names[base_id]
            except (TypeError, ValueError):
                pass
            for cand_id, cand_name in zone_names.items():
                if zones_match(zid_str, cand_id, zone_group_divisor):
                    return cand_name
    if fallback_name:
        return fallback_name
    return str(zone_id) if zone_id is not None else None


def _distance_3d(a: Vec3, b: Vec3) -> float:
    return math.sqrt((a.x - b.x) ** 2 + (a.y - b.y) ** 2 + (a.z - b.z) ** 2)


def observer_yaw_deg(frame: TelemetryFrame) -> float | None:
    if frame.pose is None:
        return None
    if frame.pose.camera is not None and frame.pose.camera.yaw_deg is not None:
        return frame.pose.camera.yaw_deg
    return frame.pose.heading_yaw_deg


def owned_items(frame: TelemetryFrame) -> tuple[frozenset[str], frozenset[str]]:
    """Normalize adapter summaries and older frames that only contain item records."""
    ext = frame.extensions or {}
    ids = {str(i).strip() for key in ("owned_item_ids", "collected_item_ids")
           for i in (ext.get(key) or []) if i is not None}
    names = {str(n).strip().casefold() for n in (ext.get("owned_item_names") or []) if n}
    for key in ("current_weapon", "weapons", "equipped_weapons", "inventory"):
        records = ext.get(key)
        for item in records if isinstance(records, list) else [records]:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("count"), (int, float)) and item["count"] <= 0:
                continue
            if item.get("item_id") is not None:
                ids.add(str(item["item_id"]))
            if item.get("name"):
                names.add(str(item["name"]).strip().casefold())
    return frozenset(ids), frozenset(names)


def completed_item_ids(frame: TelemetryFrame, pois: list[PoiEntry], divisor: int | None) -> frozenset[str]:
    """Missing drops are evidence only with a positive, same-area item observation."""
    owned, names = owned_items(frame)
    completed = set(owned)
    zone = frame.region.zone_id if frame.region else None
    live = set()
    if frame.capabilities and frame.capabilities.entities and frame.entities:
        for item in frame.entities.nearby_interactables or []:
            stage = getattr(item, "stage_id", None)
            if item.id is None or (stage is not None and not zones_match(zone, stage, divisor)):
                continue
            if item.status == "collected":
                completed.add(str(item.id))
            elif item.position is not None or stage is not None:
                live.add(str(item.id))
    for poi in pois:
        if not poi.item_ids:
            continue
        linked = {str(i) for i in poi.item_ids}
        if (linked & owned or any(name.strip().casefold() in names for name in poi.item_names)
                or (live and not (frame.extensions or {}).get("inventory_unavailable") and poi.category in {"weapon", "key_item"}
                    and zones_match(zone, poi.zone_id, divisor) and not linked & live)):
            completed.update(linked)
    return frozenset(completed)


def match_pois(
    frame: TelemetryFrame,
    pois: list[PoiEntry],
    zone_names: dict[str, str] | None = None,
    zone_group_divisor: int | None = None,
    max_distance: float = 120.0,
    limit: int = 12,
    *,
    completed: frozenset[str] | None = None,
    priority_live_kinds: set[str] | None = None,
) -> PoiMatchResult:
    """Match static POIs and live interactables with anti-spoiler chapter and zone filtering."""
    zone_id = str(frame.region.zone_id) if frame.region and frame.region.zone_id is not None else None
    zone_display = resolve_zone_display_name(
        zone_id,
        zone_names=zone_names,
        zone_group_divisor=zone_group_divisor,
        fallback_name=frame.region.zone_name if frame.region else None,
    )

    observer_pos = frame.pose.position if frame.pose else None
    coord_sys = frame.pose.coord_system if frame.pose else None
    observer_yaw = observer_yaw_deg(frame)

    current_chapter: int | None = None
    if frame.region and isinstance(frame.region.chapter, int):
        current_chapter = frame.region.chapter

    if completed is None:
        completed = completed_item_ids(frame, pois, zone_group_divisor)
    triggered: list[MatchedPoi] = []
    nearby: list[MatchedPoi] = []

    if observer_pos is not None:
        live_by_id: dict[str, Any] = {}
        if frame.entities and frame.entities.nearby_interactables:
            for ent in frame.entities.nearby_interactables:
                eid = _live_id(ent.id)
                if eid is not None:
                    live_by_id[eid] = ent
        for poi in pois:
            if poi.poi_id in completed or any(str(i) in completed for i in poi.item_ids):
                continue
            if current_chapter is not None and poi.chapter is not None and poi.chapter > current_chapter:
                continue
            if zone_id is not None and not poi.across_zones and not zones_match(zone_id, poi.zone_id, zone_group_divisor):
                continue
            if poi.require_live_state:
                lid = _live_id(poi.live_entity_id)
                ent = live_by_id.get(lid) if lid is not None else None
                if ent is None or ent.status in {"collected", "opened"}:
                    continue

            dist = round(_distance_3d(observer_pos, poi.position), 2)
            if dist > max_distance:
                continue

            rel_bearing: float | None = None
            dir_label: str | None = None
            vert_label = vertical_delta_to_label(observer_pos, poi.position, coord_sys)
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
                vertical_label=vert_label,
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
            if entity.position is None or entity.status == "collected":
                continue
            if entity.kind in {"weapon", "key_item"} and str(entity.id) in completed:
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
            vert_label = vertical_delta_to_label(observer_pos, entity.position, coord_sys)
            if observer_yaw is not None and coord_sys is not None:
                rel_bearing = round(
                    compute_relative_bearing_deg(observer_pos, observer_yaw, entity.position, coord_sys),
                    1,
                )
                dir_label = bearing_to_direction_label(rel_bearing)
            ent_zone_str = str(ent_zone) if ent_zone is not None else None
            summary_parts: list[str] = []
            if ent_zone_str and zone_names and ent_zone_str in zone_names:
                summary_parts.append(f"位于{zone_names[ent_zone_str]}")
            if getattr(entity, "count", None):
                summary_parts.append(f"数量 {getattr(entity, 'count', 1)}")
            live_matches.append(
                MatchedPoi(
                    poi_id=f"live:{entity.id if entity.id is not None else f'anon:{idx}'}",
                    entity_id=entity.id,
                    name=entity.name or str(entity.id or "未知物品"),
                    category=entity.kind or "interactable",
                    source="live_entity",
                    distance_m=round(float(dist), 2),
                    relative_bearing_deg=rel_bearing,
                    direction_label=dir_label,
                    vertical_label=vert_label,
                    in_trigger_zone=dist <= 5.0,
                    zone_id=ent_zone_str,
                    position=entity.position,
                    summary=" · ".join(summary_parts) or None,
                )
            )
    # Item type IDs can repeat. Allocate tokens in spatial order before distance sorting.
    occurrences: dict[str, int] = {}
    for item in sorted(live_matches, key=lambda p: (p.zone_id or "", p.position.x, p.position.y, p.position.z)):
        pid = item.poi_id
        occurrences[pid] = occurrences.get(pid, 0) + 1
        if occurrences[pid] > 1:
            item.poi_id = f"{pid}:{occurrences[pid]}"
    live_matches.sort(key=lambda item: item.distance_m)
    if priority_live_kinds:
        prio_set = {str(k).strip().lower() for k in priority_live_kinds if str(k).strip()}
        prioritized = [item for item in live_matches if (item.category or "").strip().lower() in prio_set]
        others = [item for item in live_matches if (item.category or "").strip().lower() not in prio_set]
        reserve_for_others = min(len(others), max(0, limit - max(6, limit // 2)))
        prio_take = min(len(prioritized), max(0, limit - reserve_for_others))
        selected_live = [*prioritized[:prio_take], *others][:limit]
    else:
        selected_live = live_matches[:limit]

    return PoiMatchResult(
        zone_id=zone_id,
        zone_display_name=zone_display,
        triggered_pois=triggered,
        nearby_pois=nearby[:limit],
        nearby_live_interactables=selected_live,
    )


def build_collectible_navigation(
    frame: TelemetryFrame,
    collectible_kinds: list[str] | set[str],
    kind_labels: dict[str, str] | None = None,
    zone_names: dict[str, str] | None = None,
    zone_group_divisor: int | None = None,
    proximity_radius_m: float = 2.5,
    vertical_threshold_m: float = 1.8,
    static_pois: list[PoiEntry] | None = None,
) -> CollectibleNavSnapshot:
    """Compute real-time dynamic distance & 8-way direction for all uncollected items in the active zone."""
    zone_id = str(frame.region.zone_id) if frame.region and frame.region.zone_id is not None else None
    zone_display = resolve_zone_display_name(
        zone_id,
        zone_names=zone_names,
        zone_group_divisor=zone_group_divisor,
        fallback_name=frame.region.zone_name if frame.region else None,
    )

    allowed_kinds = {str(k).strip().lower() for k in collectible_kinds if str(k).strip()}
    labels = kind_labels or {}

    observer_pos = frame.pose.position if frame.pose else None
    coord_sys = frame.pose.coord_system if frame.pose else None
    observer_yaw = observer_yaw_deg(frame)

    items: list[CollectibleNavItem] = []
    counter_map: dict[tuple[str, str], int] = {}

    live_entities = list(frame.entities.nearby_interactables or []) if frame.entities else []
    if static_pois:
        collected_ids, _ = owned_items(frame)
        live_entities = [
            *live_entities,
            *(
                EntityEntry(id=poi.poi_id, name=poi.name, kind=poi.category, position=poi.position)
                for poi in static_pois
                if poi.poi_id not in collected_ids
            ),
        ]
    if live_entities:
        for idx, entity in enumerate(live_entities):
            if entity.status in {"collected", "opened"}:
                continue
            kind = str(entity.kind or "interactable").strip().lower()
            if allowed_kinds and kind not in allowed_kinds:
                continue
            ent_zone = getattr(entity, "stage_id", None)
            if zone_id is not None and ent_zone is not None and not zones_match(zone_id, ent_zone, zone_group_divisor):
                continue

            kind_label = labels.get(kind, kind)
            name = entity.name or str(entity.id or kind_label or "未命名收集物")

            if entity.position is None:
                counter_map[(kind, name)] = counter_map.get((kind, name), 0) + 1
                continue

            if observer_pos is None:
                continue

            dist = round(_distance_3d(observer_pos, entity.position), 1)
            up_axis = coord_sys.up_axis if coord_sys is not None else "y"
            dx = entity.position.x - observer_pos.x
            if up_axis == "z":
                horiz = round(math.hypot(dx, entity.position.y - observer_pos.y), 1)
                h_delta = round(entity.position.z - observer_pos.z, 1)
            else:
                horiz = round(math.hypot(dx, entity.position.z - observer_pos.z), 1)
                h_delta = round(entity.position.y - observer_pos.y, 1)
            vert_label = vertical_delta_to_label(
                observer_pos,
                entity.position,
                coord_sys,
                threshold_m=vertical_threshold_m,
            )
            if dist <= proximity_radius_m:
                is_nearby = True
                dir_label = "就在附近"
                arrow = "◎"
            else:
                is_nearby = False
                if observer_yaw is not None and coord_sys is not None:
                    bearing = compute_relative_bearing_deg(observer_pos, observer_yaw, entity.position, coord_sys)
                    dir_label = bearing_to_direction_label(bearing)
                    arrow = bearing_to_arrow(bearing)
                else:
                    dir_label = "附近区域"
                    arrow = "•"

            items.append(
                CollectibleNavItem(
                    item_id=f"{entity.id or idx}",
                    name=name,
                    kind=kind,
                    kind_label=kind_label,
                    distance_m=dist,
                    horizontal_m=horiz,
                    height_delta_m=h_delta,
                    direction_label=dir_label,
                    arrow=arrow,
                    vertical_label=vert_label,
                    is_nearby=is_nearby,
                    zone_id=str(ent_zone) if ent_zone is not None else None,
                )
            )

    items.sort(key=lambda it: (it.distance_m, it.name))
    counters = [
        CollectibleNavCounter(
            kind=k,
            name=n,
            kind_label=labels.get(k, k),
            remaining_count=cnt,
        )
        for (k, n), cnt in sorted(counter_map.items(), key=lambda entry: entry[0])
    ]
    total = len(items) + sum(c.remaining_count for c in counters)
    caps_entities = frame.capabilities.entities if frame.capabilities else True
    zone_complete = bool(
        caps_entities is not False
        and (frame.extensions or {}).get("collection_zone_complete") is True
        and total == 0
    )
    return CollectibleNavSnapshot(
        zone_id=zone_id,
        zone_display_name=zone_display,
        total_remaining=total,
        zone_complete=zone_complete,
        items=items,
        counters=counters,
    )


def compact_vertical_token(vertical_label: str | None) -> str:
    if vertical_label == "上方":
        return "上"
    if vertical_label == "下方":
        return "下"
    return ""


def format_compact_nav_tag(
    distance_m: float,
    arrow: str,
    vertical_label: str | None,
    *,
    is_nearby: bool,
    inline: bool = False,
) -> str:
    """Format compact 8-way arrow + optional vertical layer ('上'/'下') + distance tag."""
    v = compact_vertical_token(vertical_label)
    if is_nearby:
        near_word = "就在附近" if inline else "近"
        return f"◎ {v} {near_word}" if v else f"◎ {near_word}"
    dist_txt = f"{round(distance_m)}m"
    return f"{arrow} {v} {dist_txt}" if v else f"{arrow} {dist_txt}"


def build_supply_navigation(
    frame: TelemetryFrame,
    supply_kinds: list[str] | set[str],
    kind_labels: dict[str, str] | None = None,
    zone_names: dict[str, str] | None = None,
    zone_group_divisor: int | None = None,
    max_items: int = 6,
    proximity_radius_m: float = 2.5,
    vertical_threshold_m: float = 1.8,
    valuable_kinds: list[str] | set[str] | None = None,
    priority_kinds: list[str] | set[str] | None = None,
) -> CollectibleNavSnapshot:
    """Build state-aware live directional checklist for valuables and supplies."""
    kinds_order = [str(k).strip().lower() for k in supply_kinds if str(k).strip()]
    base = build_collectible_navigation(
        frame,
        collectible_kinds=kinds_order,
        kind_labels=kind_labels,
        zone_names=zone_names,
        zone_group_divisor=zone_group_divisor,
        proximity_radius_m=proximity_radius_m,
        vertical_threshold_m=vertical_threshold_m,
    )
    val_kinds = {
        str(k).strip().lower()
        for k in (valuable_kinds if valuable_kinds is not None else ["valuable"])
        if str(k).strip()
    }
    prio_list = [
        str(k).strip().lower()
        for k in (priority_kinds or [])
        if str(k).strip()
    ]
    prio_rank = {k: (-len(prio_list) + idx) for idx, k in enumerate(prio_list)}
    prio_kinds = set(prio_rank.keys())
    urgent_kinds: set[str] = set()
    urgent_item_ids: set[str] = set()
    deprioritized_item_ids: set[str] = set()
    ext = frame.extensions if isinstance(frame.extensions, dict) else {}
    ext_low = ext.get("low_supply_kinds")
    if isinstance(ext_low, (list, tuple, set)):
        urgent_kinds.update(str(k).strip().lower() for k in ext_low if str(k).strip())
    ext_urgent_ids = ext.get("urgent_supply_item_ids")
    if isinstance(ext_urgent_ids, (list, tuple, set)):
        urgent_item_ids.update(str(k).strip() for k in ext_urgent_ids if k is not None and str(k).strip())
    ext_deprio_ids = ext.get("deprioritized_supply_item_ids")
    if isinstance(ext_deprio_ids, (list, tuple, set)):
        deprioritized_item_ids.update(str(k).strip() for k in ext_deprio_ids if k is not None and str(k).strip())
    if (
        frame.vitals is not None
        and frame.vitals.health_ratio is not None
        and float(frame.vitals.health_ratio) < 0.55
    ):
        urgent_kinds.add("healing")

    combat_supply_kinds = {
        k for k in [kind for kind in kinds_order if kind not in val_kinds and kind not in prio_kinds][:3]
    }

    def _priority_tier(it: CollectibleNavItem) -> int:
        if it.item_id in deprioritized_item_ids:
            return 4
        if it.kind in prio_rank:
            return prio_rank[it.kind]
        if it.item_id in urgent_item_ids or it.kind in urgent_kinds:
            return 0
        if it.kind in val_kinds:
            return 1
        if it.kind in combat_supply_kinds:
            return 2
        return 3

    sorted_items = sorted(
        base.items,
        key=lambda it: (_priority_tier(it), it.distance_m, it.name),
    )
    return CollectibleNavSnapshot(
        zone_id=base.zone_id,
        zone_display_name=base.zone_display_name,
        total_remaining=len(sorted_items),
        items=sorted_items[: max(1, max_items)],
        counters=[],
    )


_LOC_TOKEN_RE = re.compile(r"[ \t]*\{\{loc:([^}]+)\}\}[ \t]*")


def resolve_anchor_state(
    anchor: SpatialAnchor,
    frame: TelemetryFrame | None,
    *,
    zone_group_divisor: int | None = None,
    proximity_radius_m: float = 2.5,
    vertical_threshold_m: float = 1.8,
) -> dict[str, Any]:
    """Evaluate a SpatialAnchor against current frame (including live pickup detection)."""
    if frame is None:
        return {"status": "static", "text": "", "bearing_deg": None, "distance_m": None}

    if anchor.source == "static_poi" and anchor.poi_id in ((frame.extensions or {}).get("collected_item_ids") or []):
        return {"status": "collected", "text": "✓ 已拾取", "bearing_deg": None, "distance_m": 0.0}

    if anchor.source == "live_entity":
        anchor_lid = _live_id(anchor.entity_id)
        if not anchor.missing_is_collected:
            if anchor_lid is None or frame.entities is None or (frame.capabilities and frame.capabilities.entities is False):
                return {"status": "unknown", "text": "", "bearing_deg": None, "distance_m": None, "vertical_label": None}
            updates = (frame.extensions or {}).get("collection_updates") or []
            for upd in updates:
                if isinstance(upd, dict) and _live_id(upd.get("id")) == anchor_lid and upd.get("status") in {"collected", "opened"}:
                    return {"status": "collected", "text": "✓ 已拾取", "bearing_deg": None, "distance_m": 0.0}
    if anchor.source == "live_entity" and frame.entities is not None:
        anchor_lid = _live_id(anchor.entity_id)
        frame_zone = str(frame.region.zone_id) if frame.region and frame.region.zone_id is not None else None
        same_zone = (
            anchor.zone_id is None
            or frame_zone is None
            or zones_match(frame_zone, anchor.zone_id, zone_group_divisor)
        )
        if same_zone:
            still_present = False
            for ent in frame.entities.nearby_interactables or []:
                ent_lid = _live_id(ent.id)
                id_match = anchor_lid is not None and ent_lid is not None and ent_lid == anchor_lid
                name_match = bool(anchor.missing_is_collected and ent.name and ent.name == anchor.name)
                if not (id_match or name_match):
                    continue
                stage = getattr(ent, "stage_id", None)
                if stage is not None and anchor.zone_id is not None and not zones_match(anchor.zone_id, stage, zone_group_divisor):
                    continue
                if ent.position is not None and _distance_3d(ent.position, anchor.position) > 1.5:
                    continue
                if ent.status in {"collected", "opened"}:
                    return {"status": "collected", "text": "✓ 已拾取", "bearing_deg": None, "distance_m": 0.0}
                still_present = True
                break
            if not still_present:
                if not anchor.missing_is_collected or (frame.extensions or {}).get("inventory_unavailable"):
                    return {"status": "unknown", "text": "", "bearing_deg": None, "distance_m": None, "vertical_label": None}
                return {"status": "collected", "text": "✓ 已拾取", "bearing_deg": None, "distance_m": 0.0}

    observer_pos = frame.pose.position if frame.pose else None
    coord_sys = frame.pose.coord_system if frame.pose else None
    observer_yaw = observer_yaw_deg(frame)
    if observer_pos is None:
        return {"status": "static", "text": "附近区域", "bearing_deg": None, "distance_m": None}

    dist = round(_distance_3d(observer_pos, anchor.position), 1)
    vert_label = vertical_delta_to_label(
        observer_pos,
        anchor.position,
        coord_sys,
        threshold_m=vertical_threshold_m,
    )
    bearing: float | None = None
    arrow = "•"
    if observer_yaw is not None and coord_sys is not None:
        bearing = round(
            compute_relative_bearing_deg(observer_pos, observer_yaw, anchor.position, coord_sys),
            1,
        )
        if anchor.bearing_step_deg and anchor.bearing_step_deg > 0:
            step = float(anchor.bearing_step_deg)
            bearing = ((round(bearing / step) * step + 180.0) % 360.0) - 180.0
        arrow = bearing_to_arrow(bearing)

    is_nearby = dist <= min(proximity_radius_m, anchor.trigger_radius or proximity_radius_m)
    text = format_compact_nav_tag(dist, arrow, vert_label, is_nearby=is_nearby, inline=True)
    return {
        "status": "nearby" if is_nearby else "active",
        "text": text,
        "bearing_deg": bearing,
        "distance_m": dist,
        "vertical_label": vert_label,
    }


def render_inline_spatial_text(
    template: str,
    anchors: dict[str, SpatialAnchor],
    frame: TelemetryFrame | None,
    *,
    as_html: bool = False,
    accent_color: str = "#D49B38",
    safe_color: str = "#4FB382",
    zone_group_divisor: int | None = None,
) -> str:
    """Replace {{loc:poi_id}} placeholders with live space-padded directional tags."""
    if not template:
        return ""
    parts: list[str] = []
    pos = 0
    for match in _LOC_TOKEN_RE.finditer(template):
        before = template[pos : match.start()]
        poi_id = match.group(1).strip()
        anchor = anchors.get(poi_id)

        if anchor is not None and frame is not None and frame.pose and frame.pose.position is not None:
            state = resolve_anchor_state(
                anchor,
                frame,
                zone_group_divisor=zone_group_divisor,
            )
            tag_text = str(state["text"] or "").strip()
            status = state["status"]
        else:
            tag_text = ""
            status = "missing"

        if as_html:
            parts.append(html.escape(before).replace("\n", "<br/>"))
            if tag_text:
                color = safe_color if status in ("collected", "nearby") else accent_color
                parts.append(f" <b style='color:{color};'>{html.escape(tag_text)}</b> ")
        else:
            parts.append(before)
            if tag_text:
                parts.append(f" {tag_text} ")
        pos = match.end()

    tail = template[pos:]
    parts.append(html.escape(tail).replace("\n", "<br/>") if as_html else tail)
    result = "".join(parts)
    if not as_html:
        result = re.sub(r"[ \t]{2,}", " ", result)
    return result.strip()
