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
        for enemy in raw.get("nearby_enemies") or []:
            if not isinstance(enemy, dict):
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
        if partner_raw.get("found"):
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
        for item in world_items.get("nearby_items") or []:
            if not isinstance(item, dict):
                continue
            interactables.append(
                EntityEntry(
                    id=item.get("item_id"),
                    name=item.get("name"),
                    kind="drop_item",
                    position=_vec3(item.get("position")),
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
