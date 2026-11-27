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


BANNERLORD_COORD_SYSTEM = CoordSystem(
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


class Bannerlord2Adapter(BaseGameAdapter):
    """Mount & Blade II: Bannerlord (C# SubModule) scaffold adapter."""

    game_id = "bannerlord2"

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
        if isinstance(raw.get("denars"), (int, float)):
            currencies["denars"] = float(raw["denars"])
        if isinstance(raw.get("influence"), (int, float)):
            currencies["influence"] = float(raw["influence"])

        frame_dict: dict[str, Any] = {
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": raw.get("timestamp") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": SourceInfo(
                adapter="bannerlord_submodule",
                transport=raw.get("transport") or "http_push",
                engine="TaleWorlds Engine",
            ).model_dump(mode="json"),
            "capabilities": Capabilities(
                position=pos is not None,
                heading=raw.get("heading_yaw_deg") is not None,
                camera=False,
                vitals=health is not None,
                objective=raw.get("quest_title") is not None,
                region=raw.get("settlement_name") is not None or raw.get("scene_name") is not None,
                economy=bool(currencies),
                entities=False,
                screen_capture=True,
            ).model_dump(mode="json"),
            "session": SessionState(
                mode=raw.get("mode") or "campaign_map",
                in_combat=raw.get("in_battle"),
            ).model_dump(mode="json"),
            "region": RegionState(
                chapter=raw.get("campaign_day"),
                zone_name=raw.get("settlement_name") or raw.get("scene_name"),
            ).model_dump(mode="json"),
            "pose": Pose(
                position=pos,
                heading_yaw_deg=raw.get("heading_yaw_deg"),
                coord_system=BANNERLORD_COORD_SYSTEM,
            ).model_dump(mode="json"),
            "vitals": VitalsState(
                health=health,
                max_health=max_health,
                health_ratio=ratio,
                extra={"mount_hp": raw.get("mount_hp")} if raw.get("mount_hp") is not None else None,
            ).model_dump(mode="json"),
            "economy": EconomyState(currencies=currencies or None).model_dump(mode="json"),
            "extensions": {
                "party_size": raw.get("party_size"),
                "party_morale": raw.get("party_morale"),
                "troop_roster": raw.get("troop_roster"),
                "kingdom_diplomacy": raw.get("kingdom_diplomacy"),
                "siege_state": raw.get("siege_state"),
            },
        }
        return validate_telemetry_dict(frame_dict)
