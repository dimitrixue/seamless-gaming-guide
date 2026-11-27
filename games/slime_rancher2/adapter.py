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


SR2_COORD_SYSTEM = CoordSystem(
    up_axis="y",
    handedness="left",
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


class SlimeRancher2Adapter(BaseGameAdapter):
    """Slime Rancher 2 (Unity IL2CPP / Screen-Fallback) scaffold adapter."""

    game_id = "slime_rancher2"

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
        if isinstance(raw.get("newbucks"), (int, float)):
            currencies["newbucks"] = float(raw["newbucks"])

        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter=raw.get("adapter") or "screen_only_bridge",
                transport=raw.get("transport") or "http_push",
                engine="Unity (IL2CPP)",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=raw.get("heading_yaw_deg") is not None,
                camera=False,
                vitals=health is not None,
                objective=False,
                region=raw.get("biome_name") is not None,
                economy=bool(currencies),
                entities=False,
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=raw.get("mode") or "exploration",
            ).model_dump(mode="json"),
            "region": RegionState(
                chapter=raw.get("day"),
                zone_name=raw.get("biome_name"),
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=raw.get("heading_yaw_deg"),
                coord_system=SR2_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra={"energy": raw.get("energy")} if raw.get("energy") is not None else None,
            ).model_dump(mode="json"),
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "extensions": {
                "vacpack_slots": raw.get("vacpack_slots"),
                "plort_market": raw.get("plort_market"),
                "weather_event": raw.get("weather_event"),
            },
        }
        return validate_telemetry_dict(frame_dict)
