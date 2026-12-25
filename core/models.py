from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field


SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "telemetry.schema.json"


class Vec3(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: float
    y: float
    z: float


class CoordSystem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    up_axis: Literal["y", "z"]
    handedness: Literal["left", "right"]
    unit: str = "meter"
    yaw_zero: str = "north_+z"


class CameraPose(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position: Vec3 | None = None
    yaw_deg: float | None = None
    pitch_deg: float | None = None


class Pose(BaseModel):
    model_config = ConfigDict(extra="forbid")
    position: Vec3 | None = None
    heading_yaw_deg: float | None = None
    camera: CameraPose | None = None
    coord_system: CoordSystem | None = None


class SourceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    adapter: str | None = None
    transport: str | None = None
    engine: str | None = None


class Capabilities(BaseModel):
    model_config = ConfigDict(extra="allow")
    position: bool = False
    heading: bool = False
    camera: bool = False
    vitals: bool = False
    objective: bool = False
    region: bool = False
    economy: bool = False
    entities: bool = False
    screen_capture: bool = False


class SessionState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: str | None = None
    difficulty: str | None = None
    save_count: int | None = None
    in_combat: bool | None = None
    in_cutscene: bool | None = None
    in_menu: bool | None = None
    in_safe_zone: bool | None = None
    paused: bool | None = None
    game_over: bool | None = None


class RegionState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chapter: int | str | None = None
    chapter_name: str | None = None
    zone_id: str | int | None = None
    zone_name: str | None = None
    sub_zone: str | None = None
    floor: str | int | None = None
    map_id: str | int | None = None


class VitalsState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    health: float | None = None
    max_health: float | None = None
    health_ratio: float | None = None
    extra: dict[str, Any] | None = None


class ObjectiveState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_id: str | int | None = None
    current_text: str | None = None
    sub_objectives: list[dict[str, Any]] | None = None


class EconomyState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currencies: dict[str, float] | None = None


class EntityEntry(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str | int | None = None
    name: str | None = None
    kind: str | None = None
    position: Vec3 | None = None
    distance: float | None = None
    health: float | None = None
    max_health: float | None = None
    status: str | None = None


class EntitiesState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nearby_hostiles: list[EntityEntry] | None = None
    allies: list[EntityEntry] | None = None
    nearby_interactables: list[EntityEntry] | None = None


class MetaInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    error: str | None = None
    warnings: list[str] | None = None
    source_age_sec: float | None = None


class TelemetryFrame(BaseModel):
    """Unified game-agnostic telemetry envelope v1.0."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"] = "1.0"
    game_id: str = Field(min_length=1, pattern=r"^[a-z0-9_\-]+$")
    timestamp: str = Field(min_length=1)
    source: SourceInfo | None = None
    capabilities: Capabilities | None = None
    session: SessionState | None = None
    region: RegionState | None = None
    pose: Pose | None = None
    vitals: VitalsState | None = None
    objective: ObjectiveState | None = None
    economy: EconomyState | None = None
    entities: EntitiesState | None = None
    extensions: dict[str, Any] | None = None
    meta: MetaInfo | None = None


class HudHint(BaseModel):
    """Standard HUD hint payload broadcast to theme-aware overlays."""

    model_config = ConfigDict(extra="forbid")

    game_id: str = Field(min_length=1, pattern=r"^[a-z0-9_\-]+$")
    hint_level: Literal["direction", "approach", "walkthrough"] = "direction"
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    direction_deg: float | None = None
    ttl_sec: float = Field(default=6.0, gt=0)
    source_ref: str | None = None
    kind: str | None = None


@lru_cache(maxsize=1)
def load_telemetry_schema() -> dict[str, Any]:
    with SCHEMA_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


@lru_cache(maxsize=1)
def _get_schema_validator() -> Draft202012Validator:
    return Draft202012Validator(load_telemetry_schema())


def validate_telemetry_dict(payload: dict[str, Any]) -> TelemetryFrame:
    """Validate a raw dict against JSON Schema v1.0 and return a TelemetryFrame."""
    _get_schema_validator().validate(payload)
    return TelemetryFrame.model_validate(payload)


def compute_relative_bearing_deg(
    observer_pos: Vec3,
    observer_yaw_deg: float,
    target_pos: Vec3,
    coord_system: CoordSystem,
) -> float:
    """Compute signed relative bearing in [-180, 180] deg (0=ahead, +90=right, -90=left)."""
    dx = target_pos.x - observer_pos.x
    if coord_system.up_axis == "y":
        forward_axis = target_pos.z - observer_pos.z
        target_yaw_deg = (
            math.degrees(math.atan2(forward_axis, dx))
            if coord_system.yaw_zero == "east_+x"
            else math.degrees(math.atan2(dx, forward_axis))
        )
    else:
        forward_axis = target_pos.y - observer_pos.y
        target_yaw_deg = (
            math.degrees(math.atan2(forward_axis, dx))
            if coord_system.yaw_zero == "east_+x"
            else math.degrees(math.atan2(dx, forward_axis))
        )

    if coord_system.yaw_zero == "east_+x":
        invert = (coord_system.up_axis == "z") == (coord_system.handedness == "right")
    else:
        # In Y-up right-handed (+Z forward, +Y up) and Z-up left-handed (+Y forward, +Z up),
        # +yaw (CCW around +up) turns toward -right, so right-hand bearing is observer - target.
        invert = (coord_system.up_axis == "y") == (coord_system.handedness == "right")

    delta = (observer_yaw_deg - target_yaw_deg) if invert else (target_yaw_deg - observer_yaw_deg)
    return ((delta + 180.0) % 360.0) - 180.0
