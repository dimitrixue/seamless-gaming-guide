"""Build the six Story Mode POI sets from the attributed native coordinate table."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re


SETS = (
    ("spaceship", "spaceship_part", "飞船零件", 50, 3),
    ("letterScraps", "letter_scrap", "信件碎片", 50, 1),
    ("usj", "stunt_jump", "特技跳跃", 50, 1),
    ("bridge", "under_bridge", "穿桥挑战", 50, 1),
    ("nuclearWaste", "nuclear_waste", "核废料", 30, 4),
    ("epsilonTract", "epsilon_tract", "埃普西隆文献", 10, 6),
)
NUMBER = r"(-?(?:\d+(?:\.\d*)?|\.\d+))[fF]?"
TRIPLE = re.compile(rf"\{{\s*{NUMBER},\s*{NUMBER},\s*{NUMBER}\s*\}}")


def build_pois(source: str) -> list[dict]:
    source = re.sub(r"//[^\n]*", "", source)
    pois = []
    for table, kind, label, count, chapter in SETS:
        block = re.search(rf"\b{table}\s*\[\w+\]\[3\]\s*=\s*\{{(.*?)\}}\s*;", source, re.S)
        rows = TRIPLE.findall(block[1]) if block else []
        if len(rows) != count:
            raise ValueError(f"{table}: expected {count} world positions, found {len(rows)}")
        for index, row in enumerate(rows, 1):
            pos = dict(zip(("x", "y", "z"), map(float, row)))
            if not any(pos.values()):
                raise ValueError(f"{table}: world origin placeholder at record {index}")
            pois.append({
                "poi_id": f"{kind}_{index:02d}", "name": f"{label} {index:02d}",
                "category": kind, "zone_id": "world", "across_zones": True, "chapter": chapter, "position": pos,
            })
    # Keep hand-authored location notes in the pack. Reject a changed slot order.
    published = Path(__file__).resolve().parents[1] / "knowledge" / "pois.json"
    entries = {item["poi_id"]: item for item in json.loads(published.read_text(encoding="utf-8"))}
    for poi in pois:
        previous = entries.get(poi["poi_id"], {})
        if previous.get("summary"):
            if previous["position"] != poi["position"]:
                raise ValueError(f"{poi['poi_id']}: verify location note before changing coordinates")
            poi.update({k: previous[k] for k in ("summary", "guide_numbers") if k in previous})
    return pois


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("coords", type=Path, help="Upstream src/collectibles/coords.h at the pinned revision")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "knowledge" / "pois.json")
    args = parser.parse_args()
    pois = build_pois(args.coords.read_text(encoding="utf-8-sig"))
    args.out.write_text(json.dumps(pois, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
