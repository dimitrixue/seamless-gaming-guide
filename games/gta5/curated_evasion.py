"""Curated nine-hideout, three-tier multi-stage evasion navigation router for GTA V.

Loads nine verified multi-stage hideouts, including Alta, Carson and Little Seoul,
from ``games/gta5/knowledge/curated_evasion_routes.json``
with optional hot-reload overrides from ``data/runtime/curated_evasion_routes.json``.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import json
import math
from pathlib import Path
import time
from typing import Any

from core.runtime_paths import RUNTIME

from .evasion_copilot import (
    bearing_to_direction_label,
    compute_relative_bearing_deg_z_up,
)

DEFAULT_CURATED_ROUTES_PATH = Path(__file__).resolve().parent / "knowledge" / "curated_evasion_routes.json"
RUNTIME_CURATED_ROUTES_PATH = RUNTIME / "curated_evasion_routes.json"

LOG = logging.getLogger(__name__)

_CACHE: dict[tuple[str, str | None], tuple[tuple[int | None, int | None], tuple[CuratedRoute, ...]]] = {}


@dataclass(frozen=True)
class CuratedStage:
    stage_id: str
    stage_num: int
    x: float
    y: float
    z: float
    radius_m: float
    max_dz: float
    label: str
    sub: str
    hud_title: str
    hud_body: str
    hold_spot: bool = False
    write_map_waypoint: bool = True
    entry_anchor: bool = False
    require_interior_ids: tuple[int, ...] = ()
    trigger_interior_ids: tuple[int, ...] = ()
    voice_prompt: str = ""
    arrived_voice_prompt: str = ""


TIER_BONUS_M: dict[str, float] = {
    "highest": 650.0,
    "medium": 250.0,
    "low": 0.0,
}


@dataclass(frozen=True)
class CuratedRoute:
    route_id: str
    display_name: str
    short_name: str
    aliases: tuple[str, ...]
    stages: tuple[CuratedStage, ...]
    priority_bias_m: float = 0.0
    priority_tier: str = ""
    priority_label: str = ""
    hide_stage_counter: bool = False


@dataclass(frozen=True)
class CuratedNavState:
    route: CuratedRoute
    stage: CuratedStage
    stage_index: int
    total_stages: int
    distance_m: float
    bearing_deg: float
    direction_label: str
    vertical_label: str
    arrived_final: bool
    stage_changed: bool
    nav: dict[str, Any]
    hud_title: str
    hud_body: str
    rerouted_reason: str | None = None
    previous_route_id: str | None = None


def _parse_finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except (OverflowError, ValueError, TypeError):
        return None
    return val if math.isfinite(val) else None


def _parse_int_tuple(value: Any) -> tuple[int, ...] | None:
    if not isinstance(value, list) or any(type(item) is not int or item <= 0 for item in value):
        return None
    return tuple(value)


def _parse_routes_payload(raw: Any) -> tuple[CuratedRoute, ...] | None:
    if not isinstance(raw, dict):
        return None
    items = raw.get("routes")
    if not isinstance(items, list) or not items:
        return None
    routes: list[CuratedRoute] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            return None
        route_id = str(item.get("route_id") or "").strip()
        if not route_id or route_id in seen_ids:
            return None
        seen_ids.add(route_id)
        display_name = str(item.get("display_name") or route_id).strip()
        short_name = str(item.get("short_name") or display_name).strip()
        raw_aliases = item.get("aliases")
        aliases = (
            tuple(str(a).strip() for a in raw_aliases if isinstance(a, str) and a.strip())
            if isinstance(raw_aliases, list)
            else ()
        )
        raw_stages = item.get("stages")
        if not isinstance(raw_stages, list) or not raw_stages:
            return None
        stages: list[CuratedStage] = []
        for idx, st in enumerate(raw_stages):
            if not isinstance(st, dict):
                return None
            x = _parse_finite(st.get("x"))
            y = _parse_finite(st.get("y"))
            z = _parse_finite(st.get("z"))
            radius_m = _parse_finite(st.get("radius_m"))
            max_dz = _parse_finite(st.get("max_dz", 10.0))
            if x is None or y is None or z is None or radius_m is None or radius_m <= 0.0:
                return None
            # Generous GTA world bounds; reject malformed packs rather than weakening gates.
            if max_dz is None or not 0.0 < max_dz <= 1000.0:
                return None
            if any(abs(v) > 100000.0 for v in (x, y, z)) or radius_m > 1000.0:
                return None
            stage_id = str(st.get("id") or f"{route_id}_stage_{idx + 1}").strip()
            stage_num_raw = st.get("stage")
            stage_num = int(stage_num_raw) if isinstance(stage_num_raw, int) and not isinstance(stage_num_raw, bool) else (idx + 1)
            label = str(st.get("label") or f"{short_name} ({idx + 1}/{len(raw_stages)})").strip()
            sub = str(st.get("sub") or "按指引前往下一个避险入口").strip()
            hud_title = str(st.get("hud_title") or f"消星导航 · {short_name} ({idx + 1}/{len(raw_stages)})").strip()
            hud_body = str(st.get("hud_body") or sub).strip()
            hold_spot = st.get("hold_spot") is True
            write_map_waypoint = st.get("write_map_waypoint", True) is not False
            entry_anchor = st.get("entry_anchor") is True
            require_interior_ids = _parse_int_tuple(st["require_interior_ids"]) if "require_interior_ids" in st else ()
            trigger_interior_ids = _parse_int_tuple(st["trigger_interior_ids"]) if "trigger_interior_ids" in st else ()
            if require_interior_ids is None or trigger_interior_ids is None:
                return None
            voice_prompt = str(st.get("voice_prompt") or "").strip()
            arrived_voice_prompt = str(st.get("arrived_voice_prompt") or "").strip()
            stages.append(
                CuratedStage(
                    stage_id=stage_id,
                    stage_num=stage_num,
                    x=x,
                    y=y,
                    z=z,
                    radius_m=radius_m,
                    max_dz=max_dz,
                    label=label,
                    sub=sub,
                    hud_title=hud_title,
                    hud_body=hud_body,
                    hold_spot=hold_spot,
                    write_map_waypoint=write_map_waypoint,
                    entry_anchor=entry_anchor,
                    require_interior_ids=require_interior_ids,
                    trigger_interior_ids=trigger_interior_ids,
                    voice_prompt=voice_prompt,
                    arrived_voice_prompt=arrived_voice_prompt,
                )
            )
        priority_bias_raw = _parse_finite(item.get("priority_bias_m", 0.0))
        priority_bias_m = max(0.0, priority_bias_raw) if priority_bias_raw is not None else 0.0
        raw_tier = str(item.get("priority_tier") or "").strip().lower()
        priority_tier = raw_tier if raw_tier in TIER_BONUS_M else ""
        priority_label = str(item.get("priority_label") or "").strip()
        hide_stage_counter = item.get("hide_stage_counter") is True
        routes.append(
            CuratedRoute(
                route_id=route_id,
                display_name=display_name,
                short_name=short_name,
                aliases=aliases,
                stages=tuple(stages),
                priority_bias_m=priority_bias_m,
                priority_tier=priority_tier,
                priority_label=priority_label,
                hide_stage_counter=hide_stage_counter,
            )
        )
    return tuple(routes) if routes else None


def _file_mtime_ns(path: Path | None) -> int | None:
    if path is None:
        return None
    try:
        return path.stat().st_mtime_ns if path.is_file() else None
    except OSError:
        return None


def _load_json_routes(path: Path | None) -> tuple[CuratedRoute, ...] | None:
    if path is None or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return _parse_routes_payload(raw)


def load_curated_evasion_routes(
    default_path: Path | None = None,
    custom_path: Path | None = None,
) -> tuple[CuratedRoute, ...]:
    """Load curated routes with mtime-aware hot reload from custom_path over default_path."""
    eff_default = default_path if default_path is not None else DEFAULT_CURATED_ROUTES_PATH
    eff_custom = custom_path
    key = (str(eff_default), str(eff_custom) if eff_custom is not None else None)
    stamp = (_file_mtime_ns(eff_default), _file_mtime_ns(eff_custom))
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    override = _load_json_routes(eff_custom)
    source = eff_custom if override else eff_default
    routes = override or _load_json_routes(eff_default) or ()
    try:
        version = json.loads(source.read_text(encoding="utf-8-sig")).get("schema_version", "unknown")
    except (OSError, ValueError):
        version = "unavailable"
    LOG.info("Curated routes source=%s version=%s routes=%d stages=%d", source, version, len(routes), sum(len(r.stages) for r in routes))
    if override:
        LOG.warning("Runtime hot override %s replaces the complete default nine-route pack (no merge); routes=%d version=%s", source, len(routes), version)
    elif eff_custom is not None and eff_custom.exists():
        try:
            bad_version = json.loads(eff_custom.read_text(encoding="utf-8-sig")).get("schema_version", "unknown")
        except (OSError, ValueError, AttributeError):
            bad_version = "unavailable"
        LOG.warning("Invalid runtime route override source=%s version=%s; safely falling back to default %s (%d routes)", eff_custom, bad_version, eff_default, len(routes))
    _CACHE[key] = (stamp, routes)
    return routes


def _within_stage(
    stage: CuratedStage,
    px: float,
    py: float,
    pz: float | None,
    interior_id: int | None = None,
) -> bool:
    gated = bool(stage.require_interior_ids or stage.trigger_interior_ids)
    if gated and (interior_id is None or _parse_finite(pz) is None):
        return False
    if pz is not None and (_parse_finite(pz) is None or abs(stage.z - pz) > stage.max_dz):
        return False
    if stage.require_interior_ids and interior_id not in stage.require_interior_ids:
        return False
    if stage.trigger_interior_ids and interior_id not in stage.trigger_interior_ids:
        return False
    dist = math.hypot(stage.x - px, stage.y - py)
    radius = max(stage.radius_m, 75.0) if stage.trigger_interior_ids else stage.radius_m
    return dist <= radius


def _pick_initial_stage_index(
    route: CuratedRoute,
    px: float,
    py: float,
    pz: float | None,
    interior_id: int | None = None,
) -> tuple[int, bool]:
    last_idx = len(route.stages) - 1
    for k in range(last_idx, -1, -1):
        if _within_stage(route.stages[k], px, py, pz, interior_id=interior_id):
            if k == last_idx:
                return last_idx, True
            return k + 1, False
    anchors = [(idx, st) for idx, st in enumerate(route.stages) if st.entry_anchor]
    if anchors:
        best_idx = min(
            anchors,
            key=lambda pair: (math.hypot(pair[1].x - px, pair[1].y - py), pair[0]),
        )[0]
        return best_idx, False
    return 0, False


def _route_entry_stage(route: CuratedRoute) -> CuratedStage:
    for st in route.stages:
        if st.entry_anchor:
            return st
    return route.stages[0]


def _route_distance_m(route: CuratedRoute, px: float, py: float, pz: float | None) -> float:
    anchors = [st for st in route.stages if st.entry_anchor]
    if anchors:
        return min(math.hypot(st.x - px, st.y - py) for st in anchors)
    same_layer = [
        math.hypot(st.x - px, st.y - py)
        for st in route.stages
        if pz is None or abs(pz - st.z) <= st.max_dz
    ]
    if same_layer:
        return min(same_layer)
    entry = route.stages[0]
    return math.hypot(entry.x - px, entry.y - py)


def _heading_alignment_penalty_m(
    route: CuratedRoute,
    px: float,
    py: float,
    heading_deg: float | None,
) -> float:
    if heading_deg is None or not math.isfinite(heading_deg):
        return 0.0
    entry = _route_entry_stage(route)
    if math.hypot(entry.x - px, entry.y - py) < 25.0:
        return 0.0
    abs_bearing = abs(compute_relative_bearing_deg_z_up(px, py, heading_deg, entry.x, entry.y))
    if abs_bearing <= 45.0:
        return -100.0 * (1.0 - abs_bearing / 45.0)
    if abs_bearing >= 120.0:
        return 180.0 * ((abs_bearing - 120.0) / 60.0)
    return 0.0


def _police_threat_penalty_m(
    route: CuratedRoute,
    px: float,
    py: float,
    nearby_police: Any = None,
) -> float:
    if not isinstance(nearby_police, (list, tuple)) or not nearby_police:
        return 0.0
    entry = _route_entry_stage(route)
    vx, vy = entry.x - px, entry.y - py
    seg_len_sq = vx * vx + vy * vy
    penalty = 0.0
    for pol in nearby_police:
        if not isinstance(pol, dict):
            continue
        ox = _parse_finite(pol.get("x"))
        oy = _parse_finite(pol.get("y"))
        if ox is None or oy is None:
            continue
        # 1. Police camping near the route entrance
        dist_entry = math.hypot(entry.x - ox, entry.y - oy)
        if dist_entry <= 120.0:
            penalty += 450.0 * (1.0 - dist_entry / 120.0)
        # 2. Police directly blocking the approach corridor
        if seg_len_sq > 100.0:
            t = max(0.0, min(1.0, ((ox - px) * vx + (oy - py) * vy) / seg_len_sq))
            if 0.08 <= t <= 0.92:
                proj_x = px + t * vx
                proj_y = py + t * vy
                dist_corridor = math.hypot(ox - proj_x, oy - proj_y)
                dist_player = math.hypot(ox - px, oy - py)
                if dist_corridor <= 45.0 and dist_player <= 260.0:
                    penalty += 220.0 * (1.0 - dist_corridor / 45.0)
    return min(penalty, 900.0)


def _effective_tier_bonus_m(route: CuratedRoute) -> float:
    if route.priority_tier:
        return TIER_BONUS_M[route.priority_tier] + route.priority_bias_m
    return route.priority_bias_m


def _rank_routes(
    routes: tuple[CuratedRoute, ...],
    px: float,
    py: float,
    pz: float | None,
    *,
    heading_deg: float | None = None,
    nearby_police: Any = None,
) -> list[tuple[float, CuratedRoute]]:
    use_dynamic = any(r.priority_tier for r in routes)
    ranked: list[tuple[float, CuratedRoute]] = []
    for r in routes:
        dist = _route_distance_m(r, px, py, pz)
        score = dist - _effective_tier_bonus_m(r)
        if use_dynamic or nearby_police:
            score += _heading_alignment_penalty_m(r, px, py, heading_deg)
            score += _police_threat_penalty_m(r, px, py, nearby_police)
        ranked.append((round(score, 2), r))
    ranked.sort(key=lambda pair: (pair[0], pair[1].route_id))
    return ranked


def _build_nav_state(
    route: CuratedRoute,
    stage_index: int,
    px: float,
    py: float,
    pz: float | None,
    heading_deg: float,
    *,
    arrived_final: bool,
    stage_changed: bool,
    rerouted_reason: str | None = None,
    previous_route_id: str | None = None,
    safe_final: bool = False,
) -> CuratedNavState:
    total = len(route.stages)
    idx = max(0, min(stage_index, total - 1))
    stage = route.stages[idx]
    bearing = round(compute_relative_bearing_deg_z_up(px, py, heading_deg, stage.x, stage.y), 1)
    dist_m = round(math.hypot(stage.x - px, stage.y - py), 1)
    dz = (stage.z - pz) if pz is not None else 0.0
    vertical = "上层" if dz >= 2.5 else ("下层" if dz <= -2.5 else "")
    direction_label = bearing_to_direction_label(bearing)
    tone = "safe" if arrived_final and safe_final else "danger"
    nav: dict[str, Any] = {
        "label": stage.label if (route.hide_stage_counter or total <= 1) else f"{stage.label} ({idx + 1}/{total})",
        "sub": stage.sub,
        "category_label": "避险",
        "route_id": route.route_id,
        "stage_id": stage.stage_id,
        "bearing_deg": bearing,
        "distance_m": dist_m,
        "vertical": vertical,
        "tone": tone,
    }
    hud_title, hud_body = stage.hud_title, stage.hud_body
    if not arrived_final and idx == total - 1:
        # Hot overrides may still contain old arrival copy. Position evidence owns
        # the state; a final-stage target is only an approach until gates pass.
        label = f"{route.short_name} · 接近内层遮蔽点"
        nav["label"] = label if route.hide_stage_counter or total <= 1 else f"{label} ({idx + 1}/{total})"
        nav["sub"] = "继续接近遮蔽点，到点后确认警方视线"
        counter = "" if route.hide_stage_counter or total <= 1 else f" ({idx + 1}/{total})"
        hud_title = f"消星导航 · {route.short_name}{counter}"
        hud_body = "按指引继续前往内层遮蔽点，到点后确认是否脱离警方视线。"
    if arrived_final:
        if safe_final:
            nav["label"] = f"{route.short_name} · 已到达安全点"
            nav["sub"] = "已到达安全点，静待消星"
            hud_title, hud_body = nav["label"], nav["sub"]
        else:
            nav["label"] = f"{route.short_name} · 已到达点位但仍被目击"
            nav["sub"] = "已到达点位但仍被目击，注意遮蔽或准备撤离"
            hud_title, hud_body = nav["label"], nav["sub"]
    return CuratedNavState(
        route=route,
        stage=stage,
        stage_index=idx,
        total_stages=total,
        distance_m=dist_m,
        bearing_deg=bearing,
        direction_label=direction_label,
        vertical_label=vertical,
        arrived_final=arrived_final,
        stage_changed=stage_changed,
        nav=nav,
        hud_title=hud_title,
        hud_body=hud_body,
        rerouted_reason=rerouted_reason,
        previous_route_id=previous_route_id,
    )


class CuratedEvasionRouter:
    """Stateful multi-stage router over the configured verified GTA V hideouts."""

    def __init__(
        self,
        *,
        default_path: Path | None = None,
        custom_path: Path | None = None,
    ) -> None:
        self.default_path = default_path if default_path is not None else DEFAULT_CURATED_ROUTES_PATH
        if custom_path is not None:
            self.custom_path: Path | None = custom_path
        elif default_path is not None:
            # Explicit default_path (e.g. isolated tests) avoids reading global data/runtime/.
            self.custom_path = None
        else:
            self.custom_path = RUNTIME_CURATED_ROUTES_PATH

        self.active: bool = False
        self.active_route_id: str | None = None
        self.stage_index: int = 0
        self.arrived_final: bool = False
        self.bound_session: str | None = None
        self.activated_while_wanted: bool = False
        self.visited_route_ids: set[str] = set()
        self.last_stage_changed: bool = False
        self.activation_seq: int = 0
        self.respotted_cooldown_sec: float = 10.0
        self.compromised_ttl_sec: float = 60.0
        self.flashing_confirm_sec: float = 1.0
        self.arrived_exposed_sec: float = 4.0
        self._phase_re_exposed = False
        self._last_sample_mono: float | None = None
        self._sample_interrupted = False
        self.sample_resumed = False
        self.degraded_reason: str | None = None
        self._had_broken_los: bool = False
        self._flashing_since_mono: float | None = None
        self._arrived_exposed_since_mono: float | None = None
        self._last_respotted_reroute_mono: float = -1e9
        self._compromised_until_mono: dict[str, float] = {}

    def load_routes(self) -> tuple[CuratedRoute, ...]:
        return load_curated_evasion_routes(self.default_path, self.custom_path)

    def match_route_id(self, text: str) -> str | None:
        """Resolve an explicitly named route from a spoken query (longest alias wins)."""
        folded = text.casefold()
        best: tuple[int, str] | None = None
        for route in self.load_routes():
            names = (route.display_name, route.short_name, route.route_id, *route.aliases)
            for name in names:
                token = str(name or "").strip().casefold()
                if len(token) < 2 or token not in folded:
                    continue
                if best is None or len(token) > best[0]:
                    best = (len(token), route.route_id)
        return best[1] if best is not None else None

    def _reset_detection_leg(self) -> None:
        self._had_broken_los = False
        self._flashing_since_mono = None
        self._arrived_exposed_since_mono = None

    def invalidate_position(self) -> None:
        """A missing sample breaks continuous arrival and exposure evidence."""
        self.arrived_final = False
        self._reset_detection_leg()
        self._sample_interrupted = True

    def deactivate(self) -> None:
        self._phase_re_exposed = False
        self.degraded_reason = None
        self.active = False
        self.active_route_id = None
        self.stage_index = 0
        self.arrived_final = False
        self.bound_session = None
        self.activated_while_wanted = False
        self.last_stage_changed = False
        self._reset_detection_leg()

    def reset(self, *, clear_history: bool = True) -> None:
        self.deactivate()
        if clear_history:
            self.visited_route_ids.clear()
            self._compromised_until_mono.clear()
            self._last_respotted_reroute_mono = -1e9

    def _eligible_routes(self, routes: tuple[CuratedRoute, ...], now_mono: float | None = None) -> tuple[CuratedRoute, ...]:
        """Pure filter shared by every selection entry point; exact expiry is eligible."""
        now = time.monotonic() if now_mono is None else now_mono
        return tuple(r for r in routes if self._compromised_until_mono.get(r.route_id, -math.inf) <= now)

    def preview_route(
        self,
        px: float,
        py: float,
        pz: float | None,
        heading_deg: float,
        *,
        backup: bool = False,
        nearby_police: Any = None,
        route_id: str | None = None,
        now_mono: float | None = None,
    ) -> CuratedNavState | None:
        """Pure read-only preview of best (or 2nd-best) curated route."""
        routes = self._eligible_routes(self.load_routes(), now_mono)
        if not routes:
            return None
        ranked = _rank_routes(routes, px, py, pz, heading_deg=heading_deg, nearby_police=nearby_police)
        if route_id is not None:
            chosen = next((r for r in routes if r.route_id == route_id), None)
            if chosen is None:
                return None
        elif backup:
            if len(ranked) < 2:
                return None
            # Prefer a route distinct from currently active route when active.
            if self.active_route_id:
                others = [r for _, r in ranked if r.route_id != self.active_route_id]
                chosen = others[0] if others else ranked[1][1]
            else:
                chosen = ranked[1][1]
        else:
            chosen = ranked[0][1]
        return _build_nav_state(
            chosen,
            0,
            px,
            py,
            pz,
            heading_deg,
            arrived_final=False,
            stage_changed=False,
        )

    def activate(
        self,
        px: float,
        py: float,
        pz: float | None,
        heading_deg: float,
        *,
        session: str | None,
        wanted_level: int | None,
        route_id: str | None = None,
        interior_id: int | None = None,
        nearby_police: Any = None,
        now_mono: float | None = None,
    ) -> CuratedNavState | None:
        routes = self._eligible_routes(self.load_routes(), now_mono)
        if not routes:
            return None
        named = next((r for r in routes if r.route_id == route_id), None) if route_id else None
        if route_id is not None and named is None:
            return None
        chosen = named or _rank_routes(routes, px, py, pz, heading_deg=heading_deg, nearby_police=nearby_police)[0][1]
        stage_idx, arrived = _pick_initial_stage_index(chosen, px, py, pz, interior_id=interior_id)
        self.activation_seq += 1
        self.degraded_reason = None
        self.active = True
        self.active_route_id = chosen.route_id
        self.stage_index = stage_idx
        self.arrived_final = arrived
        self.bound_session = session
        self.activated_while_wanted = isinstance(wanted_level, int) and not isinstance(wanted_level, bool) and wanted_level > 0
        self.visited_route_ids = {chosen.route_id}
        self.last_stage_changed = True
        self._reset_detection_leg()
        return _build_nav_state(
            chosen,
            stage_idx,
            px,
            py,
            pz,
            heading_deg,
            arrived_final=arrived,
            stage_changed=True,
            safe_final=arrived and wanted_level == 0,
        )

    def switch_next(
        self,
        px: float,
        py: float,
        pz: float | None,
        heading_deg: float,
        *,
        session: str | None,
        wanted_level: int | None,
        exhaust_without_cycle: bool = False,
        route_id: str | None = None,
        interior_id: int | None = None,
        nearby_police: Any = None,
        now_mono: float | None = None,
    ) -> CuratedNavState | None:
        routes = self._eligible_routes(self.load_routes(), now_mono)
        if not routes or (len(routes) == 1 and self.active_route_id in (None, routes[0].route_id)):
            return None
        ranked = _rank_routes(routes, px, py, pz, heading_deg=heading_deg, nearby_police=nearby_police)
        current_id = self.active_route_id
        if current_id:
            self.visited_route_ids.add(current_id)
        named = next((r for r in routes if r.route_id == route_id), None) if route_id else None
        if route_id is not None and named is None:
            return None
        if named is not None:
            chosen = named
        else:
            candidates = [r for _, r in ranked if r.route_id not in self.visited_route_ids]
            if current_id is None and not self.visited_route_ids:
                # First command was "换一个消星点" without activating first: skip nearest rank-0 route.
                rank0_id = ranked[0][1].route_id
                self.visited_route_ids.add(rank0_id)
                candidates = [r for _, r in ranked if r.route_id != rank0_id]
            if not candidates:
                if exhaust_without_cycle:
                    return None
                # All curated routes visited in this cycle: wrap cleanly without repeating current route.
                self.visited_route_ids = {current_id} if current_id else set()
                candidates = [r for _, r in ranked if r.route_id != current_id]
            if not candidates:
                return None
            chosen = candidates[0]
        stage_idx, arrived = _pick_initial_stage_index(chosen, px, py, pz, interior_id=interior_id)
        self.activation_seq += 1
        self.degraded_reason = None
        self.active = True
        self.active_route_id = chosen.route_id
        self.stage_index = stage_idx
        self.arrived_final = arrived
        self.bound_session = session
        self.activated_while_wanted = isinstance(wanted_level, int) and not isinstance(wanted_level, bool) and wanted_level > 0
        self.visited_route_ids.add(chosen.route_id)
        self.last_stage_changed = True
        self._reset_detection_leg()
        return _build_nav_state(
            chosen,
            stage_idx,
            px,
            py,
            pz,
            heading_deg,
            arrived_final=arrived,
            stage_changed=True,
            safe_final=arrived and wanted_level == 0,
        )

    def _reroute_on_respotted(
        self,
        routes: tuple[CuratedRoute, ...],
        old_route_id: str,
        px: float,
        py: float,
        pz: float | None,
        heading_deg: float,
        *,
        interior_id: int | None,
        nearby_police: Any,
        now_mono: float,
    ) -> CuratedNavState | None:
        self._compromised_until_mono[old_route_id] = now_mono + self.compromised_ttl_sec
        self._compromised_until_mono = {
            rid: exp for rid, exp in self._compromised_until_mono.items() if exp > now_mono
        }
        self.visited_route_ids.add(old_route_id)
        ranked = _rank_routes(
            self._eligible_routes(routes, now_mono),
            px,
            py,
            pz,
            heading_deg=heading_deg,
            nearby_police=nearby_police,
        )
        # The blacklist is absolute, even after every unvisited route is exhausted.
        candidates = [
            r for _, r in ranked
            if r.route_id != old_route_id
            and r.route_id not in self._compromised_until_mono
            and r.route_id not in self.visited_route_ids
        ]
        if not candidates:
            candidates = [
                r for _, r in ranked
                if r.route_id != old_route_id and r.route_id not in self._compromised_until_mono
            ]
        if not candidates:
            self.degraded_reason = "暂无未暴露藏身点，请先按小地图盲区临时机动，等待安全候选恢复。"
            self.arrived_final = False
            self._last_respotted_reroute_mono = now_mono
            self._reset_detection_leg()
            return None
        self.degraded_reason = None
        chosen = candidates[0]
        stage_idx, arrived = _pick_initial_stage_index(chosen, px, py, pz, interior_id=interior_id)
        self.activation_seq += 1
        self.active = True
        self.active_route_id = chosen.route_id
        self.stage_index = stage_idx
        self.arrived_final = arrived
        self.visited_route_ids.add(chosen.route_id)
        self.last_stage_changed = True
        self._last_respotted_reroute_mono = now_mono
        self._reset_detection_leg()
        return _build_nav_state(
            chosen,
            stage_idx,
            px,
            py,
            pz,
            heading_deg,
            arrived_final=arrived,
            stage_changed=True,
            rerouted_reason="respotted",
            previous_route_id=old_route_id,
        )

    def evaluate(
        self,
        px: float,
        py: float,
        pz: float | None,
        heading_deg: float,
        *,
        session: str | None,
        wanted_level: int | None,
        in_cutscene: bool = False,
        interior_id: int | None = None,
        stars_flashing: bool | None = None,
        in_police_sight: bool | None = None,
        evasion_phase: str | None = None,
        nearby_police: Any = None,
        now_mono: float | None = None,
    ) -> CuratedNavState | None:
        if not self.active:
            return None
        sample_time = float(now_mono) if now_mono is not None else time.monotonic()
        interrupted = self._sample_interrupted or (self._last_sample_mono is not None and sample_time - self._last_sample_mono > 5.0)
        self.sample_resumed = interrupted
        if interrupted:
            self._reset_detection_leg()
            self._phase_re_exposed = evasion_phase == "re_exposed"
        self._sample_interrupted = False
        self._last_sample_mono = sample_time
        if in_cutscene:
            self.deactivate()
            return None
        if self.bound_session and session and session != self.bound_session:
            self.reset(clear_history=True)
            return None
        valid_wanted = isinstance(wanted_level, int) and not isinstance(wanted_level, bool)
        if valid_wanted and wanted_level > 0:
            self.activated_while_wanted = True
        if valid_wanted and wanted_level == 0 and self.activated_while_wanted:
            self.reset(clear_history=True)
            return None

        if any(_parse_finite(v) is None for v in (px, py, pz, heading_deg)):
            self.invalidate_position()
            return None
        if self.degraded_reason:
            # Keep authorization dormant until a fresh explicit command selects an eligible point.
            return None

        routes = self.load_routes()
        route = next((r for r in routes if r.route_id == self.active_route_id), None)
        if route is None:
            self.deactivate()
            return None

        last_idx = len(route.stages) - 1
        self.stage_index = max(0, min(self.stage_index, last_idx))
        prev_idx = self.stage_index
        self.arrived_final = _within_stage(route.stages[-1], px, py, pz, interior_id=interior_id)
        if not self.arrived_final:
            self._arrived_exposed_since_mono = None
        re_exposed_edge = evasion_phase == "re_exposed" and not self._phase_re_exposed
        self._phase_re_exposed = evasion_phase == "re_exposed"

        for k in range(last_idx, self.stage_index - 1, -1):
            if _within_stage(route.stages[k], px, py, pz, interior_id=interior_id):
                if k < last_idx:
                    self.stage_index = max(self.stage_index, k + 1)
                else:
                    self.stage_index = last_idx
                    self.arrived_final = True
                break

        # Detect re-spotted ("被再次发现") during active wanted pursuit and immediately reroute to a fresh hideout.
        if valid_wanted and wanted_level > 0:
            now = float(now_mono) if now_mono is not None else time.monotonic()
            # 1. Track whether the player had escaped sight / entered flashing search mode on this route leg.
            # At the destination use the same direct sight evidence as the HUD.
            # Star state can lag the LOS scan. One sample cannot be both a
            # confirmed escape and a new sighting.
            direct_sight = self.arrived_final and in_police_sight is not None
            if direct_sight:
                self._flashing_since_mono = None
                if in_police_sight is False:
                    self._had_broken_los = True
            elif stars_flashing is True:
                if self._flashing_since_mono is None:
                    self._flashing_since_mono = now
                if self.arrived_final or (now - self._flashing_since_mono) >= self.flashing_confirm_sec:
                    self._had_broken_los = True
            else:
                self._flashing_since_mono = None

            # 2. Check re-exposure triggers.
            spotted_now = in_police_sight is True if direct_sight else (
                stars_flashing is False
                or (stars_flashing is None and in_police_sight is True)
            )
            respotted = False
            if re_exposed_edge:
                respotted = True
            elif self._had_broken_los and spotted_now:
                respotted = True
                self._had_broken_los = False
            elif self.arrived_final and spotted_now:
                if self._arrived_exposed_since_mono is None:
                    self._arrived_exposed_since_mono = now
                elif (now - self._arrived_exposed_since_mono) >= self.arrived_exposed_sec:
                    respotted = True
            else:
                self._arrived_exposed_since_mono = None

            if respotted and (now - self._last_respotted_reroute_mono) >= self.respotted_cooldown_sec:
                rerouted = self._reroute_on_respotted(
                    routes,
                    route.route_id,
                    px,
                    py,
                    pz,
                    heading_deg,
                    interior_id=interior_id,
                    nearby_police=nearby_police,
                    now_mono=now,
                )
                if rerouted is not None:
                    return rerouted
                if self.degraded_reason:
                    return None
        else:
            self._arrived_exposed_since_mono = None
            self._flashing_since_mono = None

        stage_changed = self.stage_index != prev_idx
        self.last_stage_changed = stage_changed
        return _build_nav_state(
            route,
            self.stage_index,
            px,
            py,
            pz,
            heading_deg,
            arrived_final=self.arrived_final,
            stage_changed=stage_changed,
            safe_final=self.arrived_final and (wanted_level == 0 or (in_police_sight is not True and (stars_flashing is True or in_police_sight is False))),
        )
