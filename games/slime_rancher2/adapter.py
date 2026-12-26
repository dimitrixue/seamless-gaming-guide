from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from functools import lru_cache
from math import isfinite
import json
from pathlib import Path
from typing import Any

from core.adapter_base import BaseGameAdapter
from games.slime_rancher2.regions import REGIONAL_STAGE
from core.models import (
    CameraPose,
    Capabilities,
    CoordSystem,
    EconomyState,
    EntitiesState,
    EntityEntry,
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
GAME_DIR = Path(__file__).resolve().parent
REGION_CATALOG = json.loads((GAME_DIR / "map_catalog.json").read_text(encoding="utf-8"))["regions"]
POD_CATALOG = json.loads((GAME_DIR / "treasure_pods.json").read_text(encoding="utf-8"))
PODS_BY_GAME_ID = {pod["game_id"]: pod for pod in POD_CATALOG if pod.get("game_id")}
# Explicitly reviewed, local-only additions never enter the exported team knowledge pack.
LOCAL_PODS = GAME_DIR.parents[1] / "data" / "runtime" / "sr2-reviewed-pods.json"
try:
    local_pods = json.loads(LOCAL_PODS.read_text(encoding="utf-8"))
except (OSError, ValueError):
    local_pods = []
for pod in local_pods if isinstance(local_pods, list) else []:
    if not isinstance(pod, dict) or not isinstance(pod.get("game_id"), str) or not isinstance(pod.get("name"), str):
        continue
    coords = pod.get("world_position")
    if (pod.get("region") in {r["id"] for r in REGION_CATALOG} and isinstance(coords, dict)
            and all(type(coords.get(axis)) in (int, float) and abs(coords[axis]) < 100000 for axis in "xyz")):
        PODS_BY_GAME_ID.setdefault(pod["game_id"], pod)


def _vec3(data: Any) -> Vec3 | None:
    if not isinstance(data, dict):
        return None
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    if all(isinstance(v, (int, float)) for v in (x, y, z)):
        return Vec3(x=float(x), y=float(y), z=float(z))
    return None


@lru_cache(maxsize=16)
def _save_key(save_id: str) -> str:
    return sha256(save_id.encode()).hexdigest()[:40]


def pod_telemetry(raw: dict) -> tuple[str | None, dict | None]:
    """Validate optional v0.4 data; never treat a missing pod as unopened."""
    save_id = raw.get("saveId")
    if save_id is not None and (not isinstance(save_id, str) or not 1 <= len(save_id) <= 256):
        raise ValueError("Invalid save identity")
    save_key = _save_key(save_id) if save_id else None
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


def _read_vitals(data):
    if not isinstance(data, dict):
        return None
    def valid(value, maximum):
        return type(value) is int and type(maximum) is int and 0 <= value <= maximum and maximum > 0

    hp, limit = data.get("health"), data.get("maxHealth")
    if not valid(hp, limit):
        return None
    energy, capacity = data.get("energy"), data.get("maxEnergy")
    return VitalsState(health=hp, max_health=limit, health_ratio=hp / limit,
                       extra={"energy": energy, "max_energy": capacity} if valid(energy, capacity) else None)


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

        active = raw.get("status") == "in-game" and position and any(position[k] for k in "xyz")
        camera_yaw = player.get("cameraYaw") if active else None
        camera = (CameraPose(yaw_deg=camera_yaw)
                  if type(camera_yaw) in (float, int) and 0 <= camera_yaw <= 360 else None)
        vitals = _read_vitals(player.get("vitals")) if active else None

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
                camera=camera is not None, vitals=vitals is not None,
                vacpack_inventory=slots is not None,
                treasure_pods=pods is not None,
            ).model_dump(),
            "pose": Pose(
                position=_vec3(position), heading_yaw_deg=yaw, camera=camera, coord_system=PLUGIN_COORD_SYSTEM,
            ).model_dump() if position is not None else None,
            "vitals": vitals.model_dump() if vitals else None,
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
        if not isinstance(raw, dict):
            raise ValueError("Expected a snapshot object")
        if "protocolVersion" in raw:
            return self.transform_with_observations(raw)[0]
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

    def transform_with_observations(self, raw: dict[str, Any]) -> tuple[TelemetryFrame, dict | None]:
        """Validate the raw models once, keeping private records out of the gateway frame."""
        frame = self.from_plugin(raw)
        ext = frame.extensions
        region = next((r for r in REGION_CATALOG if ext["unity_scene"] in r["scenes"]), None)
        active = frame.pose is not None and ext["bridge_status"] == "in-game"
        if active and frame.pose.position == Vec3(x=0, y=0, z=0):
            # Origin is briefly reported during loading and contaminates map bounds.
            active = False
            frame.pose = None
            frame.capabilities.position = frame.capabilities.heading = False
        if not active:
            region = None
        frame.region = RegionState(
            zone_id=region["id"], zone_name=region["name"], chapter=REGIONAL_STAGE[region["id"]],
        ) if region else None
        frame.capabilities.region = region is not None
        frame.session = SessionState(mode="exploration", in_menu=not active)
        pods = ext.get("treasure_pods")
        rows = (pods or {}).get("items", [])
        captured = (ext.get("treasure_pods") or {}).get("captured_at")
        fresh = False
        if captured:
            age = (datetime.fromisoformat(frame.timestamp) - datetime.fromisoformat(captured)).total_seconds()
            fresh = -2 <= age <= 5
        frame.capabilities.treasure_pods = bool(fresh and region and ext.get("save_key"))
        interactables = []
        collection_updates = []
        if frame.capabilities.treasure_pods:
            for row in rows:
                known = PODS_BY_GAME_ID.get(row["game_id"])
                if known and known["region"] != region["id"]:
                    # Unity combines ranch and Fields in one loaded scene.
                    if not ({known["region"], region["id"]} <= {"conservatory", "rainbow-fields"}):
                        continue
                location = row["position"] or (known or {}).get("world_position")
                if not location:
                    continue
                point = Vec3(**location)
                if point.x == point.y == point.z == 0:
                    continue
                distance = ((point.x - frame.pose.position.x)**2 + (point.y - frame.pose.position.y)**2
                            + (point.z - frame.pose.position.z)**2)**0.5
                if distance > 1800:
                    continue
                if row["opened"]:
                    collection_updates.append({"id": row["game_id"], "name": (known or {}).get("name") or "已观测藏宝球",
                                               "status": "collected", "distance": round(distance, 2)})
                    continue
                interactables.append(EntityEntry(
                    id=row["game_id"], name=(known or {}).get("name") or "已观测藏宝球",
                    kind="treasure_pod", position=point, distance=round(distance, 2), status="unopened",
                    stage_id=region["id"], name_source="catalog" if known else "observed",
                ))
        interactables.sort(key=lambda e: (e.distance, str(e.id)))
        frame.capabilities.entities = frame.capabilities.treasure_pods
        frame.entities = EntitiesState(nearby_interactables=interactables) if frame.capabilities.entities else None
        # Shallow, bounded summaries suitable for the shared LLM prompt. Do not
        # expose the full cross-region save dump or original save filename.
        slots = ext.get("vacpack_slots")
        frame.extensions = {
            "unity_scene": ext["unity_scene"], "bridge_status": ext["bridge_status"],
            "context_epoch": ext["save_key"],
            "mod_version": ext["mod_version"], "save_key": ext["save_key"],
            "knowledge_stage_source": "minimum-proven-by-current-region" if region else None,
            "vacpack_slots": [dict(slot, name=f"{slot.get('itemId') or '空槽'} ×{slot['count']}") for slot in slots[:12]] if slots is not None else None,
            "pod_sync": {"available": frame.capabilities.treasure_pods, "records": len(rows) if fresh else 0,
                         "nearby_unopened": len(interactables), "identity": "game-model", "sampled_at": captured},
            "collection_updates": sorted(collection_updates, key=lambda row: row["distance"])[:12],
        }
        frame.source.transport = "file_ipc_http_push"
        return validate_telemetry_dict(frame.model_dump(mode="json")), pods if fresh else None
