from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any

import aiohttp

from core.adapter_base import BaseGameAdapter
from core.interfaces import LocalAdvisory
from core.models import (
    Capabilities,
    CoordSystem,
    EconomyState,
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


from .evasion_copilot import _parse_optional_bool, _parse_optional_float, to_unified_telemetry_frame
from .mission_guidance import MissionCoordinator
from .rag_retriever import SCRIPT_TO_APPROACH, resolve_catalog_key, story_knowledge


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

    def __init__(self, source: Path | None = None) -> None:
        self.source = source
        self.coordinator = MissionCoordinator()
        self._observed_chapter: int | None = None
        self._source_session: str | None = None

    def read_raw(self) -> dict[str, Any] | None:
        try:
            raw = json.loads((self.source or _default_source()).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        if "location" in raw or "active_mission_script" in raw:
            return self._transform_shvdn(raw)
        # The early adapter also accepts the scaffold's flat raw input.
        return self._transform_flat(raw)

    def _transform_shvdn(self, raw: dict[str, Any]) -> TelemetryFrame:
        if "schema_version" in raw or "pose" in raw:
            raise ValueError("Expected a raw SHVDN frame")
        for field in ("location", "player_status"):
            if raw.get(field) is not None and not isinstance(raw[field], dict):
                raise ValueError(f"SHVDN {field} must be an object")
        source_session = raw.get("source_session")
        if isinstance(source_session, str) and source_session and source_session != self._source_session:
            self.coordinator = MissionCoordinator()
            self._observed_chapter = None
            self._source_session = source_session
        script = str(raw.get("active_mission_script") or "")
        active = raw.get("is_mission_active") is True
        key = resolve_catalog_key(script) if active else None
        entry = story_knowledge().get("missions", {}).get(key, {})
        live_chapter = 6 if raw.get("story_completed") is True and not active else entry.get("chapter")
        if isinstance(live_chapter, int):
            self._observed_chapter = max(live_chapter, self._observed_chapter or 1)
        paused = raw.get("is_cutscene_active") is True
        coord = self.coordinator.evaluate(raw) if not paused else None
        mission = coord.mission if coord else None
        goal = mission.current_goal if mission and mission.stage_confidence == "confirmed" and mission.stage_id else None
        objective_id = mission.stage_id if goal else key
        title = entry.get("title_zh")
        frame = to_unified_telemetry_frame(
            raw, chapter=live_chapter or self._observed_chapter, mission_key=key,
            objective_id=objective_id, objective_text=title,
        )
        if raw.get("transport") == "http_push":
            frame["source"]["transport"] = "http_push"
        route = SCRIPT_TO_APPROACH.get(script.lower())
        if frame["objective"] and key:
            quest_ids = [key] + ([f"{key}:{route}"] if route else [])
            frame["objective"]["sub_objectives"] = [{"id": item, "kind": "quest"} for item in quest_ids]
        if coord:
            frame["extensions"].update(
                mission_approach=route,
                mission_briefing=mission.briefing or None,
                mission_stage_label=mission.substage_label,
                evasion_phase=coord.evasion.phase,
                evasion_action=coord.evasion.primary_action if coord.evasion.active else None,
                preserve_vehicle_reason=mission.constraints.preserve_vehicle_reason,
                guidance_title=coord.hud_title,
                guidance_direction=coord.l1_text,
                guidance_approach=coord.l2_text,
                guidance_walkthrough=coord.l3_text,
                guidance_bearing=coord.evasion.relative_bearing_deg if coord.primary_source != "mission" else None,
                guidance_source=mission.source_ref,
                guidance_has_evidence=not mission.knowledge_gap or coord.evasion.wanted_level > 0 or bool(mission.reminder),
                guidance_reminder=mission.reminder if not coord.evasion.active else None,
                objective_stage=goal,
            )
        return validate_telemetry_dict(frame)

    def build_local_advisory(self, frame: TelemetryFrame) -> LocalAdvisory | None:
        ext = frame.extensions or {}
        if not ext.get("guidance_has_evidence") or ext.get("is_cutscene_active"):
            return None
        return LocalAdvisory(
            title=ext["guidance_title"], direction=ext["guidance_direction"],
            approach=ext["guidance_approach"], walkthrough=ext["guidance_walkthrough"],
            direction_deg=ext.get("guidance_bearing"), source_ref=ext.get("guidance_source"),
            reminder=ext.get("guidance_reminder"),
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
    filename = "gtav_ai_telemetry.json"
    path = Path(tempfile.gettempdir()) / filename
    if os.name == "nt" and not path.is_file():
        user_temp = Path.home() / "AppData" / "Local" / "Temp" / filename
        if user_temp.is_file():
            return user_temp
    return path


def _fresh_frame(raw: dict[str, Any] | None) -> bool:
    ts = (raw or {}).get("timestamp")
    if not isinstance(ts, (float, int)) or isinstance(ts, bool):
        return False
    seconds = ts / 1000.0 if ts > 1e11 else ts
    return -2.0 <= time.time() - seconds < 5.0


async def run_bridge(adapter: Gta5Adapter, server_url: str, interval: float) -> None:
    base = server_url.rstrip("/")
    last_timestamp = None
    last_mission = None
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
                    ext = frame.extensions or {}
                    if not ext.get("is_cutscene_active"):
                        mission = ext.get("mission_key")
                        briefing = ext.get("mission_briefing")
                        if mission and mission != last_mission and briefing:
                            hint = {"game_id": frame.game_id, "title": "任务红线与金牌", "body": briefing, "ttl_sec": 10}
                            async with client.post(f"{base}/api/v1/hud/hint", json=hint) as response:
                                response.raise_for_status()
                        last_mission = mission
                elif not _fresh_frame(raw) and not stale_sent:
                    stale = adapter.transform({
                        "active_mission_script": "freeroam", "is_mission_active": False,
                        "is_cutscene_active": False,
                    }).model_copy(update={"extensions": {"telemetry_stale": True}})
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
