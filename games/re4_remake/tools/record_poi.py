from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from core.poi_matcher import PoiEntry
from games.re4_remake.adapter import Re4RemakeAdapter


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SOURCE = Path(r"E:\RE\RE4\reframework\data\telemetry_state.json")
DEFAULT_POIS_DRAFT = REPO_ROOT / "games" / "re4_remake" / "knowledge" / "pois_draft.json"
DEFAULT_FIXTURES_DIR = REPO_ROOT / "games" / "re4_remake" / "fixtures"


def _load_current_frame(source: Path, server: str | None) -> dict[str, Any]:
    if server:
        url = server.rstrip("/") + "/api/v1/state/re4_remake"
        with urlopen(url, timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8"))
    adapter = Re4RemakeAdapter(source_path=source)
    raw = adapter.read_raw()
    if raw is None:
        raise FileNotFoundError(f"Telemetry source not found: {source}")
    return adapter.transform(raw).model_dump(mode="json")


def record_poi(
    frame: dict[str, Any],
    name: str,
    category: str,
    radius: float,
    output_path: Path,
    poi_id: str | None = None,
    summary: str | None = None,
) -> PoiEntry:
    pose = frame.get("pose") or {}
    pos = pose.get("position")
    if not isinstance(pos, dict):
        raise ValueError("Current telemetry frame has no valid pose.position")
    region = frame.get("region") or {}
    zone_id = region.get("zone_id")
    if zone_id is None:
        raise ValueError("Current telemetry frame has no region.zone_id")

    existing: list[dict[str, Any]] = []
    if output_path.is_file():
        with output_path.open("r", encoding="utf-8") as handle:
            existing = json.load(handle)

    resolved_id = poi_id or f"poi_draft_{zone_id}_{len(existing) + 1:03d}"
    entry = PoiEntry(
        poi_id=resolved_id,
        name=name,
        category=category,
        chapter=region.get("chapter") if isinstance(region.get("chapter"), int) else None,
        zone_id=int(zone_id) if str(zone_id).isdigit() else str(zone_id),
        position={
            "x": round(float(pos["x"]), 3),
            "y": round(float(pos["y"]), 3),
            "z": round(float(pos["z"]), 3),
        },
        trigger_radius=radius,
        summary=summary,
    )
    existing.append(entry.model_dump(mode="json"))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as handle:
        json.dump(existing, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return entry


def save_snapshot(frame: dict[str, Any], label: str, fixtures_dir: Path) -> Path:
    fixtures_dir.mkdir(parents=True, exist_ok=True)
    safe_label = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in label)
    out = fixtures_dir / f"{safe_label}.json"
    with out.open("w", encoding="utf-8") as handle:
        json.dump(frame, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Record RE4 in-game POI coordinate or telemetry snapshot")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="Path to telemetry_state.json")
    parser.add_argument("--server", default=None, help="Optional unified server URL (instead of --source)")
    parser.add_argument("--poi-name", default=None, help="Append current position as a POI with this name")
    parser.add_argument("--poi-id", default=None, help="Optional explicit poi_id")
    parser.add_argument("--category", default="landmark", help="POI category (puzzle/weapon/save_point/treasure/...)")
    parser.add_argument("--radius", type=float, default=6.0, help="Trigger radius in meters")
    parser.add_argument("--summary", default=None, help="Optional short description")
    parser.add_argument("--draft-file", type=Path, default=DEFAULT_POIS_DRAFT, help="Output POI draft JSON file")
    parser.add_argument("--snapshot", default=None, help="Save current standard TelemetryFrame under fixtures/<label>.json")
    args = parser.parse_args()

    if not args.poi_name and not args.snapshot:
        parser.error("Provide at least one of --poi-name or --snapshot")

    frame = _load_current_frame(args.source, args.server)
    if args.poi_name:
        entry = record_poi(
            frame=frame,
            name=args.poi_name,
            category=args.category,
            radius=args.radius,
            output_path=args.draft_file,
            poi_id=args.poi_id,
            summary=args.summary,
        )
        print(f"Recorded POI -> {args.draft_file}: {entry.model_dump_json()}")
    if args.snapshot:
        snap_path = save_snapshot(frame, args.snapshot, DEFAULT_FIXTURES_DIR)
        print(f"Saved snapshot -> {snap_path}")


if __name__ == "__main__":
    main()
