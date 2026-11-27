from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from core.adapter_base import BaseGameAdapter
from core.models import (
    Capabilities,
    CoordSystem,
    EconomyState,
    Pose,
    RegionState,
    SessionState,
    SourceInfo,
    TelemetryFrame,
    Vec3,
    VitalsState,
    validate_telemetry_dict,
)


GTA5_COORD_SYSTEM = CoordSystem(
    up_axis="z",
    handedness="right",
    unit="meter",
    yaw_zero="north_+y",
)


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    if all(isinstance(v, (int, float)) for v in (x, y, z)):
        return Vec3(x=float(x), y=float(y), z=float(z))
    return None


class Gta5Adapter(BaseGameAdapter):
    """GTA V (ScriptHookV / SHVDN) scaffold adapter.

    ScriptHookV C++/C# mods may also bypass this class and push standard
    TelemetryFrame JSON directly to POST /api/v1/telemetry or WS /ws/ingest.
    """

    game_id = "gta5"

    def transform(self, raw: dict[str, Any]) -> TelemetryFrame:
        pos = _vec3(raw.get("position"))
        health = raw.get("health")
        max_health = raw.get("max_health")
        ratio = (
            float(health) / float(max_health)
            if isinstance(health, (int, float)) and isinstance(max_health, (int, float)) and max_health > 0
            else None
        )
        currencies: dict[str, float] = {}
        if isinstance(raw.get("cash"), (int, float)):
            currencies["cash"] = float(raw["cash"])
        if isinstance(raw.get("bank"), (int, float)):
            currencies["bank"] = float(raw["bank"])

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
                heading=raw.get("heading_yaw_deg") is not None,
                camera=False,
                vitals=health is not None,
                objective=raw.get("mission_name") is not None,
                region=raw.get("zone_name") is not None,
                economy=bool(currencies),
                entities=False,
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=raw.get("mode") or "story",
                in_combat=raw.get("in_combat"),
            ).model_dump(mode="json"),
            "region": RegionState(
                zone_id=raw.get("zone_code"),
                zone_name=raw.get("zone_name"),
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=raw.get("heading_yaw_deg"),
                coord_system=GTA5_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra={"armor": raw.get("armor")} if raw.get("armor") is not None else None,
            ).model_dump(mode="json"),
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "extensions": {
                "wanted_level": raw.get("wanted_level"),
                "in_vehicle": raw.get("in_vehicle"),
                "vehicle_name": raw.get("vehicle_name"),
                "waypoint": raw.get("waypoint"),
                "stocks": raw.get("stocks"),
            },
        }
        return validate_telemetry_dict(frame_dict)
