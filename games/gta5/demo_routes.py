"""State-driven fixed escape route tracker & recorder helpers for GTA V demos (std-lib only)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import time
from typing import Any
from uuid import uuid4

from .evasion_copilot import compute_relative_bearing_deg_z_up

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ROUTE_PATH = Path(__file__).resolve().parent / "knowledge" / "long_stretch_escape_route.json"
CUSTOM_ROUTE_PATH = ROOT_DIR / "data" / "runtime" / "long_stretch_escape_route.json"
CONTROL_STATE_PATH = ROOT_DIR / "data" / "runtime" / "gta5_demo_route_state.json"


STAGE_PRESETS: dict[str, dict[str, Any]] = {
    "after_heli": {
        "stage": "after_heli",
        "label": "平台/楼梯出口",
        "hud_title": "误入陷阱 · 立即撤离",
        "hud_body": "立即撤离，跟随拉玛和斯崔奇穿过平台。",
        "sub": "沿金属平台向楼梯与出口推进",
        "radius_m": 12.0,
        "require_vehicle": False,
        "tone": "warning",
    },
    "street_pickup": {
        "stage": "street_pickup",
        "label": "街口取车区（接上两名队友）",
        "hud_title": "误入陷阱 · 街上取车",
        "hud_body": "找一辆能坐下三人的车，接上两名队友再出发。",
        "sub": "翻墙到街上找四门车/SUV，等拉玛和斯崔奇上车",
        "radius_m": 18.0,
        "require_vehicle": False,
        "tone": "accent",
    },
    "to_rail_dirt": {
        "stage": "to_rail_dirt",
        "label": "土路/铁路转弯点",
        "hud_title": "误入陷阱 · 铁路隧道遮蔽路线",
        "hud_body": "前往铁路入口，走前方土路。",
        "sub": "按近距离转弯标记走土路接铁路",
        "radius_m": 18.0,
        "require_vehicle": True,
        "tone": "warning",
    },
    "enter_tunnel": {
        "stage": "enter_tunnel",
        "label": "铁路隧道入口",
        "hud_title": "误入陷阱 · 驶入隧道",
        "hud_body": "继续深入隧道，远离入口。",
        "sub": "穿过隧道口往深处推进",
        "radius_m": 18.0,
        "require_vehicle": True,
        "tone": "accent",
    },
    "wait_clear": {
        "stage": "wait_clear",
        "label": "隧道深处等待点",
        "hud_title": "误入陷阱 · 隧道待机消星",
        "hud_body": "停在这里，等待通缉解除。",
        "sub": "保持在警方视野外等待警星归零",
        "radius_m": 18.0,
        "require_vehicle": True,
        "tone": "safe",
    },
}

_STAGE_ALIAS_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("等待", "停车", "终点", "深处", "wait"), "wait_clear"),
    (("隧道", "洞口", "进洞", "tunnel"), "enter_tunnel"),
    (("平台", "楼梯", "出厂", "catwalk", "heli"), "after_heli"),
    (("取车", "上车", "街上", "street", "pickup"), "street_pickup"),
    (("土路", "铁路", "铁轨", "转弯", "路口", "dirt", "rail"), "to_rail_dirt"),
)


def resolve_stage_preset(hint_text: str | None) -> dict[str, Any]:
    raw = (hint_text or "").strip().lower()
    if raw in STAGE_PRESETS:
        return dict(STAGE_PRESETS[raw])
    for keywords, stage_key in _STAGE_ALIAS_KEYWORDS:
        if any(k in raw for k in keywords):
            return dict(STAGE_PRESETS[stage_key])
    return dict(STAGE_PRESETS["to_rail_dirt"])


def make_recorded_waypoint(
    x: float,
    y: float,
    z: float,
    *,
    stage_hint: str | None = None,
    custom_label: str | None = None,
    index: int = 1,
) -> dict[str, Any]:
    preset = resolve_stage_preset(stage_hint)
    stage = str(preset["stage"])
    label = (custom_label or "").strip() or (
        f"{preset['label']} #{index}" if stage == "to_rail_dirt" and index > 1 else str(preset["label"])
    )
    return {
        "id": f"rec_{stage}_{index}",
        "stage": stage,
        "x": round(float(x), 2),
        "y": round(float(y), 2),
        "z": round(float(z), 2),
        "radius_m": float(preset["radius_m"]),
        "require_vehicle": bool(preset["require_vehicle"]),
        "label": label,
        "hud_title": str(preset["hud_title"]),
        "hud_body": str(preset["hud_body"]),
        "sub": str(preset["sub"]),
        "tone": str(preset["tone"]),
        "recorded": True,
    }


def load_escape_route(
    custom_path: Path = CUSTOM_ROUTE_PATH,
    default_path: Path = DEFAULT_ROUTE_PATH,
) -> dict[str, Any]:
    for path in (custom_path, default_path):
        try:
            if not path.is_file():
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("waypoints"), list) and data["waypoints"]:
                return data
        except (OSError, json.JSONDecodeError):
            continue
    return {"route_id": "long_stretch_escape", "waypoints": []}


def save_custom_route(
    waypoints: list[dict[str, Any]],
    *,
    path: Path = CUSTOM_ROUTE_PATH,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "route_id": "long_stretch_escape",
        "title": "误入陷阱 · 实录铁路隧道消星路线",
        "mission_script": "lamar1",
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "waypoints": waypoints,
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def read_control_state(path: Path = CONTROL_STATE_PATH) -> dict[str, Any]:
    try:
        if not path.is_file():
            return {"active": False}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active": False}
    except (OSError, json.JSONDecodeError):
        return {"active": False}


def write_control_state(data: dict[str, Any], path: Path = CONTROL_STATE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def activate_long_stretch_escape(
    *,
    state_path: Path = CONTROL_STATE_PATH,
    source_session: str | None = None,
) -> dict[str, Any]:
    cleaned_session = source_session.strip() if isinstance(source_session, str) else ""
    if not cleaned_session:
        raise ValueError("source_session is required to activate escape route")
    state: dict[str, Any] = {
        "active": True,
        "route_id": "long_stretch_escape",
        "activation_id": uuid4().hex,
        "source_session": cleaned_session,
        "updated_at": time.time(),
    }
    write_control_state(state, path=state_path)
    return state


def deactivate_long_stretch_escape(*, state_path: Path = CONTROL_STATE_PATH) -> dict[str, Any]:
    state = {
        "active": False,
        "route_id": "long_stretch_escape",
        "activation_id": None,
        "updated_at": time.time(),
    }
    write_control_state(state, path=state_path)
    return state


class LongStretchEscapeTracker:
    """Five-stage state-driven escape router for The Long Stretch (railway tunnel demo)."""

    def __init__(
        self,
        *,
        route_path: Path = CUSTOM_ROUTE_PATH,
        default_route_path: Path = DEFAULT_ROUTE_PATH,
        state_path: Path = CONTROL_STATE_PATH,
    ) -> None:
        self.route_path = route_path
        self.default_route_path = default_route_path
        self.state_path = state_path
        self.active = False
        self.activation_id: str | None = None
        self.bound_session: str | None = None
        self.waypoints: list[dict[str, Any]] = []
        self.waypoint_index: int = 0
        self.saw_wanted: bool = False
        self.cleared_at: float | None = None
        self._last_state_mtime: float = -1.0
        self._last_route_mtime: float = -1.0

    def reset(self) -> None:
        self.active = False
        self.activation_id = None
        self.bound_session = None
        self.waypoint_index = 0
        self.saw_wanted = False
        self.cleared_at = None

    def invalidate(self, *, deactivate_file: bool = True) -> None:
        """Clear active authorization and deactivate persisted state file so stale reloads cannot re-arm it."""
        self.reset()
        if deactivate_file and self.state_path.is_file():
            deactivate_long_stretch_escape(state_path=self.state_path)
            self._last_state_mtime = self.state_path.stat().st_mtime if self.state_path.is_file() else -1.0

    def _reload_waypoints(self) -> None:
        data = load_escape_route(self.route_path, self.default_route_path)
        self.waypoints = [wp for wp in data.get("waypoints", []) if isinstance(wp, dict) and "x" in wp and "y" in wp]

    def sync_external_control(self, *, current_session: str | None = None) -> None:
        state_mtime = self.state_path.stat().st_mtime if self.state_path.is_file() else -1.0
        route_mtime = self.route_path.stat().st_mtime if self.route_path.is_file() else -1.0

        if state_mtime != self._last_state_mtime:
            self._last_state_mtime = state_mtime
            state = read_control_state(self.state_path)
            if state.get("active") is True:
                state_session = state.get("source_session")
                cleaned_state_sess = state_session.strip() if isinstance(state_session, str) else ""
                cleaned_cur_sess = current_session.strip() if isinstance(current_session, str) else ""
                # Legacy/sessionless state files or mismatched sessions MUST NEVER bind to a new session.
                if not cleaned_state_sess or not cleaned_cur_sess or cleaned_state_sess != cleaned_cur_sess:
                    self.invalidate(deactivate_file=True)
                    return
                new_id = str(state.get("activation_id") or state.get("updated_at") or "active")
                if not self.active or new_id != self.activation_id:
                    self.active = True
                    self.activation_id = new_id
                    self.bound_session = cleaned_state_sess
                    self.waypoint_index = 0
                    self.saw_wanted = False
                    self.cleared_at = None
                    self._reload_waypoints()
                    self._last_route_mtime = route_mtime
                    return
            else:
                self.reset()
                return

        if self.active:
            cleaned_cur_sess = current_session.strip() if isinstance(current_session, str) else ""
            if not self.bound_session or not cleaned_cur_sess or cleaned_cur_sess != self.bound_session:
                self.invalidate(deactivate_file=True)
                return

        if self.active and route_mtime != self._last_route_mtime:
            self._last_route_mtime = route_mtime
            old_len = len(self.waypoints)
            self._reload_waypoints()
            if len(self.waypoints) != old_len and self.waypoint_index >= len(self.waypoints):
                self.waypoint_index = max(0, len(self.waypoints) - 1)

    def _first_index_for_stage(self, stage: str) -> int | None:
        for idx, wp in enumerate(self.waypoints):
            if wp.get("stage") == stage:
                return idx
        return None

    def evaluate(
        self,
        px: float | None,
        py: float | None,
        pz: float | None,
        heading_deg: float | None,
        *,
        in_vehicle: bool | None,
        wanted_level: int | None,
        stars_flashing: bool | None,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        if not self.active or not self.waypoints:
            return None
        if px is None or py is None or pz is None or heading_deg is None:
            return None

        now = time.monotonic() if now_mono is None else now_mono
        if isinstance(wanted_level, int) and wanted_level > 0:
            self.saw_wanted = True

        # Keep displaying the "cleared" card briefly, then auto-deactivate cleanly
        if self.cleared_at is not None:
            if now - self.cleared_at >= 12.0:
                self.reset()
                if self.state_path.is_file():
                    deactivate_long_stretch_escape(state_path=self.state_path)
                return None
            return {
                "stage": "cleared",
                "step_index": len(self.waypoints) - 1,
                "total_steps": len(self.waypoints),
                "hud_title": "误入陷阱 · 消星成功",
                "hud_body": "通缉已解除！可以安全驶出隧道并护送拉玛和斯崔奇返回。",
                "l1": "通缉已解除！可以安全驶出隧道并护送队友返回。",
                "l2": "当前警星已归零，沿地图黄线正常驶回即可完成脱警阶段。",
                "l3": "1. 原地掉头或沿铁路出口回到大路。\n2. 避免主动撞击警车，按黄线护送队友。",
                "cleared": True,
                "nav": {
                    "label": "消星成功 · 可安全驶出",
                    "sub": "通缉已清零，沿任务黄线护送队友返回",
                    "bearing_deg": 0.0,
                    "distance_m": 0.0,
                    "vertical": "",
                    "tone": "safe",
                },
            }

        idx = min(max(0, self.waypoint_index), len(self.waypoints) - 1)
        last_idx = len(self.waypoints) - 1
        cur = self.waypoints[idx]
        cur_stage = str(cur.get("stage") or "to_rail_dirt")

        # Real-state transition checks (never advance on elapsed time!)
        while idx < last_idx:
            cur = self.waypoints[idx]
            cur_stage = str(cur.get("stage") or "to_rail_dirt")
            tx, ty = float(cur["x"]), float(cur["y"])
            radius = float(cur.get("radius_m") or 16.0)
            dist = math.hypot(tx - px, ty - py)

            if cur_stage == "after_heli":
                if in_vehicle is True:
                    rail_idx = self._first_index_for_stage("to_rail_dirt")
                    idx = rail_idx if rail_idx is not None else idx + 1
                    continue
                if dist <= radius:
                    idx += 1
                    continue
            elif cur_stage == "street_pickup":
                # Do NOT advance past street pickup until player + allies are in a vehicle
                if in_vehicle is True:
                    idx += 1
                    continue
            else:
                if in_vehicle is False and cur.get("require_vehicle"):
                    break
                if dist <= radius:
                    idx += 1
                    continue
                # If driver slightly cut a corner and is already at the next waypoint, keep flowing
                if idx + 1 <= last_idx:
                    nxt = self.waypoints[idx + 1]
                    if nxt.get("stage") in ("to_rail_dirt", "enter_tunnel", "wait_clear"):
                        nxt_dist = math.hypot(float(nxt["x"]) - px, float(nxt["y"]) - py)
                        if nxt_dist <= float(nxt.get("radius_m") or 18.0):
                            idx += 1
                            continue
            break

        self.waypoint_index = idx
        cur = self.waypoints[idx]
        cur_stage = str(cur.get("stage") or "to_rail_dirt")
        tx, ty, tz = float(cur["x"]), float(cur["y"]), float(cur.get("z") or pz)
        radius = float(cur.get("radius_m") or 18.0)
        dist_m = round(math.hypot(tx - px, ty - py), 1)
        bearing = round(compute_relative_bearing_deg_z_up(px, py, heading_deg, tx, ty), 1)
        dz = tz - pz
        vertical = "上层" if dz >= 2.5 else ("下层" if dz <= -2.5 else "")

        # Final tunnel wait check -> cleared when wanted_level reaches 0 after arriving inside/at wait spot
        if cur_stage == "wait_clear" and dist_m <= radius and wanted_level == 0 and self.saw_wanted:
            self.cleared_at = now
            return {
                "stage": "cleared",
                "step_index": idx,
                "total_steps": len(self.waypoints),
                "hud_title": "误入陷阱 · 消星成功",
                "hud_body": "通缉已解除！可以安全驶出隧道并护送拉玛和斯崔奇返回。",
                "l1": "通缉已解除！可以安全驶出隧道并护送队友返回。",
                "l2": "当前警星已归零，沿地图黄线正常驶回即可完成脱警阶段。",
                "l3": "1. 驶出铁路隧道并接续黄色任务线。\n2. 平稳送队友回家完成收尾。",
                "cleared": True,
                "nav": {
                    "label": "消星成功 · 可安全驶出",
                    "sub": "通缉已清零，沿任务黄线护送队友返回",
                    "bearing_deg": 0.0,
                    "distance_m": 0.0,
                    "vertical": "",
                    "tone": "safe",
                },
            }

        hud_title = str(cur.get("hud_title") or "误入陷阱 · 固定撤离")
        hud_body = str(cur.get("hud_body") or "")
        label = str(cur.get("label") or "撤离路线标记")
        sub = str(cur.get("sub") or "")
        tone = str(cur.get("tone") or "accent")

        if cur_stage == "street_pickup" and in_vehicle is not True and dist_m <= radius:
            sub = "已到街口！找四门车上车并等拉玛与斯崔奇坐稳"
        elif cur_stage in ("to_rail_dirt", "enter_tunnel") and in_vehicle is False:
            hud_body = "先上车并接上拉玛与斯崔奇，再沿土路驶向铁路隧道。"
            sub = "⚠ 当前处于步行状态，请尽快找三人车并接上队友"
            tone = "danger"
        elif cur_stage == "wait_clear":
            if dist_m > radius:
                hud_title = "误入陷阱 · 深入隧道"
                hud_body = "继续深入隧道，远离入口。"
                sub = "顺铁轨继续开往隧道深处预设等待点"
                tone = "accent"
            else:
                hud_title = "误入陷阱 · 隧道待机消星"
                if stars_flashing:
                    hud_body = "停在这里，等待通缉解除（警星正在闪烁倒数）。"
                    sub = "保持原地不动，勿再触发警方视线"
                else:
                    hud_body = "停在这里，等待通缉解除。"
                    sub = "已进入盲区等待点，待警星转闪烁并清零"
                tone = "safe"

        l2 = f"{sub}（当前第 {idx + 1}/{len(self.waypoints)} 节点）"
        l3 = (
            f"1. 目标位置：{label}（约 {dist_m:.0f}m）。\n"
            f"2. 执行要求：{hud_body}\n"
            "3. 系统会在你真实抵达路点与警星变化后自动切换下一段。"
        )
        return {
            "stage": cur_stage,
            "step_index": idx,
            "total_steps": len(self.waypoints),
            "hud_title": hud_title,
            "hud_body": hud_body,
            "l1": hud_body,
            "l2": l2,
            "l3": l3,
            "cleared": False,
            "target_xy": (round(tx, 2), round(ty, 2)),
            "target_label": label,
            "target_hint": sub,
            "target_dist_m": dist_m,
            "nav": {
                "label": label,
                "sub": sub,
                "bearing_deg": bearing,
                "distance_m": dist_m,
                "vertical": vertical,
                "tone": tone,
            },
        }
