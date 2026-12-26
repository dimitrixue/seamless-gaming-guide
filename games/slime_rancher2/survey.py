"""Collect live waypoints and validate the image-to-world fit for an SR2 region."""
from __future__ import annotations

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import shutil
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from core.models import TelemetryFrame
from games.slime_rancher2.bridge import fresh
from games.slime_rancher2.map_data import (
    Calibration, MapSurvey, REGIONS, RUNTIME, TARGETS, current_region, image_size, map_paths,
)


def live_position(port: int, region: str) -> dict:
    url = f"http://127.0.0.1:{port}/api/v1/state/slime_rancher2"
    with build_opener(ProxyHandler({})).open(url, timeout=2) as response:
        frame = TelemetryFrame.model_validate(json.load(response))
    if not fresh(frame.timestamp) or not frame.capabilities.position or not frame.capabilities.region:
        raise ValueError("No fresh position. Enter the save and start the unified guide.")
    if current_region(frame) != region:
        raise ValueError("The live frame does not confirm this region")
    return frame.pose.position.model_dump()


def write_survey(path: Path, data: dict) -> None:
    validated = MapSurvey.model_validate(data)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(validated.model_dump_json(indent=2) + "\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=17890)
    parser.add_argument("--directory", type=Path, default=RUNTIME)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "anchor", "target", "check", "calibrate-pods"):
        command = commands.add_parser(name)
        command.add_argument("region", choices=REGIONS)
        if name == "init":
            command.add_argument("image", type=Path)
            command.add_argument("--game-version", required=True)
        if name in {"anchor", "target"}:
            command.add_argument("id")
            command.add_argument("--delay", type=float, default=4, help="Seconds to switch back to the game")
        if name == "anchor":
            command.add_argument("role", choices=("fit", "check"))
            command.add_argument("pixel", type=float, nargs=2, metavar=("X", "Y"))
            command.add_argument("--evidence", help="Optional screenshot path or landmark description")
        if name == "target":
            command.add_argument("--evidence", required=True, help="Landmark, screenshot path or route observation")
            command.add_argument("--floor-y", type=float, nargs=2, metavar=("MIN", "MAX"))
    args = parser.parse_args()
    survey_path, image_path = map_paths(args.directory, args.region)
    try:
        if args.command == "init":
            args.directory.mkdir(parents=True, exist_ok=True)
            if survey_path.exists() or image_path.exists():
                raise ValueError("A survey for this region already exists. Use another --directory for a new image.")
            width, height = image_size(args.image)
            with args.image.open("rb") as stream:
                checksum = file_digest(stream, "sha256").hexdigest()
            initial = MapSurvey(
                region=args.region, game_version=args.game_version, width=width, height=height, image_sha256=checksum,
            )
            shutil.copyfile(args.image, image_path)
            try:
                write_survey(survey_path, initial.model_dump())
            except (ValueError, OSError):
                image_path.unlink()
                raise
            print(survey_path)
            return

        survey = MapSurvey.model_validate_json(survey_path.read_text(encoding="utf-8"))
        with image_path.open("rb") as stream:
            checksum = file_digest(stream, "sha256").hexdigest()
        if survey.region != args.region or checksum != survey.image_sha256:
            raise ValueError("The map image and survey do not match")
        data = survey.model_dump(mode="json")
        if args.command == "check":
            fit = Calibration(survey)
            print(f"Maximum calibration error: {fit.max_error:.2%} of image width")
            for target in survey.targets:
                if TARGETS[target.id]["kind"] == "area" and len(target.positions) < 3:
                    print(f"{target.id}: {len(target.positions)} of 3 required boundary points")
                    continue
                projected = all(fit.marker(position) is not None for position in target.positions)
                print(f"{target.id}: {'inside calibration area' if projected else 'outside calibration area'}")
            return

        if args.command == "calibrate-pods":
            if args.region != "conservatory":
                raise ValueError("The world-map survey is registered under conservatory")
            from games.slime_rancher2.pods import PODS, reference_transform, web_position

            reference = reference_transform(survey)
            additions = []
            for pod in PODS:
                if pod["region"] not in {"conservatory", "rainbow-fields"}:
                    continue
                position = pod.get("world_position")
                if not position or any(anchor.id == "pod-" + pod["id"] for anchor in survey.anchors):
                    continue
                lat, lon = pod["source_latlon"]
                x, y = web_position(lat, lon)
                pixel = [
                    (reference[0][0] * x + reference[0][1]) / survey.width,
                    (reference[1][0] * y + reference[1][1]) / survey.height,
                ]
                additions.append({
                    "id": "pod-" + pod["id"], "position": position, "image": pixel,
                    "role": "fit", "evidence": "SR2 1.3.0 live pod model matched by reward and community map position",
                })
            if not additions:
                raise ValueError("No new game-verified pod landmarks are available")
            data["anchors"].extend(additions)
            validated = MapSurvey.model_validate(data)
            calibration = Calibration(validated)
            backup = survey_path.with_suffix(".pre-pod-calibration.json")
            if not backup.exists():
                shutil.copy2(survey_path, backup)
            write_survey(survey_path, validated.model_dump(mode="json"))
            print(f"Added {len(additions)} game-verified pod landmarks; maximum error {calibration.max_error:.2%} of image width.")
            print(f"Backup: {backup}")
            return

        if not 0 <= args.delay <= 30:
            raise ValueError("Delay must be between zero and 30 seconds")
        if args.command == "anchor":
            if any(anchor.id == args.id for anchor in survey.anchors):
                raise ValueError("This anchor is already recorded")
            u, v = args.pixel[0] / survey.width, args.pixel[1] / survey.height
            if not (0 <= u <= 1 and 0 <= v <= 1):
                raise ValueError("Anchor pixel is outside the registered image")
        if args.command == "target":
            definition = TARGETS.get(args.id)
            if not definition or definition["region"] != args.region:
                raise ValueError("Target does not belong to this map")
        time.sleep(args.delay)
        position = live_position(args.port, args.region)
        if args.command == "anchor":
            data["anchors"].append({
                "id": args.id, "position": position, "image": [u, v], "role": args.role, "evidence": args.evidence,
            })
        else:
            previous = next((item for item in data["targets"] if item["id"] == args.id), None)
            if previous and definition["kind"] == "point":
                raise ValueError("This fixed target already has a position")
            if previous:
                if args.floor_y and args.floor_y != previous["floor_y"]:
                    raise ValueError("Keep the same floor range when appending boundary points")
                previous["positions"].append(position)
                if args.evidence not in previous["evidence"].split("\n"):
                    previous["evidence"] += "\n" + args.evidence
            else:
                data["targets"].append({
                    "id": args.id, "positions": [position], "evidence": args.evidence, "floor_y": args.floor_y,
                })
        write_survey(survey_path, data)
        print(json.dumps(position))
    except (ValueError, OSError, URLError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
