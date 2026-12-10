from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from math import isfinite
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

PLUGIN_COORD_SYSTEM = SR2_COORD_SYSTEM.model_copy(update={"unit": "world-unit"})


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    if all(isinstance(v, (int, float)) for v in (x, y, z)):
        return Vec3(x=float(x), y=float(y), z=float(z))
    return None


def pod_telemetry(raw: dict) -> tuple[str | None, dict | None]:
    """Validate optional v0.4 data; never treat a missing pod as unopened."""
    save_id = raw.get("saveId")
    if save_id is not None and (not isinstance(save_id, str) or not 1 <= len(save_id) <= 256):
        raise ValueError("Invalid save identity")
    save_key = sha256(save_id.encode()).hexdigest()[:40] if save_id else None
    pods = raw.get("treasurePods")
    if pods is None:
        return save_key, None
    if not isinstance(pods, dict) or not save_id or pods.get("saveId") != save_id:
        raise ValueError("Pod/save identity mismatch")
    try:
        timestamp = datetime.fromisoformat(pods["capturedAtUtc"])
        if timestamp.utcoffset() is None:
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid pod capture timestamp") from None
    items = pods.get("items")
    if not isinstance(items, list) or len(items) > 2048:
        raise ValueError("Invalid pod records")
    ids = set()
    validated = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid pod record")
        game_id, opened, blueprint, position = (item.get(key) for key in ("gameId", "opened", "blueprintName", "position"))
        if (not isinstance(game_id, str) or not 1 <= len(game_id) <= 256 or game_id in ids
                or type(opened) is not bool or (blueprint is not None and (
                    not isinstance(blueprint, str) or len(blueprint) > 256))):
            raise ValueError("Invalid pod identity or state")
        if position is not None and (not isinstance(position, dict) or not all(
            type(position.get(axis)) in (int, float) and isfinite(position[axis]) for axis in ("x", "y", "z")
        )):
            raise ValueError("Invalid pod position")
        ids.add(game_id)
        validated.append({"game_id": game_id, "opened": opened, "blueprint": blueprint, "position": position})
    return save_key, {"captured_at": timestamp.isoformat(), "items": validated}


class SlimeRancher2Adapter(BaseGameAdapter):
    """Convert protocol 2 read-only plugins (0.3.8+) or legacy scaffold fields."""

    game_id = "slime_rancher2"

    def from_plugin(self, raw: dict[str, Any]) -> TelemetryFrame:
        if not isinstance(raw, dict) or raw.get("gameId") != "slime-rancher-2" or raw.get("protocolVersion") != 2:
            raise ValueError("Expected an SR2 protocol 2 snapshot")

        timestamp = raw.get("capturedAtUtc") or raw.get("timestampUtc")
        if not isinstance(timestamp, str):
            raise ValueError("Missing capture timestamp")
        captured_at = datetime.fromisoformat(timestamp)
        if captured_at.utcoffset() is None:
            raise ValueError("Capture timestamp must have a time zone")

        player = raw.get("player") or {}
        scene = raw.get("scene") or {}
        inventory = raw.get("inventory") or {}
        currency = raw.get("currencies") or {}
        if not all(isinstance(value, dict) for value in (player, scene, inventory, currency)):
            raise ValueError("Invalid snapshot objects")

        position = player.get("position")
        if position is not None and (
            not isinstance(position, dict)
            or not all(type(position.get(axis)) in (int, float) and isfinite(position[axis]) for axis in ("x", "y", "z"))
        ):
            raise ValueError("Invalid player position")
        yaw = player.get("yaw") if position is not None else None
        if yaw is not None and (type(yaw) not in (int, float) or not isfinite(yaw) or not 0 <= yaw <= 360):
            raise ValueError("Invalid player heading")

        slots = None
        if inventory.get("available") is True:
            slots = inventory.get("slots")
            if not isinstance(slots, list) or len(slots) > 64:
                raise ValueError("Invalid Vacpack slots")
            indices = set()
            for slot in slots:
                if not isinstance(slot, dict) or any(
                    type(slot.get(key)) is not int or not 0 <= slot[key] <= 2**31 - 1
                    for key in ("index", "count", "capacity")
                ):
                    raise ValueError("Invalid Vacpack slot")
                item_id = slot.get("itemId")
                if slot["index"] in indices or (
                    item_id is not None and (not isinstance(item_id, str) or not item_id.strip())
                ) or (slot["count"] and not item_id):
                    raise ValueError("Invalid Vacpack slot item or index")
                indices.add(slot["index"])
            slots = [{key: slot.get(key) for key in ("index", "itemId", "count", "capacity")} for slot in slots]

        newbucks = None
        if currency.get("available") is True:
            newbucks = currency.get("newbucks", currency.get("Newbucks"))
            if type(newbucks) is not int or not 0 <= newbucks <= 2**31 - 1:
                raise ValueError("Invalid Newbucks value")

        save_key, pods = pod_telemetry(raw)

        return validate_telemetry_dict({
            "schema_version": "1.0",
            "game_id": self.game_id,
            "timestamp": captured_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
            "source": SourceInfo(adapter="melonloader_read_only", transport="http_push", engine="Unity (IL2CPP)").model_dump(),
            "capabilities": Capabilities(
                position=position is not None, heading=yaw is not None, economy=newbucks is not None,
                vacpack_inventory=slots is not None,
                treasure_pods=pods is not None,
            ).model_dump(),
            "pose": Pose(
                position=_vec3(position), heading_yaw_deg=yaw, coord_system=PLUGIN_COORD_SYSTEM,
            ).model_dump() if position is not None else None,
            "economy": EconomyState(currencies={"newbucks": newbucks}).model_dump() if newbucks is not None else None,
            "extensions": {
                "unity_scene": scene.get("name") if isinstance(scene.get("name"), str) else None,
                "vacpack_slots": slots,
                "bridge_status": raw.get("status"),
                "mod_version": raw.get("modVersion"),
                "save_key": save_key,
                "treasure_pods": pods,
            },
        })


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
