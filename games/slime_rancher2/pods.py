"""Nearby SR2 pods from map references and explicit local player progress."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from math import cos, degrees, hypot, isfinite, log, pi, radians, sin, tan
from pathlib import Path
import sqlite3

from core.models import TelemetryFrame, Vec3, compute_relative_bearing_deg
from core.poi_matcher import bearing_to_direction_label
from games.slime_rancher2.map_data import OVERWORLD_REGIONS, RUNTIME, current_region, direction_map, load_calibrated_map, player_map

PODS = json.loads(Path(__file__).with_name("treasure_pods.json").read_text(encoding="utf-8"))
REGISTRATION = json.loads(Path(__file__).with_name("pod_registration.json").read_text(encoding="utf-8"))
POD_IDS = {pod["id"] for pod in PODS}
PROGRESS_PATH = RUNTIME.parent / "sr2-pod-progress.sqlite3"
LEVELS = {"direction", "approach", "walkthrough"}


def active_profile(frame, fallback: str) -> str:
    key = (frame.extensions or {}).get("save_key") if frame else None
    return "game:" + key if key else profile_name(fallback)


def live_pod_records(frame) -> list[dict] | None:
    if not frame or not getattr(frame.capabilities, "treasure_pods", False):
        return None
    data = (frame.extensions or {}).get("treasure_pods")
    if not isinstance(data, dict) or not (frame.extensions or {}).get("save_key"):
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(data["captured_at"])).total_seconds()
        return data["items"] if -2 <= age <= 5 else None
    except (KeyError, TypeError, ValueError):
        return None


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
            connection.execute(
                "CREATE TABLE IF NOT EXISTS pod_bindings (profile TEXT NOT NULL, "
                "catalog_id TEXT NOT NULL, game_id TEXT NOT NULL, "
                "PRIMARY KEY(profile, catalog_id), UNIQUE(profile, game_id))"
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

    def clear(self, profile: str, pod_id: str) -> None:
        if pod_id not in POD_IDS:
            raise ValueError("Unknown pod")
        connection = self.connect()
        try:
            with connection:
                connection.execute("DELETE FROM progress WHERE profile=? AND pod_id=?", (profile_name(profile), pod_id))
        finally:
            connection.close()

    def bindings(self, profile: str) -> dict[str, str]:
        connection = self.connect()
        try:
            return dict(connection.execute("SELECT catalog_id, game_id FROM pod_bindings WHERE profile=?", (profile,)))
        finally:
            connection.close()

    def bind(self, profile: str, pod_id: str, game_id: str) -> None:
        connection = self.connect()
        try:
            with connection:
                connection.execute("INSERT OR IGNORE INTO pod_bindings VALUES (?, ?, ?)", (profile, pod_id, game_id))
        finally:
            connection.close()


def match_game_pods(candidates, records, positions, progress, profile):
    """Require unique blueprint identity AND a nearby map reference before binding.

    After binding, the game's persistent ID works even when its object unloads.
    Missing records are unknown; no state is inferred from proximity or rewards owned.
    """
    bindings = progress.bindings(profile)
    rows = {row["game_id"]: row for row in records}
    proposed = {}
    for pod in candidates:
        known_id = pod.get("game_id")
        if known_id in rows:
            # IDs verified against the installed game, not the community map's IDs.
            proposed[pod["id"]] = known_id
            continue
        if pod["id"] in bindings:
            continue
        x, z = positions[pod["id"]]
        names = pod.get("blueprint_names", [])
        matches = []
        for row in records:
            name = re.sub(r"[^a-z0-9]", "", (row.get("blueprint") or "").lower())
            location = row.get("position")
            if name in names and location and hypot(location["x"] - x, location["z"] - z) <= 50:
                matches.append(row["game_id"])
        if len(matches) == 1 and matches[0] not in bindings.values():
            proposed[pod["id"]] = matches[0]
    for pod_id, game_id in proposed.items():
        if list(proposed.values()).count(game_id) == 1:
            progress.bind(profile, pod_id, game_id)
    bindings = progress.bindings(profile)
    return {pod_id: ("opened" if rows[game_id]["opened"] else "unopened")
            for pod_id, game_id in bindings.items() if game_id in rows}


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
    exact = pod.get("world_position")
    if (survey.image_sha256 == REGISTRATION["base_image_sha256"] and isinstance(exact, dict)
            and all(type(exact.get(axis)) in (int, float) and isfinite(exact[axis]) for axis in ("x", "y", "z"))):
        return exact["x"], exact["z"]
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
    profile = active_profile(frame, profile)
    region = current_region(frame)
    if region in OVERWORLD_REGIONS - {"conservatory", "rainbow-fields"}:
        return native_nearby_pods(frame, progress, profile, level, selected, include_opened)
    data = player_map(frame, maps_dir, allow_extrapolation=True, map_region="conservatory")
    response = {"status": data["status"], "profile": profile, "results": [], "map": None,
                "sync": {"status": "unavailable", "matched": 0, "automatic_profile": profile.startswith("game:")}}
    if data["status"] != "ready":
        return response
    if region not in OVERWORLD_REGIONS:
        response["status"] = "region_unavailable"
        return response
    candidates = [pod for pod in PODS if pod["region"] in {"conservatory", "rainbow-fields"}]
    survey, calibration = load_calibrated_map(maps_dir, "conservatory")
    try:
        reference = reference_transform(survey)
    except ValueError:
        response["status"] = "reference_pending"
        return response
    states = progress.read(profile)
    positions = {pod["id"]: candidate_position(pod, survey, calibration, reference) for pod in candidates}
    records = live_pod_records(frame)
    automatic = match_game_pods(candidates, records, positions, progress, profile) if records is not None else {}
    response["sync"].update(status=("ready" if len(automatic) == len(candidates) else "mapping_pending")
                            if records is not None else "unavailable", matched=len(automatic))
    player = frame.pose.position
    ranked = []
    for pod in candidates:
        state = states.get(pod["id"], automatic.get(pod["id"], "unknown"))
        state_source = "manual" if pod["id"] in states else "game" if pod["id"] in automatic else "unknown"
        if state == "opened" and not include_opened:
            continue
        if selected and pod["id"] != selected:
            continue
        x, z = positions[pod["id"]]
        distance = hypot(x - player.x, z - player.z)
        exact = pod.get("world_position")
        target = Vec3(x=x, y=exact["y"] if exact else player.y, z=z)
        direction = None
        bearing = None
        if frame.capabilities.heading and frame.pose.heading_yaw_deg is not None and distance > 1:
            bearing = compute_relative_bearing_deg(player, frame.pose.heading_yaw_deg, target, frame.pose.coord_system)
            direction = bearing_to_direction_label(bearing)
        ranked.append((distance, pod, state, target, direction, bearing, state_source))
    ranked.sort(key=lambda row: (row[0], row[1]["id"]))
    map_targets = []
    for distance, pod, state, target, direction, bearing, state_source in ranked[:3]:
        inside = calibration.contains(target)
        item = {
            "id": pod["id"], "name": pod["name"], "progress": state,
            "progress_source": state_source,
            "position_source": "game" if pod.get("world_position") else "community-map",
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
            if pod.get("world_position"):
                item["height_delta"] = round(target.y - player.y, 1)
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
    if level != "direction":
        response["map"] = {**data, "targets": map_targets}
        response["map"]["display_region"] = "彩虹群岛全域"
    return response


def native_nearby_pods(frame, progress, profile, level, selected, include_opened):
    """Keep native game navigation working without a calibrated terrain image.

    Cross-island community-image transforms are not valid for Unity positions.
    Only actual game coordinates in this region may drive arrows and sorting.
    """
    region = current_region(frame)
    catalog = [pod for pod in PODS if pod["region"] == region]
    candidates = [pod for pod in catalog if pod.get("world_position") and pod.get("game_id")]
    response = {"status": "positions_pending", "profile": profile, "results": [], "map": None,
                "sync": {"status": "unavailable", "matched": 0, "automatic_profile": profile.startswith("game:")},
                "coverage": {"catalog": len(catalog), "positioned": len(candidates)},
                "map_note": "该区域的地形底图尚未校准，使用游戏真实坐标显示距离、箭头和方位示意。"}
    positions = {pod["id"]: (pod["world_position"]["x"], pod["world_position"]["z"]) for pod in candidates}
    records = live_pod_records(frame)
    automatic = match_game_pods(candidates, records, positions, progress, profile) if records is not None else {}
    manual = progress.read(profile)
    response["sync"].update(status=("ready" if len(automatic) == len(catalog) else "mapping_pending")
                            if records is not None else "unavailable", matched=len(automatic))
    player = frame.pose.position
    ranked = []
    for pod in candidates:
        state = manual.get(pod["id"], automatic.get(pod["id"], "unknown"))
        if (state == "opened" and not include_opened) or (selected and selected != pod["id"]):
            continue
        target = Vec3(**pod["world_position"])
        distance = hypot(target.x - player.x, target.z - player.z)
        bearing = None
        if frame.capabilities.heading and frame.pose.heading_yaw_deg is not None and distance > 1:
            bearing = compute_relative_bearing_deg(player, frame.pose.heading_yaw_deg, target, frame.pose.coord_system)
        ranked.append((distance, pod, state, target, bearing))
    ranked.sort(key=lambda row: (row[0], row[1]["id"]))
    markers = []
    for distance, pod, state, target, bearing in ranked[:3]:
        angle = (round(bearing, 1) if level == "walkthrough" else ((round(bearing / 45) * 45 + 180) % 360) - 180) if bearing is not None else None
        item = {
            "id": pod["id"], "name": pod["name"], "progress": state,
            "progress_source": "manual" if pod["id"] in manual else "game" if pod["id"] in automatic else "unknown",
            "position_source": "game", "distance": int(round(distance / 5) * 5),
            "direction": bearing_to_direction_label(angle) if angle is not None else None,
            "bearing_deg": angle, "bearing_precision": "precise" if level == "walkthrough" else "sector",
            "message": pod["hints"][level], "verification": pod["verification"], "outside_calibration": False,
        }
        if level == "walkthrough":
            item.update(reward=pod["reward"], sources=pod["sources"], height_delta=round(target.y - player.y, 1))
        response["results"].append(item)
        if level != "direction":
            markers.append({"id": pod["id"], "label": pod["name"], "position": target,
                            "kind": "point" if level == "walkthrough" else "area"})
    if response["results"]:
        response["status"] = "ready"
    elif len(candidates) == len(catalog) or (selected and any(pod["id"] == selected for pod in candidates)):
        response["status"] = "all_opened"
    if level != "direction":
        response["map"] = direction_map(frame, markers)
    return response
