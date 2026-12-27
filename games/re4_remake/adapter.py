from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from core.adapter_base import BaseGameAdapter
from core.http_client import client_session
from core.runtime_paths import ROOT
from core.models import (
    CameraPose,
    Capabilities,
    CoordSystem,
    EconomyState,
    EntitiesState,
    EntityEntry,
    MetaInfo,
    ObjectiveState,
    Pose,
    RegionState,
    SessionState,
    SourceInfo,
    TelemetryFrame,
    Vec3,
    VitalsState,
)

DEFAULT_TELEMETRY_SOURCE = Path(r"E:\RE\RE4\reframework\data\telemetry_state.json")
STALE_AFTER_SEC = 5.0
RE4_PROCESS_NAMES = ("re4.exe",)
RE4_RELATIVE_TELEMETRY = Path("reframework") / "data" / "telemetry_state.json"
RE4_COORD_SYSTEM = CoordSystem(
    up_axis="y",
    handedness="right",
    unit="meter",
    yaw_zero="north_+z",
)


def _find_running_process_dirs(process_names: tuple[str, ...]) -> list[Path]:
    """Locate executable directories of matching Windows processes without spawning subprocesses."""
    if sys.platform != "win32":
        return []
    targets = {name.casefold() for name in process_names}
    try:
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return []
        found: list[Path] = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile.casefold() in targets:
                    proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, entry.th32ProcessID)
                    if proc:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            size = wintypes.DWORD(len(buf))
                            if kernel32.QueryFullProcessImageNameW(proc, 0, buf, ctypes.byref(size)):
                                exe_dir = Path(buf.value).parent
                                if exe_dir not in found:
                                    found.append(exe_dir)
                        finally:
                            kernel32.CloseHandle(proc)
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        return found
    except Exception:
        return []


def _candidate_telemetry_sources() -> list[Path]:
    candidates: list[Path] = []
    env_path = os.environ.get("RE4_TELEMETRY_SOURCE", "").strip()
    if env_path:
        candidates.append(Path(env_path))
    for exe_dir in _find_running_process_dirs(RE4_PROCESS_NAMES):
        candidates.append(exe_dir / RE4_RELATIVE_TELEMETRY)
    for fallback in (
        DEFAULT_TELEMETRY_SOURCE,
        ROOT.parent / "RE4" / RE4_RELATIVE_TELEMETRY,
        ROOT.parent.parent / "RE4" / RE4_RELATIVE_TELEMETRY,
    ):
        candidates.append(fallback)
    deduped: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            deduped.append(path)
    return deduped


def _is_number(value: Any) -> bool:
    return type(value) is int or (isinstance(value, float) and math.isfinite(value))


def _vec3(data: Any) -> Vec3 | None:
    if isinstance(data, dict) and all(_is_number(data.get(axis)) for axis in "xyz"):
        return Vec3(x=data["x"], y=data["y"], z=data["z"])
    return None


def _as_int(value: Any) -> int | None:
    return int(value) if _is_number(value) else None


