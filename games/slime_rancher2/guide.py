"""SR2 equipment, resource and goal lookup using the local guide catalog."""
import json
from pathlib import Path

CATALOG = json.loads(Path(__file__).with_name("guide.json").read_text(encoding="utf-8"))


def item_key(value: str | None) -> str:
    return "".join(character for character in (value or "").casefold() if character.isalnum())


def search(query: str, intent: str, level: str, slots: list[dict] | None, entry_id: str | None = None) -> list[dict]:
    query_key = item_key(query)
    if not query_key:
        return []
    results = []
    for entry in CATALOG:
        if intent not in ("any", entry["type"]) or (entry_id and entry["id"] != entry_id):
            continue
        if not any(item_key(alias) in query_key for alias in (entry["name"], *entry["aliases"])):
            continue
        materials = []
        if level != "direction":
            for item in entry.get("materials", []):
                current = None
                kind = item.get("kind", "resource")
                if slots is not None and kind == "resource":
                    keys = {item_key(name) for name in item["ids"]}
                    current = sum(
                        slot["count"] for slot in slots
                        if item_key((slot.get("itemId") or "").rsplit(".", 1)[-1]) in keys
                    )
                materials.append({
                    "name": item["name"], "required": item.get("required"), "in_vacpack": current, "kind": kind,
                })
        results.append({
            "id": entry["id"],
            "name": entry["name"],
            "message": entry["hints"][level],
            "verification": entry["verification"],
            "materials": materials,
            "inventory_note": "背包数量未包含精炼厂库存。" if materials and entry["type"] == "recipe" else None,
            "sources": entry.get("sources", []) if level == "walkthrough" else [],
        })
    return results
