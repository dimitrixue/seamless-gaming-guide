"""Nearby SR2 pods from map references and explicit local player progress."""
from __future__ import annotations

import json
from math import cos, degrees, hypot, isfinite, log, pi, radians, sin, tan
from pathlib import Path
import sqlite3

from core.models import TelemetryFrame, Vec3, compute_relative_bearing_deg
from core.poi_matcher import bearing_to_direction_label
from games.slime_rancher2.map_data import RUNTIME, current_region, load_calibrated_map, player_map

PODS = json.loads(Path(__file__).with_name("treasure_pods.json").read_text(encoding="utf-8"))
REGISTRATION = json.loads(Path(__file__).with_name("pod_registration.json").read_text(encoding="utf-8"))
POD_IDS = {pod["id"] for pod in PODS}
PROGRESS_PATH = RUNTIME.parent / "sr2-pod-progress.sqlite3"
LEVELS = {"direction", "approach", "walkthrough"}


def profile_name(value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= 64 or any(ord(character) < 32 for character in value):
        raise ValueError("Profile must contain 1 to 64 printable characters")
    return value


class PodProgress:
    def __init__(self, path: Path):
        self.path = path

    def connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=2)
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS progress ("
                "profile TEXT NOT NULL, pod_id TEXT NOT NULL, opened INTEGER NOT NULL CHECK(opened IN (0, 1)), "
                "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(profile, pod_id))"
            )
            connection.commit()
        except Exception:
            connection.close()
            raise
        return connection

    def read(self, profile: str) -> dict[str, str]:
        connection = self.connect()
        try:
            rows = connection.execute("SELECT pod_id, opened FROM progress WHERE profile = ?", (profile,)).fetchall()
            return {pod_id: "opened" if opened else "unopened" for pod_id, opened in rows}
        finally:
            connection.close()

    def set(self, profile: str, pod_id: str, opened: bool) -> None:
        if pod_id not in POD_IDS or type(opened) is not bool:
            raise ValueError("Unknown pod or invalid opened flag")
        profile = profile_name(profile)
        connection = self.connect()
        try:
            with connection:
                connection.execute(
                    "INSERT INTO progress(profile, pod_id, opened) VALUES (?, ?, ?) "
                    "ON CONFLICT(profile, pod_id) DO UPDATE SET opened=excluded.opened, updated_at=CURRENT_TIMESTAMP",
                    (profile, pod_id, int(opened)),
                )
        finally:
            connection.close()


def web_position(lat: float, lon: float) -> tuple[float, float]:
    return lon, degrees(log(tan(pi / 4 + radians(lat) / 2)))


def reference_transform(survey):
    if (survey.image_sha256, survey.width, survey.height) != (
        REGISTRATION["base_image_sha256"], REGISTRATION["width"], REGISTRATION["height"]
    ):
        raise ValueError("The pod reference requires registration to this map image")
    fit = [row for row in REGISTRATION["landmarks"] if row[4] == "fit"]
    coefficients = []
    for axis in range(2):
        source = [web_position(row[0], row[1])[axis] for row in fit]
        pixels = [row[axis + 2] for row in fit]
        center = sum(source) / len(source)
        origin = sum(pixels) / len(pixels)
        slope = sum((x - center) * (y - origin) for x, y in zip(source, pixels)) / sum(
            (x - center) ** 2 for x in source
        )
        coefficients.append((slope, origin - slope * center))
    for lat, lon, x, y, _role in REGISTRATION["landmarks"]:
        a, b = web_position(lat, lon)
        error = hypot(coefficients[0][0] * a + coefficients[0][1] - x,
                      coefficients[1][0] * b + coefficients[1][1] - y)
        if error > 5:
            raise ValueError("The pod reference failed landmark validation")
    return coefficients


