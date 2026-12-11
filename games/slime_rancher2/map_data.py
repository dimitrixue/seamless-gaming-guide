"""Project recorded SR2 world positions onto a registered map image."""
from __future__ import annotations

import json
import struct
from functools import lru_cache
from hashlib import file_digest
from math import cos, hypot, isfinite, pi, sin
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from core.models import TelemetryFrame, Vec3, compute_relative_bearing_deg
from core.poi_matcher import bearing_to_direction_label
from games.slime_rancher2.adapter import PLUGIN_COORD_SYSTEM

RUNTIME = Path(__file__).resolve().parents[2] / "data" / "runtime" / "sr2-maps"
CATALOG = json.loads(Path(__file__).with_name("map_catalog.json").read_text(encoding="utf-8"))
REGIONS = {region["id"]: region for region in CATALOG["regions"]}
TARGETS = {target["id"]: target for target in CATALOG["targets"]}
OVERWORLD_REGIONS = {"conservatory", "rainbow-fields", "ember-valley", "starlight-strand", "powderfall-bluffs"}
XY = tuple[float, float]
ID = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


class Anchor(BaseModel):
    id: str = Field(pattern=ID)
    position: Vec3
    image: XY
    role: Literal["fit", "check"]
    evidence: str | None = None


class RecordedTarget(BaseModel):
    id: str = Field(pattern=ID)
    positions: list[Vec3] = Field(min_length=1, max_length=64)
    evidence: str = Field(min_length=1)
    floor_y: XY | None = None


class MapSurvey(BaseModel):
    region: str = Field(pattern=ID)
    game_version: str = Field(min_length=1)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    image_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    anchors: list[Anchor] = Field(default_factory=list)
    targets: list[RecordedTarget] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_records(self) -> MapSurvey:
        if self.region not in REGIONS:
            raise ValueError("Unknown region")
        if len({anchor.id for anchor in self.anchors}) != len(self.anchors):
            raise ValueError("Duplicate anchor ID")
        if len({target.id for target in self.targets}) != len(self.targets):
            raise ValueError("Duplicate target ID")
        for anchor in self.anchors:
            world_xz(anchor.position)
            if not all(0 <= value <= 1 for value in anchor.image):
                raise ValueError("Anchor pixels must be normalized to the full map image")
        for target in self.targets:
            definition = TARGETS.get(target.id)
            if not definition or definition["region"] != self.region:
                raise ValueError(f"Unknown target for this region: {target.id}")
            minimum = 3 if definition["kind"] == "area" else 1
            if minimum == 1 and len(target.positions) != 1:
                raise ValueError(f"Invalid geometry for {target.id}")
            for position in target.positions:
                world_xz(position)
            if minimum == 3 and len(target.positions) >= 3 and len(hull([world_xz(pos) for pos in target.positions])) < 3:
                raise ValueError("An area requires a non-collinear boundary")
            if target.floor_y and not (
                all(isfinite(value) for value in target.floor_y)
                and target.floor_y[0] <= target.floor_y[1]
            ):
                raise ValueError("Invalid floor heights")
        return self


def world_xz(position: Vec3) -> XY:
    if not all(isfinite(value) for value in (position.x, position.y, position.z)):
        raise ValueError("World coordinates must be finite")
    return position.x, position.z