def _records(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _section(raw: dict[str, Any], key: str) -> dict[str, Any]:
    value = raw.get(key)
    return value if isinstance(value, dict) else {}


def _is_re4_ambient_creature(enemy: dict[str, Any]) -> bool:
    """Return True for non-hostile ambient wildlife (cows, pigs, snakes, crows, fish, rats)."""
    kid = _as_int(enemy.get("kind_id"))
    if kid is not None and 80000 <= kid < 90000:
        return True
    kname = str(enemy.get("kind_name") or "").strip().lower()
    return kname.startswith(("ch8_", "ch7_"))


def _is_re4_partner_present(partner_raw: dict[str, Any], raw_stage_id: Any) -> bool:
    """Filter out unloaded or cross-area residual partner references after warps."""
    if not partner_raw.get("found"):
        return False
    dist = partner_raw.get("distance")
    if dist is not None and (not _is_number(dist) or not 0 <= dist <= 80):
        return False
    if partner_raw.get("position") is not None:
        pos = _vec3(partner_raw["position"])
        if pos is None or pos.x == pos.y == pos.z == 0:
            return False
    p_stage = _as_int(partner_raw.get("stage_id"))
    s_stage = _as_int(raw_stage_id)
    if p_stage is not None and s_stage is not None and p_stage >= 0 and s_stage >= 0:
        if (p_stage // 1000) != (s_stage // 1000) and (dist is None or dist > 50.0):
            return False
    return True


_RE4_VALUABLE_ITEM_IDS: frozenset[int] = frozenset(
    {
        120800000,  # 尖晶石
        120830400,  # 红宝石
        120832000,  # 祖母绿
        120833600,  # 蓝宝石
        120835200,  # 黄钻石
        120838400,  # 亚历山大石
        120840000,  # 金条
        120841600,  # 金条（大）
        120843200,  # 金砖
        120849600,  # 水晶矿石
        120857600,  # 红色线柱石
        120864000,  # 紫馨石
        120865600,  # 刮花的祖母绿
    }
)

_RE4_SPECIAL_TREASURE_ITEM_IDS: frozenset[int] = frozenset(
    {
        277083456,  # 金壳鸡蛋（全流程仅2个，关联悬赏任务）
    }
)

_RE4_AMMO_LOW_THRESHOLDS: dict[int, int] = {
    112800000: 15,  # 手枪弹药
    127361600: 15,  # 手枪弹药（备用ID）
    112803200: 6,   # 霰弹枪弹药
    112804800: 6,   # 步枪弹药
    112806400: 30,  # 冲锋枪弹药
    112801600: 3,   # 马格南弹药
    112808000: 3,   # 弩箭
}


def _canonical_re4_ammo_id(ammo_id: int | None) -> int | None:
    if ammo_id is None:
        return None
    if ammo_id == 127361600:
        return 112800000
    if ammo_id in _RE4_AMMO_LOW_THRESHOLDS:
        return ammo_id
    return None


def _infer_re4_weapon_ammo_id(weapon_item_id: Any, raw_ammo_id: Any = None) -> int | None:
    aid = _canonical_re4_ammo_id(_as_int(raw_ammo_id))
    if aid is not None:
        return aid
    wid = _as_int(weapon_item_id)
    if wid is None:
        return None
    if 274835456 <= wid <= 274900000:
        return 112800000  # Handgun
    if 274995456 <= wid <= 275050000:
        return 112803200  # Shotgun
    if 275155456 <= wid <= 275200000:
        return 112806400  # SMG
    if 275475456 <= wid <= 275550000:
        return 112804800  # Rifle
    if 275635456 <= wid <= 275700000:
        return 112801600  # Magnum
    if 275795456 <= wid <= 275800000:
        return 112808000  # Bolt Thrower
    return None


def _classify_re4_item_kind(item_id: Any) -> str:
    iid = _as_int(item_id)
    if iid is None:
        return "drop_item"
    if iid in _RE4_VALUABLE_ITEM_IDS:
        return "valuable"
    if iid in _RE4_SPECIAL_TREASURE_ITEM_IDS:
        return "treasure"
    if (120800000 <= iid <= 120960000) or (122400000 <= iid <= 122416000):
        return "treasure"
    if 116000000 <= iid <= 116009600:
        return "attachment"
    if (274835456 <= iid <= 275800000) or (276275456 <= iid <= 276280000) or (278035456 <= iid <= 278040000):
        return "weapon"
    if 276435456 <= iid <= 276446000:
        return "melee_weapon"
    if iid in (119244800, 119256000):
        return "small_key"
    if 118880000 <= iid <= 119288000:
        return "key_item"
    if (114080000 <= iid <= 114424000) or iid == 127360000:
        return "healing"
    if 277075456 <= iid <= 277088256:
        return "throwable"
    if (112320000 <= iid <= 112814400) or iid == 127361600:
        return "ammo"
    if 117600000 <= iid <= 117606400:
        return "resource"
    return "drop_item"


def _inventory_unavailable(raw):
    return bool(_section(raw, "game_state").get("pause_menu_lock")
                and not raw.get("inventory") and not raw.get("weapons"))


def _analyze_re4_supply_priorities(raw: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Compute (low_supply_kinds, urgent_supply_item_ids, deprioritized_supply_item_ids)."""
    low_kinds: list[str] = []
    hp_ratio = raw.get("health_ratio")
    if not _is_number(hp_ratio):
        hp, max_hp = raw.get("health"), raw.get("max_health")
        hp_ratio = hp / max_hp if _is_number(hp) and _is_number(max_hp) and max_hp > 0 else None
    if hp_ratio is not None and hp_ratio < 0.55:
        low_kinds.append("healing")

    if _inventory_unavailable(raw):
        # Equipped slots may survive a menu transition while reserves disappear.
        return low_kinds, [], []

    has_items = False
    healing_total = 0
    inv_ammo_counts: dict[int, int] = {}
    owned_ammo_ids: set[int] = set()
    for entry in _records(raw.get("inventory")):
        iid = _as_int(entry.get("item_id"))
        if iid is not None and 124320000 <= iid <= 124400000:
            continue
        has_items = True
        count = _as_int(entry.get("count"))
        cnt = max(0, count) if count is not None else 1
        kind = _classify_re4_item_kind(iid)
        if kind == "healing":
            healing_total += cnt
        elif kind == "ammo":
            cid = _canonical_re4_ammo_id(iid)
            if cid is not None:
                inv_ammo_counts[cid] = inv_ammo_counts.get(cid, 0) + cnt
        elif kind == "weapon":
            wid_ammo = _infer_re4_weapon_ammo_id(iid)
            if wid_ammo is not None:
                owned_ammo_ids.add(wid_ammo)

    if has_items and healing_total <= 1 and "healing" not in low_kinds:
        low_kinds.append("healing")

    loaded_ammo_counts: dict[int, int] = {}
    wp_case_ammo_counts: dict[int, int] = {}
    for wp in _records(raw.get("weapons")):
        cid = _infer_re4_weapon_ammo_id(wp.get("item_id"), wp.get("ammo_id"))
        if cid is None:
            continue
        owned_ammo_ids.add(cid)
        for loaded_key in ("ammo_loaded", "ammo_disp", "ammo_in_clip", "ammo"):
            val = wp.get(loaded_key)
            if _is_number(val) and val >= 0:
                loaded_ammo_counts[cid] = loaded_ammo_counts.get(cid, 0) + int(val)
                break
        for case_key in ("ammo_in_case", "ammo_item_count"):
            val = wp.get(case_key)
            if _is_number(val) and val >= 0:
                wp_case_ammo_counts[cid] = max(wp_case_ammo_counts.get(cid, 0), int(val))
                break

    for eq in _records(raw.get("equipped_weapons")):
        cid = _infer_re4_weapon_ammo_id(eq.get("item_id"), eq.get("ammo_id"))
        if cid is not None:
            owned_ammo_ids.add(cid)

    urgent_item_ids: list[str] = []
    deprioritized_item_ids: list[str] = []
    if owned_ammo_ids:
        for cid in sorted(owned_ammo_ids):
            threshold = _RE4_AMMO_LOW_THRESHOLDS.get(cid, 0)
            total_for_caliber = loaded_ammo_counts.get(cid, 0) + max(
                inv_ammo_counts.get(cid, 0),
                wp_case_ammo_counts.get(cid, 0),
            )
            if total_for_caliber <= threshold:
                urgent_item_ids.append(str(cid))
                if cid == 112800000:
                    urgent_item_ids.append("127361600")
        for aid in sorted(_RE4_AMMO_LOW_THRESHOLDS):
            cid = _canonical_re4_ammo_id(aid)
            if cid is not None and cid not in owned_ammo_ids:
                deprioritized_item_ids.append(str(aid))

    return low_kinds, urgent_item_ids, deprioritized_item_ids


def _detect_re4_low_supply_kinds(raw: dict[str, Any]) -> list[str]:
    """Identify scarce combat sustain categories from vitals and inventory."""
    low_kinds, _, _ = _analyze_re4_supply_priorities(raw)
    return low_kinds


def _camera_pose(camera: dict[str, Any]) -> CameraPose | None:
    position = _vec3(camera.get("position"))
    yaw = camera.get("yaw_deg")
    # Convert the engine camera's reversed forward axis to world yaw.
    world_yaw = round((yaw + 360.0) % 360.0 - 180.0, 2) if _is_number(yaw) else None
    if position is None and world_yaw is None:
        return None
    return CameraPose(position=position, yaw_deg=world_yaw, pitch_deg=camera.get("pitch_deg"))


def _entities(
    raw: dict[str, Any], world_items: dict[str, Any], collectibles: dict[str, Any],
) -> tuple[EntitiesState, list[dict[str, Any]]]:
    partner_raw = _section(raw, "partner")
    hostiles: list[EntityEntry] = []
    ambient_creatures: list[dict[str, Any]] = []
    for enemy in _records(raw.get("nearby_enemies")):
        if _is_re4_ambient_creature(enemy):
            if not enemy.get("is_dead"):
                ambient_creatures.append(
                    {
                        "id": enemy.get("kind_id"),
                        "name": enemy.get("kind_name"),
                        "distance": enemy.get("distance"),
                        "position": enemy.get("position"),
                        "stage_id": enemy.get("stage_id"),
                    }
                )
            continue
        status = "dead" if enemy.get("is_dead") else ("alert" if enemy.get("is_alert") else "idle")
        hostiles.append(
            EntityEntry(
                id=enemy.get("kind_id"),
                name=enemy.get("kind_name"),
                kind="enemy",
                position=_vec3(enemy.get("position")),
                distance=enemy.get("distance"),
                health=enemy.get("health"),
                max_health=enemy.get("max_health"),
                status=status,
                stage_id=enemy.get("stage_id"),
                is_finding_player=enemy.get("is_finding_player"),
                is_combat_ready=enemy.get("is_combat_ready"),
            )
        )

    allies: list[EntityEntry] = []
    if _is_re4_partner_present(partner_raw, raw.get("stage_id")):
        allies.append(
            EntityEntry(
                id=partner_raw.get("kind_id"),
                name=partner_raw.get("kind_name"),
                kind="partner",
                position=_vec3(partner_raw.get("position")),
                distance=partner_raw.get("distance"),
                health=partner_raw.get("health"),
                max_health=partner_raw.get("max_health"),
            )
        )

    interactables: list[EntityEntry] = []
    raw_items = _records(world_items.get("nearby_items"))
    clean_pendant_positions = [
        _vec3(item.get("position"))
        for item in raw_items
        if _as_int(item.get("item_id")) == 120801600
    ]
    for item in raw_items:
        iid = _as_int(item.get("item_id"))
        item_pos = _vec3(item.get("position"))
        # Avoid showing both clean & dirty variants stacked at the exact same spot
        if iid == 120803200 and item_pos is not None and any(
            p is not None and ((p.x - item_pos.x) ** 2 + (p.y - item_pos.y) ** 2 + (p.z - item_pos.z) ** 2) < 0.25
            for p in clean_pendant_positions
        ):
            continue
        interactables.append(
            EntityEntry(
                id=item.get("item_id"),
                name=item.get("name"),
                kind=_classify_re4_item_kind(iid),
                position=item_pos,
                distance=item.get("distance"),
                count=item.get("count"),
                stage_id=item.get("stage_id"),
                ignore_treasure_map=item.get("ignore_treasure_map"),
            )
        )
    for key, name, kind in (
        ("stage_remaining_blue_coins", "蓝色徽章", "blue_medallion"),
        ("stage_remaining_castellans", "发条人偶", "clockwork_castellan"),
    ):
        for item in _records(collectibles.get(key)):
            interactables.append(EntityEntry(
                id=item.get("id"), name=name, kind=kind, position=_vec3(item.get("position")),
                stage_id=item.get("stage_id"), detected=item.get("detected"),
            ))

    return EntitiesState(
        nearby_hostiles=hostiles, allies=allies, nearby_interactables=interactables,
    ), ambient_creatures


class Re4RemakeAdapter(BaseGameAdapter):
    """Maps REFramework Lua telemetry_state.json into standard TelemetryFrame v1.0."""

    game_id = "re4_remake"

    def __init__(self, source_path: Path | None = None, *, stale_after_sec: float = STALE_AFTER_SEC) -> None:
        self.source_path = source_path
        self._stale_after_sec = float(stale_after_sec)
        self._polled_source_path: Path | None = None
        self._cached_auto_source: Path | None = None
        self._next_probe_mono: float = 0.0
        self._last_polled_stat: tuple[str, int, int] | None = None

    def _read_json_file(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        for attempt in range(3):
            try:
                with path.open("r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                    return raw if isinstance(raw, dict) else None
            except json.JSONDecodeError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
        return None

    def read_raw(self) -> dict[str, Any] | None:
        if self.source_path is None:
            return None
        return self._read_json_file(self.source_path)

    def _resolve_poll_source(self) -> Path | None:
        if self.source_path is not None:
            return self.source_path
        now_mono = time.monotonic()
        if self._cached_auto_source is not None and self._cached_auto_source.is_file():
            try:
                age = time.time() - self._cached_auto_source.stat().st_mtime
                if age <= self._stale_after_sec:
                    return self._cached_auto_source
            except OSError:
                pass
        if now_mono < self._next_probe_mono:
            return self._cached_auto_source
        self._next_probe_mono = now_mono + 2.0
        best_path: Path | None = None
        best_mtime: float = -1.0
        for candidate in _candidate_telemetry_sources():
            try:
                if not candidate.is_file():
                    continue
                mtime = candidate.stat().st_mtime
            except OSError:
                continue
            if mtime > best_mtime:
                best_mtime = mtime
                best_path = candidate
        if best_path is not None:
            self._cached_auto_source = best_path
        return self._cached_auto_source

    def poll_raw(self) -> dict[str, Any] | None:
        path = self._resolve_poll_source()
        if path is None:
            return None
        try:
            st = path.stat()
        except OSError:
            return None
        if (time.time() - st.st_mtime) > self._stale_after_sec:
            return None
        stat_key = (os.path.normcase(str(path)), st.st_mtime_ns, st.st_size)
        if stat_key == self._last_polled_stat:
            return None
        raw = self._read_json_file(path)
        if raw is not None:
            self._polled_source_path = path
            self._last_polled_stat = stat_key
        return raw

    def _source_age_sec(self) -> float | None:
        active = self.source_path or self._polled_source_path
        if active is None or not active.is_file():
            return None
        return round(max(0.0, time.time() - active.stat().st_mtime), 3)

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        campaign = _section(raw, "campaign")
        objective_raw = _section(raw, "objective")
        map_state = _section(raw, "map_state")
        player_state = _section(raw, "player_state")
        game_state = _section(raw, "game_state")
        camera_raw = _section(raw, "camera")
        world_items = _section(raw, "world_items")
        collectibles = _section(raw, "collectibles")

        pos = _vec3(raw.get("position"))
        cam_pose = _camera_pose(camera_raw)
        currencies = {
            currency: float(raw[key])
            for key, currency in (("money_ptas", "ptas"), ("spinel_count", "spinels"))
            if _is_number(raw.get(key))
        }

        entities, ambient_creatures = _entities(raw, world_items, collectibles)
        chapter_val = campaign.get("chapter_number")
        if chapter_val is None:
            chapter_val = campaign.get("chapter_id")

        floor_val = map_state.get("player_floor_id")
        if floor_val is None:
            floor_val = map_state.get("floor_id")

        low_kinds, urgent_supply_ids, deprioritized_supply_ids = _analyze_re4_supply_priorities(raw)
        owned = [
            entry for key in ("weapons", "equipped_weapons", "inventory")
            for entry in _records(raw.get(key))
            if not _is_number(entry.get("count")) or entry["count"] > 0
        ]
        if current := _section(raw, "current_weapon"):
            owned.append(current)
        owned_ids = sorted({str(entry["item_id"]) for entry in owned if entry.get("item_id") is not None})
        owned_names = sorted({entry["name"].strip() for entry in owned
                              if isinstance(entry.get("name"), str) and entry["name"].strip()})
        frame = TelemetryFrame(
            game_id=self.game_id,
            timestamp=raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            source=SourceInfo(
                adapter="reframework_lua_bridge",
                transport="file_bridge",
                engine="RE Engine",
            ),
            capabilities=Capabilities(
                position=pos is not None,
                heading=raw.get("heading_yaw_deg") is not None,
                camera=cam_pose is not None,
                vitals=raw.get("health") is not None,
                objective=objective_raw.get("purpose_text") is not None
                or objective_raw.get("purpose_id") is not None,
                region=raw.get("stage_id") is not None or bool(campaign),
                economy=bool(currencies),
                entities=isinstance(raw.get("nearby_enemies"), list) or bool(
                    world_items or entities.allies or entities.nearby_interactables
                ),
                screen_capture=False,
            ),
            session=SessionState(
                mode=campaign.get("campaign_mode"),
                difficulty=campaign.get("difficulty_label") or campaign.get("difficulty_name"),
                save_count=_as_int(campaign.get("save_count")),
                in_combat=bool(
                    player_state.get("is_battle")
                    or player_state.get("is_combating")
                    or game_state.get("is_combat_state")
                ),
                in_cutscene=bool(
                    game_state.get("is_playing_event")
                    or game_state.get("is_camera_demo")
                    or camera_raw.get("is_event_camera")
                ),
                in_menu=bool(game_state.get("pause_menu_lock") or game_state.get("is_shop_busy")),
                in_safe_zone=player_state.get("in_safe_room"),
                paused=bool(game_state.get("pause_menu_lock")),
                game_over=game_state.get("is_game_over"),
            ),
            region=RegionState(
                chapter=chapter_val,
                chapter_name=campaign.get("chapter_name"),
                zone_id=str(raw["stage_id"]) if raw.get("stage_id") is not None else None,
                zone_name=raw.get("stage_name"),
                sub_zone=str(map_state["location_id"]) if map_state.get("location_id") is not None else None,
                floor=floor_val,
                map_id=map_state.get("map_scene_name") or map_state.get("map_scene_id"),
            ),
            pose=Pose(
                position=pos,
                heading_yaw_deg=raw.get("heading_yaw_deg"),
                camera=cam_pose,
                coord_system=RE4_COORD_SYSTEM,
            ),
            vitals=VitalsState(
                health=raw.get("health"),
                max_health=raw.get("max_health"),
                health_ratio=raw.get("health_ratio"),
            ),
            objective=ObjectiveState(
                current_id=objective_raw.get("purpose_id"),
                current_text=objective_raw.get("purpose_text"),
            ),
            economy=EconomyState(currencies=currencies),
            entities=entities,
            extensions={
                "inventory_unavailable": _inventory_unavailable(raw),
                "owned_item_ids": owned_ids,
                "owned_item_names": owned_names,
                "inventory": raw.get("inventory"),
                "weapons": raw.get("weapons"),
                "current_weapon": raw.get("current_weapon"),
                "equipped_weapons": raw.get("equipped_weapons"),
                "game_rank": raw.get("game_rank"),
                "collectibles": collectibles or None,
                "files_summary": raw.get("files_summary"),
                "quest_progress": raw.get("quest_progress"),
                "player_state": player_state or None,
                "game_state": game_state or None,
                "world_items_stage_uncollected_count": world_items.get("stage_uncollected_count"),
                "ambient_creatures": ambient_creatures or None,
                "low_supply_kinds": low_kinds,
                "urgent_supply_item_ids": urgent_supply_ids,
                "deprioritized_supply_item_ids": deprioritized_supply_ids,
            },
            meta=MetaInfo(
                error=raw.get("error") or raw.get("inventory_error") or raw.get("quest_progress_error"),
                source_age_sec=self._source_age_sec(),
            ),
        )
        frame.validate_schema()
        return frame


async def _push_loop(source: Path, server_url: str, interval: float) -> None:
    adapter = Re4RemakeAdapter(source_path=source)
    endpoint = server_url.rstrip("/") + "/api/v1/telemetry"

    async with client_session(timeout=aiohttp.ClientTimeout(total=5)) as session:
        # Lua timestamps have second precision. Only skip a successfully delivered identical frame.
        last_sent = None
        next_error_log = 0.0
        while True:
            try:
                raw = adapter.read_raw()
                if raw is not None and raw != last_sent:
                    frame = adapter.transform(raw)
                    async with session.post(endpoint, json=frame.model_dump(mode="json")) as resp:
                        resp.raise_for_status()
                        last_sent = raw
            except (json.JSONDecodeError, FileNotFoundError):
                pass  # REFramework can be between writes.
            except Exception as exc:
                if time.monotonic() >= next_error_log:
                    print(f"[re4_bridge] error: {str(exc)[:400]}", flush=True)
                    next_error_log = time.monotonic() + 10
            await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="RE4 Remake telemetry bridge")
    parser.add_argument(
        "--source",
        type=Path,
        default=DEFAULT_TELEMETRY_SOURCE,
        help="Path to REFramework telemetry_state.json",
    )
    parser.add_argument("--server", default="http://127.0.0.1:17890", help="Unified server base URL")
    parser.add_argument("--interval", type=float, default=0.25, help="Polling interval in seconds")
    parser.add_argument("--once", action="store_true", help="Transform one frame and print to stdout")
    args = parser.parse_args()
    if args.once:
        adapter = Re4RemakeAdapter(source_path=args.source)
        raw = adapter.read_raw()
        if raw is None:
            raise FileNotFoundError(f"Telemetry source not found: {args.source}")
        frame = adapter.transform(raw)
        print(json.dumps(frame.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("--interval must be positive and finite")
    asyncio.run(_push_loop(args.source, args.server, args.interval))


if __name__ == "__main__":
    main()