def candidate_position(pod: dict, survey, calibration, reference) -> tuple[float, float]:
    a, b = web_position(*pod["source_latlon"])
    u = (reference[0][0] * a + reference[0][1]) / survey.width
    v = (reference[1][0] * b + reference[1][1]) / survey.height
    aa, ab, ac = calibration.coefficients[0]
    ba, bb, bc = calibration.coefficients[1]
    determinant = aa * bb - ab * ba
    dx = ((u - ac) * bb - ab * (v - bc)) / determinant
    dz = (aa * (v - bc) - (u - ac) * ba) / determinant
    if not all(isfinite(value) for value in (dx, dz)):
        raise ValueError("Invalid projected pod position")
    return dx + calibration.center[0], dz + calibration.center[1]


def nearby_pods(
    frame: TelemetryFrame | None, maps_dir: Path, progress: PodProgress,
    profile: str, level: str = "direction", selected: str | None = None, include_opened: bool = False,
) -> dict:
    if level not in LEVELS or (selected is not None and selected not in POD_IDS):
        raise ValueError("Unknown pod or hint level")
    profile = profile_name(profile)
    data = player_map(frame, maps_dir, allow_extrapolation=True)
    response = {"status": data["status"], "profile": profile, "results": [], "map": None}
    if data["status"] != "ready":
        return response
    # current_region has already validated the frame's coordinate convention.
    region = current_region(frame)
    candidates = [pod for pod in PODS if pod["region"] == region]
    if not candidates:
        response["status"] = "region_unavailable"
        return response
    survey, calibration = load_calibrated_map(maps_dir, region)
    try:
        reference = reference_transform(survey)
    except ValueError:
        response["status"] = "reference_pending"
        return response
    states = progress.read(profile)
    player = frame.pose.position
    ranked = []
    for pod in candidates:
        state = states.get(pod["id"], "unknown")
        if state == "opened" and not include_opened:
            continue
        if selected and pod["id"] != selected:
            continue
        x, z = candidate_position(pod, survey, calibration, reference)
        distance = hypot(x - player.x, z - player.z)
        target = Vec3(x=x, y=player.y, z=z)  # Horizontal bearing only; the pod's height is unknown.
        direction = None
        bearing = None
        if frame.capabilities.heading and frame.pose.heading_yaw_deg is not None and distance > 1:
            bearing = compute_relative_bearing_deg(player, frame.pose.heading_yaw_deg, target, frame.pose.coord_system)
            direction = bearing_to_direction_label(bearing)
        ranked.append((distance, pod, state, target, direction, bearing))
    ranked.sort(key=lambda row: (row[0], row[1]["id"]))
    map_targets = []
    for distance, pod, state, target, direction, bearing in ranked[:3]:
        inside = calibration.contains(target)
        item = {
            "id": pod["id"], "name": pod["name"], "progress": state,
            "distance": int(round(distance / 5) * 5),
            "distance_note": "平面距离约值，单位与游戏世界坐标一致",
            "direction": direction, "message": pod["hints"][level],
            # L1/L2 keep only the same eight directional sectors as the text hint.
            "bearing_deg": (round(bearing, 1) if level == "walkthrough" else
                            ((round(bearing / 45) * 45 + 180) % 360) - 180) if bearing is not None else None,
            "bearing_precision": "precise" if level == "walkthrough" else "sector",
            "verification": pod["verification"], "outside_calibration": not inside or data["extrapolated"],
        }
        if level == "walkthrough":
            item["reward"] = pod["reward"]
            item["sources"] = pod["sources"]
        response["results"].append(item)
        if level == "direction":
            continue
        if level == "approach":
            points = [
                calibration.project(Vec3(x=target.x + 30 * cos(angle), y=player.y, z=target.z + 30 * sin(angle)))
                for angle in (i * pi / 6 for i in range(12))
            ]
            kind = "area"
        else:
            points = [calibration.project(target)]
            kind = "point"
        if all(0 <= u <= 1 and 0 <= v <= 1 for u, v in points):
            map_targets.append({"id": pod["id"], "label": pod["name"], "kind": kind, "points": points})
    response["status"] = "ready" if response["results"] else "all_opened"
    if level != "direction" and map_targets:
        response["map"] = {**data, "targets": map_targets}
    return response