def cross(a: XY, b: XY, point: XY) -> float:
    return (b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (point[0] - a[0])


def hull(points: list[XY]) -> list[XY]:
    unique = sorted(set(points))
    if len(unique) < 3:
        return unique

    def half(ordered):
        result = []
        for point in ordered:
            while len(result) >= 2 and cross(result[-2], result[-1], point) <= 0:
                result.pop()
            result.append(point)
        return result

    return half(unique)[:-1] + half(reversed(unique))[:-1]


class Calibration:
    def __init__(self, survey: MapSurvey):
        fit = [anchor for anchor in survey.anchors if anchor.role == "fit"]
        check = [anchor for anchor in survey.anchors if anchor.role == "check"]
        if len(fit) < 6 or len(check) < 3:
            raise ValueError("At least six fit anchors and three independent check anchors are required")
        coordinates = [world_xz(anchor.position) for anchor in survey.anchors]
        if len(set(coordinates)) != len(coordinates) or len({anchor.image for anchor in survey.anchors}) != len(coordinates):
            raise ValueError("Calibration and check anchors must be distinct")
        self.bounds = hull([world_xz(anchor.position) for anchor in fit])
        self.center = tuple(sum(axis) / len(fit) for axis in zip(*(world_xz(anchor.position) for anchor in fit)))
        centered = [(anchor.position.x - self.center[0], anchor.position.z - self.center[1]) for anchor in fit]
        xx = sum(x * x for x, z in centered)
        zz = sum(z * z for x, z in centered)
        xz = sum(x * z for x, z in centered)
        determinant = xx * zz - xz * xz
        if determinant <= 0 or determinant / (xx + zz) ** 2 < 0.001:
            raise ValueError("Spread calibration anchors across the map")
        self.coefficients = []
        for axis in range(2):
            origin = sum(anchor.image[axis] for anchor in fit) / len(fit)
            x_to_image = sum(x * (anchor.image[axis] - origin) for (x, z), anchor in zip(centered, fit))
            z_to_image = sum(z * (anchor.image[axis] - origin) for (x, z), anchor in zip(centered, fit))
            self.coefficients.append(
                ((x_to_image * zz - z_to_image * xz) / determinant,
                 (z_to_image * xx - x_to_image * xz) / determinant, origin)
            )
        image_fit = hull([anchor.image for anchor in fit])
        if len(image_fit) < 3 or sum(cross(image_fit[0], a, b) for a, b in zip(image_fit[1:], image_fit[2:])) < 0.02:
            raise ValueError("Spread the reference pixels across the map")
        if any(not self.contains(anchor.position) for anchor in check):
            raise ValueError("Check anchors must be inside the calibration area")
        errors = []
        for anchor in survey.anchors:
            u, v = self.project(anchor.position)
            errors.append(hypot(u - anchor.image[0], (v - anchor.image[1]) * survey.height / survey.width))
        self.max_error = max(errors)
        if self.max_error > 0.02:
            raise ValueError(f"Maximum calibration error is {self.max_error:.1%} of image width (limit 2%)")

    def contains(self, position: Vec3) -> bool:
        point = world_xz(position)
        return all(cross(a, b, point) >= -1e-8 for a, b in zip(self.bounds, self.bounds[1:] + self.bounds[:1]))

    def project(self, position: Vec3) -> XY:
        x, z = world_xz(position)
        return tuple(a * (x - self.center[0]) + b * (z - self.center[1]) + c for a, b, c in self.coefficients)

    def marker(self, position: Vec3) -> XY | None:
        if not self.contains(position):
            return None
        u, v = self.project(position)
        return (u, v) if 0 <= u <= 1 and 0 <= v <= 1 else None


def current_region(frame: TelemetryFrame | None) -> str | None:
    if not frame or not frame.pose or not frame.pose.position or frame.pose.coord_system != PLUGIN_COORD_SYSTEM:
        return None
    extensions = frame.extensions or {}
    scene = extensions.get("unity_scene")
    if extensions.get("bridge_status") not in ("in-game", "partial"):
        return None
    return next((id for id, region in REGIONS.items() if scene in region["scenes"]), None)


def map_paths(directory: Path, region: str) -> tuple[Path, Path]:
    return directory / f"{region}.json", directory / f"{region}.png"


def image_size(path: Path) -> tuple[int, int]:
    with path.open("rb") as stream:
        header = stream.read(24)
    if len(header) != 24 or header[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError("Use a PNG map image")
    return struct.unpack(">II", header[16:24])


def load_calibrated_map(directory: Path, region: str) -> tuple[MapSurvey, Calibration]:
    survey_path, image_path = map_paths(directory, region)
    survey_stamp = survey_path.stat()
    image_stamp = image_path.stat()
    return _load_calibrated_map(
        directory, region, survey_stamp.st_mtime_ns, survey_stamp.st_size,
        image_stamp.st_mtime_ns, image_stamp.st_size,
    )


@lru_cache(maxsize=16)
def _load_calibrated_map(
    directory: Path, region: str, survey_mtime: int, survey_size: int, image_mtime: int, image_bytes: int,
) -> tuple[MapSurvey, Calibration]:
    survey_path, image_path = map_paths(directory, region)
    survey = MapSurvey.model_validate_json(survey_path.read_text(encoding="utf-8"))
    if survey.region != region or image_size(image_path) != (survey.width, survey.height):
        raise ValueError("Map dimensions or region do not match survey")
    with image_path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != survey.image_sha256:
            raise ValueError("Map image has changed since registration")
    return survey, Calibration(survey)


def player_map(
    frame: TelemetryFrame | None, directory: Path, *, allow_extrapolation: bool = False,
    map_region: str | None = None,
) -> dict:
    active_region = current_region(frame)
    if active_region is None:
        return {"status": "unconfirmed_region"}
    region = map_region or active_region
    if region != active_region and not (region == "conservatory" and active_region in OVERWORLD_REGIONS):
        return {"status": "survey_pending", "region": REGIONS[active_region]["name"]}
    result = {"status": "survey_pending", "region": REGIONS[active_region]["name"]}
    try:
        survey, calibration = load_calibrated_map(directory, region)
    except (OSError, ValueError):
        return result
    marker = calibration.marker(frame.pose.position)
    extrapolated = marker is None
    if marker is None and allow_extrapolation:
        u, v = calibration.project(frame.pose.position)
        if 0 <= u <= 1 and 0 <= v <= 1:
            marker = (u, v)
    if marker is None:
        return {**result, "status": "outside_survey"}
    return {
        "status": "ready",
        "region": REGIONS[active_region]["name"],
        "map_region": region,
        "image": f"/sr2/maps/{region}?revision={survey.image_sha256}",
        "width": survey.width,
        "height": survey.height,
        "player": marker,
        "extrapolated": extrapolated,
        "targets": [],
        "links": [],
    }


def direction_map(frame: TelemetryFrame, targets: list[dict] | None = None) -> dict:
    """A world-coordinate compass view, explicitly separate from a terrain image."""
    player = frame.pose.position
    rows = targets or []
    radius = max([60.0] + [hypot(row["position"].x - player.x, row["position"].z - player.z) * 1.2 for row in rows])
    markers = []
    for row in rows:
        point = row["position"]
        u = 0.5 + (point.x - player.x) / (radius * 2)
        v = 0.5 - (point.z - player.z) / (radius * 2)
        if row.get("kind") == "area":
            size = 20 / (radius * 2)
            points = [(u + size * cos(angle), v + size * sin(angle)) for angle in (i * pi / 6 for i in range(12))]
        else:
            points = [(u, v)]
        markers.append({"id": row["id"], "label": row["label"], "kind": row.get("kind", "point"), "points": points})
    region = current_region(frame)
    return {
        "status": "ready", "kind": "compass", "region": REGIONS[region]["name"],
        "display_region": REGIONS[region]["name"] + " · 方位示意（非地形图）",
        "image": None, "width": 500, "height": 500, "player": [0.5, 0.5],
        "targets": markers, "links": [], "radius": round(radius),
        "note": "上方为世界 +Z；直线方向不表示可走路线，地形底图尚未校准。",
    }


def guide_map(target_ids: list[str], level: str, frame: TelemetryFrame | None, directory: Path) -> dict | None:
    if level == "direction" or not target_ids:
        return None
    result = {"status": "unconfirmed_region"}
    region = current_region(frame)
    eligible = [TARGETS[id] for id in target_ids if id in TARGETS and TARGETS[id]["region"] == region]
    if not eligible:
        if region:
            result["status"] = "other_region"
        return result
    result = {"status": "survey_pending", "region": REGIONS[region]["name"]}
    try:
        survey, calibration = load_calibrated_map(directory, region)
    except (OSError, ValueError):
        return result

    player = frame.pose.position
    player_marker = calibration.marker(player)
    if player_marker is None:
        return {**result, "status": "outside_survey"}

    recordings = {target.id: target for target in survey.targets}
    markers = []
    for definition in eligible:
        if definition["kind"] == "point" and level != "walkthrough":
            continue
        target = recordings.get(definition["id"])
        if not target or (target.floor_y and not target.floor_y[0] <= player.y <= target.floor_y[1]):
            continue
        if definition["kind"] == "area" and len(target.positions) < 3:
            continue
        points = [calibration.marker(position) for position in target.positions]
        if None in points:
            continue
        if definition["kind"] == "area":
            points = hull(points)
        marker = {"id": target.id, "label": definition["name"], "kind": definition["kind"], "points": points}
        if definition["kind"] == "point":
            position = target.positions[0]
            marker["height_delta"] = round(position.y - player.y, 1)
            if frame.pose.heading_yaw_deg is not None and (position.x, position.z) != (player.x, player.z):
                bearing = compute_relative_bearing_deg(player, frame.pose.heading_yaw_deg, position, frame.pose.coord_system)
                marker["direction"] = bearing_to_direction_label(bearing)
        markers.append(marker)
    visible_ids = {marker["id"] for marker in markers}
    links = [[target["trigger"], target["id"]] for target in eligible
             if target.get("trigger") in visible_ids and target["id"] in visible_ids]
    return {
        "status": "ready" if markers else "target_pending",
        "region": REGIONS[region]["name"],
        "image": f"/sr2/maps/{region}?revision={survey.image_sha256}",
        "width": survey.width,
        "height": survey.height,
        "player": player_marker,
        "targets": markers,
        "links": links,
    }
