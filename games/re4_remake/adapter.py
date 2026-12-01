from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Any

import aiohttp

from core.adapter_base import BaseGameAdapter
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
    validate_telemetry_dict,
)


RE4_COORD_SYSTEM = CoordSystem(
    up_axis="y",
    handedness="right",
    unit="meter",
    yaw_zero="north_+z",
)


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    if all(isinstance(v, (int, float)) for v in (x, y, z)):
        return Vec3(x=float(x), y=float(y), z=float(z))
    return None


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    return None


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
    if isinstance(dist, (int, float)) and not isinstance(dist, bool) and float(dist) > 80.0:
        return False
    p_stage = _as_int(partner_raw.get("stage_id"))
    s_stage = _as_int(raw_stage_id)
    if p_stage is not None and s_stage is not None and p_stage >= 0 and s_stage >= 0:
        if (p_stage // 1000) != (s_stage // 1000) and (dist is None or float(dist) > 50.0):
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


def _analyze_re4_supply_priorities(raw: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """Compute (low_supply_kinds, urgent_supply_item_ids, deprioritized_supply_item_ids)."""
    low_kinds: list[str] = []
    hp_ratio = raw.get("health_ratio")
    if not isinstance(hp_ratio, (int, float)) or isinstance(hp_ratio, bool):
        hp, max_hp = raw.get("health"), raw.get("max_health")
        if (
            isinstance(hp, (int, float))
            and not isinstance(hp, bool)
            and isinstance(max_hp, (int, float))
            and not isinstance(max_hp, bool)
            and max_hp > 0
        ):
            hp_ratio = float(hp) / float(max_hp)
        else:
            hp_ratio = None
    if isinstance(hp_ratio, (int, float)) and not isinstance(hp_ratio, bool) and float(hp_ratio) < 0.55:
        low_kinds.append("healing")

    inventory = raw.get("inventory") if isinstance(raw.get("inventory"), list) else []
    weapons = raw.get("weapons") if isinstance(raw.get("weapons"), list) else []
    equipped_weapons = raw.get("equipped_weapons") if isinstance(raw.get("equipped_weapons"), list) else []

    non_recipe_items: list[tuple[int | None, dict[str, Any]]] = []
    for entry in inventory:
        if not isinstance(entry, dict):
            continue
        iid = _as_int(entry.get("item_id"))
        if iid is not None and 124320000 <= iid <= 124400000:
            continue
        non_recipe_items.append((iid, entry))

    healing_total = 0
    inv_ammo_counts: dict[int, int] = {}
    owned_ammo_ids: set[int] = set()
    for iid, entry in non_recipe_items:
        cnt_raw = entry.get("count")
        cnt = int(cnt_raw) if isinstance(cnt_raw, (int, float)) and not isinstance(cnt_raw, bool) else 1
        cnt = max(0, cnt)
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

    if non_recipe_items and healing_total <= 1 and "healing" not in low_kinds:
        low_kinds.append("healing")

    loaded_ammo_counts: dict[int, int] = {}
    wp_case_ammo_counts: dict[int, int] = {}
    for wp in weapons:
        if not isinstance(wp, dict):
            continue
        cid = _infer_re4_weapon_ammo_id(wp.get("item_id"), wp.get("ammo_id"))
        if cid is None:
            continue
        owned_ammo_ids.add(cid)
        for loaded_key in ("ammo_loaded", "ammo_disp", "ammo_in_clip", "ammo"):
            val = wp.get(loaded_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                loaded_ammo_counts[cid] = loaded_ammo_counts.get(cid, 0) + int(val)
                break
        for case_key in ("ammo_in_case", "ammo_item_count"):
            val = wp.get(case_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
                wp_case_ammo_counts[cid] = max(wp_case_ammo_counts.get(cid, 0), int(val))
                break

    for eq in equipped_weapons:
        if not isinstance(eq, dict):
            continue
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


class Re4RemakeAdapter(BaseGameAdapter):
    """Maps REFramework Lua telemetry_state.json into standard TelemetryFrame v1.0."""

    game_id = "re4_remake"

    def __init__(self, source_path: Path | None = None) -> None:
        self.source_path = source_path

    def read_raw(self) -> dict[str, Any] | None:
        if self.source_path is None or not self.source_path.is_file():
            return None
        for attempt in range(3):
            try:
                with self.source_path.open("r", encoding="utf-8") as handle:
                    return json.load(handle)
            except json.JSONDecodeError:
                if attempt == 2:
                    raise
                time.sleep(0.02)
        return None

    def _source_age_sec(self) -> float | None:
        if self.source_path is None or not self.source_path.is_file():
            return None
        return round(max(0.0, time.time() - self.source_path.stat().st_mtime), 3)

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        campaign = raw.get("campaign") if isinstance(raw.get("campaign"), dict) else {}
        objective_raw = raw.get("objective") if isinstance(raw.get("objective"), dict) else {}
        map_state = raw.get("map_state") if isinstance(raw.get("map_state"), dict) else {}
        player_state = raw.get("player_state") if isinstance(raw.get("player_state"), dict) else {}
        game_state = raw.get("game_state") if isinstance(raw.get("game_state"), dict) else {}
        camera_raw = raw.get("camera") if isinstance(raw.get("camera"), dict) else None
        world_items = raw.get("world_items") if isinstance(raw.get("world_items"), dict) else {}
        collectibles = raw.get("collectibles") if isinstance(raw.get("collectibles"), dict) else {}
        partner_raw = raw.get("partner") if isinstance(raw.get("partner"), dict) else {}

        pos = _vec3(raw.get("position"))
        cam_pose: CameraPose | None = None
        if camera_raw is not None:
            cam_pos = _vec3(camera_raw.get("position"))
            raw_cam_yaw = camera_raw.get("yaw_deg")
            world_cam_yaw = (
                ((float(raw_cam_yaw) + 360.0) % 360.0) - 180.0
                if isinstance(raw_cam_yaw, (int, float))
                else None
            )
            if cam_pos is not None or world_cam_yaw is not None:
                cam_pose = CameraPose(
                    position=cam_pos,
                    yaw_deg=round(world_cam_yaw, 2) if world_cam_yaw is not None else None,
                    pitch_deg=camera_raw.get("pitch_deg"),
                )

        currencies: dict[str, float] = {}
        if isinstance(raw.get("money_ptas"), (int, float)):
            currencies["ptas"] = float(raw["money_ptas"])
        if isinstance(raw.get("spinel_count"), (int, float)):
            currencies["spinels"] = float(raw["spinel_count"])

        hostiles: list[EntityEntry] = []
        ambient_creatures: list[dict[str, Any]] = []
        for enemy in raw.get("nearby_enemies") or []:
            if not isinstance(enemy, dict):
                continue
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
        raw_items = [item for item in (world_items.get("nearby_items") or []) if isinstance(item, dict)]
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
        for coin in collectibles.get("stage_remaining_blue_coins") or []:
            if isinstance(coin, dict):
                interactables.append(
                    EntityEntry(
                        id=coin.get("id"),
                        name="蓝色徽章",
                        kind="blue_medallion",
                        position=_vec3(coin.get("position")),
                        stage_id=coin.get("stage_id"),
                        detected=coin.get("detected"),
                    )
                )
        for doll in collectibles.get("stage_remaining_castellans") or []:
            if isinstance(doll, dict):
                interactables.append(
                    EntityEntry(
                        id=doll.get("id"),
                        name="发条人偶",
                        kind="clockwork_castellan",
                        position=_vec3(doll.get("position")),
                        stage_id=doll.get("stage_id"),
                        detected=doll.get("detected"),
                    )
                )

        chapter_val = campaign.get("chapter_number")
        if chapter_val is None:
            chapter_val = campaign.get("chapter_id")

        floor_val = map_state.get("player_floor_id")
        if floor_val is None:
            floor_val = map_state.get("floor_id")

        low_kinds, urgent_supply_ids, deprioritized_supply_ids = _analyze_re4_supply_priorities(raw)
        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter="reframework_lua_bridge",
                transport="file_bridge",
                engine="RE Engine",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=raw.get("heading_yaw_deg") is not None,
                camera=cam_pose is not None,
                vitals=raw.get("health") is not None,
                objective=objective_raw.get("purpose_text") is not None
                or objective_raw.get("purpose_id") is not None,
                region=raw.get("stage_id") is not None or bool(campaign),
                economy=bool(currencies),
                entities=raw.get("nearby_enemies") is not None or bool(world_items),
                screen_capture=False,
            ).model_dump(mode="json"),
            "session": SessionState(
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
                    or (camera_raw.get("is_event_camera") if camera_raw else False)
                ),
                in_menu=bool(game_state.get("pause_menu_lock") or game_state.get("is_shop_busy")),
                in_safe_zone=player_state.get("in_safe_room"),
                paused=bool(game_state.get("pause_menu_lock")),
                game_over=game_state.get("is_game_over"),
            ).model_dump(mode="json"),
            "region": RegionState(
                chapter=chapter_val,
                chapter_name=campaign.get("chapter_name"),
                zone_id=str(raw["stage_id"]) if raw.get("stage_id") is not None else None,
                zone_name=raw.get("stage_name"),
                sub_zone=str(map_state["location_id"]) if map_state.get("location_id") is not None else None,
                floor=floor_val,
                map_id=map_state.get("map_scene_name") or map_state.get("map_scene_id"),
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=raw.get("heading_yaw_deg"),
                camera=cam_pose,
                coord_system=RE4_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=raw.get("health"),
                max_health=raw.get("max_health"),
                health_ratio=raw.get("health_ratio"),
            ).model_dump(mode="json"),
            "objective": ObjectiveState(
                current_id=objective_raw.get("purpose_id"),
                current_text=objective_raw.get("purpose_text"),
            ).model_dump(mode="json"),
            "economy": EconomyState(currencies=currencies).model_dump(mode="json"),
            "entities": EntitiesState(
                nearby_hostiles=hostiles,
                allies=allies,
                nearby_interactables=interactables,
            ).model_dump(mode="json"),
            "extensions": {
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
            "meta": MetaInfo(
                error=raw.get("error") or raw.get("inventory_error") or raw.get("quest_progress_error"),
                source_age_sec=self._source_age_sec(),
            ).model_dump(mode="json"),
        }
        return validate_telemetry_dict(frame_dict)


async def _push_loop(source: Path, server_url: str, interval: float) -> None:
    adapter = Re4RemakeAdapter(source_path=source)
    endpoint = server_url.rstrip("/") + "/api/v1/telemetry"

    async with aiohttp.ClientSession() as session:
        last_timestamp: str | None = None
        while True:
            try:
                raw = adapter.read_raw()
                if raw is not None:
                    ts = raw.get("timestamp")
                    if ts != last_timestamp:
                        frame = adapter.transform(raw)
                        async with session.post(endpoint, json=frame.model_dump(mode="json")) as resp:
                            if resp.status >= 400:
                                text = await resp.text()
                                print(f"[re4_bridge] push failed ({resp.status}): {text}")
                            else:
                                last_timestamp = ts
            except (json.JSONDecodeError, OSError):
                pass
            except Exception as exc:
                print(f"[re4_bridge] error: {exc}")
            await asyncio.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="RE4 Remake telemetry bridge")
    parser.add_argument(
        "--source",
        type=Path,
        default=Path(r"E:\RE\RE4\reframework\data\telemetry_state.json"),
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
    asyncio.run(_push_loop(args.source, args.server, args.interval))


if __name__ == "__main__":
    main()
