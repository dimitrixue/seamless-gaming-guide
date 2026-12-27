"""Generate the optional highest-tier views from the canonical nine-route pack."""
from __future__ import annotations
import argparse
import json
from pathlib import Path

KNOWLEDGE = Path(__file__).resolve().parents[1] / "knowledge"

def derived_documents(document: dict) -> dict[str, dict]:
    routes = {r["route_id"]: r for r in document["routes"]}
    common = {"schema_version": document["schema_version"], "generated_from": "curated_evasion_routes.json"}
    return {
        "highest_hideout_alta_tunnel.json": {**common, "routes": [routes["underground_garage"]]},
        "highest_hideout_carson_metro.json": {**common, "routes": [routes["strawberry_light_rail"]]},
        "verified_gaode_evasion_routes.json": {
            **common,
            "description": "Derived highest-priority subset only; use the canonical nine-route pack for city-wide selection.",
            "routes": [r for r in document["routes"] if r["priority_tier"] == "highest"],
        },
    }

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    doc = json.loads((KNOWLEDGE / "curated_evasion_routes.json").read_text(encoding="utf-8"))
    for name, expected in derived_documents(doc).items():
        path = KNOWLEDGE / name
        if args.check:
            if json.loads(path.read_text(encoding="utf-8")) != expected:
                print(f"Drift: {name}")
                return 1
        else:
            path.write_text(json.dumps(expected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
