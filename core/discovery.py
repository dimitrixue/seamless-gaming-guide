from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import time
from typing import Any

from core.models import TelemetryFrame


def _sort_key_scalar(val: Any) -> tuple[int, Any]:
    s = str(val).strip()
    if s.lstrip("-").isdigit():
        return (0, int(s))
    return (1, s)


def _normalize_unique_list(values: list[Any] | None, *, prefer_int: bool = False) -> list[Any]:
    seen: dict[str, Any] = {}
    for raw in values or []:
        if raw is None:
            continue
        s = str(raw).strip()
        if not s:
            continue
        if s not in seen:
            if prefer_int and s.lstrip("-").isdigit():
                seen[s] = int(s)
            else:
                seen[s] = raw if isinstance(raw, (int, str)) else s
    return [seen[k] for k in sorted(seen.keys(), key=_sort_key_scalar)]


def _append_unique(target: list[Any], value: Any, *, prefer_int: bool = False) -> bool:
    if value is None:
        return False
    key = str(value).strip()
    if not key:
        return False
    existing_keys = {str(x).strip() for x in target}
    if key in existing_keys:
        return False
    stored: Any = int(key) if (prefer_int and key.lstrip("-").isdigit()) else value
    target.append(stored)
    target.sort(key=_sort_key_scalar)
    return True


def _empty_game_store(game_id: str) -> dict[str, Any]:
    return {
        "game_id": game_id,
        "updated_at": None,
        "total_frames": 0,
        "objectives": {},
        "zones": {},
        "hostiles": {},
        "interactables": {},
    }


def _normalize_store(raw: dict[str, Any], game_id: str) -> dict[str, Any]:
    store = _empty_game_store(game_id)
    store["updated_at"] = raw.get("updated_at")
    store["total_frames"] = int(raw.get("total_frames") or 0)

    raw_objs = raw.get("objectives") if isinstance(raw.get("objectives"), dict) else {}
    for oid, entry in raw_objs.items():
        if not isinstance(entry, dict):
            continue
        zones_raw = entry.get("zones") if isinstance(entry.get("zones"), dict) else {}
        store["objectives"][str(oid)] = {
            "text": entry.get("text"),
            "chapters": _normalize_unique_list(entry.get("chapters"), prefer_int=True),
            "zones": {str(zk): int(zv or 0) for zk, zv in zones_raw.items() if str(zk).strip()},
            "frames": int(entry.get("frames") or 0),
            "first_seen": entry.get("first_seen"),
            "last_seen": entry.get("last_seen"),
        }

    raw_zones = raw.get("zones") if isinstance(raw.get("zones"), dict) else {}
    for zid, entry in raw_zones.items():
        if not isinstance(entry, dict):
            continue
        bbox = entry.get("bbox")
        clean_bbox = None
        if (
            isinstance(bbox, dict)
            and isinstance(bbox.get("min"), list)
            and len(bbox["min"]) == 3
            and isinstance(bbox.get("max"), list)
            and len(bbox["max"]) == 3
        ):
            clean_bbox = {
                "min": [round(float(v), 3) for v in bbox["min"]],
                "max": [round(float(v), 3) for v in bbox["max"]],
            }
        store["zones"][str(zid)] = {
            "zone_name": entry.get("zone_name"),
            "chapters": _normalize_unique_list(entry.get("chapters"), prefer_int=True),
            "objective_ids": _normalize_unique_list(entry.get("objective_ids"), prefer_int=False),
            "frames": int(entry.get("frames") or 0),
            "bbox": clean_bbox,
        }

    raw_hostiles = raw.get("hostiles") if isinstance(raw.get("hostiles"), dict) else {}
    for kname, entry in raw_hostiles.items():
        if not isinstance(entry, dict):
            continue
        zones_raw = entry.get("zones") if isinstance(entry.get("zones"), dict) else {}
        max_hp = entry.get("max_health_max")
        store["hostiles"][str(kname)] = {
            "kind_ids": _normalize_unique_list(entry.get("kind_ids"), prefer_int=True),
            "max_health_max": float(max_hp) if isinstance(max_hp, (int, float)) and not isinstance(max_hp, bool) else None,
            "chapters": _normalize_unique_list(entry.get("chapters"), prefer_int=True),
            "zones": {str(zk): int(zv or 0) for zk, zv in zones_raw.items() if str(zk).strip()},
            "objective_ids": _normalize_unique_list(entry.get("objective_ids"), prefer_int=False),
            "alive_frames": int(entry.get("alive_frames") or 0),
            "first_seen": entry.get("first_seen"),
            "last_seen": entry.get("last_seen"),
        }

    raw_inter = raw.get("interactables") if isinstance(raw.get("interactables"), dict) else {}
    for ikey, entry in raw_inter.items():
        if not isinstance(entry, dict):
            continue
        pos = entry.get("position")
        clean_pos = (
            [round(float(v), 3) for v in pos]
            if isinstance(pos, list) and len(pos) == 3
            else None
        )
        store["interactables"][str(ikey)] = {
            "id": str(entry.get("id") or ""),
            "name": entry.get("name"),
            "kind": str(entry.get("kind") or "unknown"),
            "zone_id": str(entry["zone_id"]) if entry.get("zone_id") is not None else None,
            "chapter": entry.get("chapter"),
            "position": clean_pos,
            "frames": int(entry.get("frames") or 0),
            "first_seen": entry.get("first_seen"),
            "last_seen": entry.get("last_seen"),
        }

    return store


def load_discovery(path: Path) -> dict[str, Any]:
    """Load and normalize a discovery JSON file produced by DiscoveryRecorder."""
    if not path.exists():
        raise FileNotFoundError(f"Discovery file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Discovery payload must be a JSON object: {path}")
    game_id = str(raw.get("game_id") or path.stem)
    return _normalize_store(raw, game_id)


class DiscoveryRecorder:
    """Game-agnostic live telemetry discovery recorder with atomic cross-session persistence."""

    def __init__(
        self,
        out_dir: Path,
        flush_interval_sec: float = 15.0,
        max_interactables: int = 5000,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.flush_interval_sec = float(flush_interval_sec)
        self.max_interactables = int(max_interactables)
        self._stores: dict[str, dict[str, Any]] = {}
        self._dirty: dict[str, bool] = {}
        self._last_flush_mono: dict[str, float] = {}

    def _file_for_game(self, game_id: str) -> Path:
        return self.out_dir / f"{game_id}.json"

    def _ensure_store(self, game_id: str) -> dict[str, Any]:
        if game_id in self._stores:
            return self._stores[game_id]
        path = self._file_for_game(game_id)
        if path.exists():
            try:
                store = load_discovery(path)
            except Exception:
                store = _empty_game_store(game_id)
        else:
            store = _empty_game_store(game_id)
        self._stores[game_id] = store
        self._dirty.setdefault(game_id, False)
        self._last_flush_mono.setdefault(game_id, time.monotonic())
        return store

    def record(self, frame: TelemetryFrame) -> list[str]:
        """Record observed objectives, zones, hostiles, and interactables from a frame."""
        try:
            return self._record_impl(frame)
        except Exception:
            return []

    def _record_impl(self, frame: TelemetryFrame) -> list[str]:
        gid = frame.game_id
        store = self._ensure_store(gid)
        discoveries: list[str] = []

        ts = frame.timestamp
        store["updated_at"] = ts
        store["total_frames"] = int(store.get("total_frames") or 0) + 1
        self._dirty[gid] = True

        chapter: Any = None
        zone_id: str | None = None
        zone_name: str | None = None
        if frame.region is not None:
            if frame.region.chapter is not None:
                chapter = frame.region.chapter
            if frame.region.zone_id is not None:
                z_str = str(frame.region.zone_id).strip()
                if z_str:
                    zone_id = z_str
            if frame.region.zone_name is not None:
                zn = str(frame.region.zone_name).strip()
                if zn:
                    zone_name = zn

        obj_id: str | None = None
        obj_text: str | None = None
        if frame.objective is not None:
            if frame.objective.current_id is not None:
                o_str = str(frame.objective.current_id).strip()
                if o_str:
                    obj_id = o_str
            if frame.objective.current_text is not None:
                ot = str(frame.objective.current_text).strip()
                if ot:
                    obj_text = ot

        # 1. Objectives
        if obj_id is not None:
            objs = store["objectives"]
            if obj_id not in objs:
                objs[obj_id] = {
                    "text": obj_text,
                    "chapters": [],
                    "zones": {},
                    "frames": 0,
                    "first_seen": ts,
                    "last_seen": ts,
                }
                discoveries.append(f"new objective {obj_id} '{obj_text or ''}' @zone {zone_id or '-'}")
            o_rec = objs[obj_id]
            if obj_text and not o_rec.get("text"):
                o_rec["text"] = obj_text
            _append_unique(o_rec["chapters"], chapter, prefer_int=True)
            if zone_id is not None:
                o_rec["zones"][zone_id] = int(o_rec["zones"].get(zone_id) or 0) + 1
            o_rec["frames"] = int(o_rec.get("frames") or 0) + 1
            o_rec["last_seen"] = ts

        # 2. Zones
        if zone_id is not None:
            zones = store["zones"]
            if zone_id not in zones:
                zones[zone_id] = {
                    "zone_name": zone_name,
                    "chapters": [],
                    "objective_ids": [],
                    "frames": 0,
                    "bbox": None,
                }
                discoveries.append(f"new zone {zone_id} ({zone_name or '-'}) ch={chapter if chapter is not None else '-'}")
            z_rec = zones[zone_id]
            if zone_name and not z_rec.get("zone_name"):
                z_rec["zone_name"] = zone_name
            _append_unique(z_rec["chapters"], chapter, prefer_int=True)
            _append_unique(z_rec["objective_ids"], obj_id, prefer_int=False)
            z_rec["frames"] = int(z_rec.get("frames") or 0) + 1
            if frame.pose is not None and frame.pose.position is not None:
                pos = frame.pose.position
                coords = [round(float(pos.x), 3), round(float(pos.y), 3), round(float(pos.z), 3)]
                bbox = z_rec.get("bbox")
                if not isinstance(bbox, dict):
                    z_rec["bbox"] = {"min": list(coords), "max": list(coords)}
                else:
                    bbox["min"] = [min(float(bbox["min"][i]), coords[i]) for i in range(3)]
                    bbox["max"] = [max(float(bbox["max"][i]), coords[i]) for i in range(3)]

        # 3. Hostiles
        if frame.entities is not None and frame.entities.nearby_hostiles:
            hostiles = store["hostiles"]
            for ent in frame.entities.nearby_hostiles:
                kname = str(ent.name or "").strip()
                if not kname:
                    continue
                ent_stage = getattr(ent, "stage_id", None)
                ent_zone = str(ent_stage).strip() if ent_stage is not None and str(ent_stage).strip() else zone_id
                if kname not in hostiles:
                    hostiles[kname] = {
                        "kind_ids": [],
                        "max_health_max": None,
                        "chapters": [],
                        "zones": {},
                        "objective_ids": [],
                        "alive_frames": 0,
                        "first_seen": ts,
                        "last_seen": ts,
                    }
                    discoveries.append(
                        f"new hostile {kname} (id={ent.id}, max_hp={ent.max_health}) @zone {ent_zone or '-'}"
                    )
                h_rec = hostiles[kname]
                _append_unique(h_rec["kind_ids"], ent.id, prefer_int=True)
                if (
                    isinstance(ent.max_health, (int, float))
                    and not isinstance(ent.max_health, bool)
                ):
                    prev_max = h_rec.get("max_health_max")
                    cur_hp = float(ent.max_health)
                    if prev_max is None or cur_hp > float(prev_max):
                        h_rec["max_health_max"] = cur_hp
                _append_unique(h_rec["chapters"], chapter, prefer_int=True)
                if ent_zone is not None:
                    h_rec["zones"][ent_zone] = int(h_rec["zones"].get(ent_zone) or 0) + 1
                _append_unique(h_rec["objective_ids"], obj_id, prefer_int=False)
                is_alive = ent.status != "dead" and (ent.health is None or ent.health > 0)
                if is_alive:
                    h_rec["alive_frames"] = int(h_rec.get("alive_frames") or 0) + 1
                h_rec["last_seen"] = ts

        # 4. Interactables
        if frame.entities is not None and frame.entities.nearby_interactables:
            interactables = store["interactables"]
            for ent in frame.entities.nearby_interactables:
                if ent.id is None:
                    continue
                item_id = str(ent.id).strip()
                if not item_id:
                    continue
                kind = str(ent.kind or "unknown").strip() or "unknown"
                ikey = f"{kind}:{item_id}"
                ent_stage = getattr(ent, "stage_id", None)
                ent_zone = str(ent_stage).strip() if ent_stage is not None and str(ent_stage).strip() else zone_id
                ent_name = str(ent.name).strip() if ent.name is not None and str(ent.name).strip() else None
                pos_list = (
                    [
                        round(float(ent.position.x), 3),
                        round(float(ent.position.y), 3),
                        round(float(ent.position.z), 3),
                    ]
                    if ent.position is not None
                    else None
                )
                if ikey in interactables:
                    i_rec = interactables[ikey]
                    if ent_name and not i_rec.get("name"):
                        i_rec["name"] = ent_name
                    if ent_zone and not i_rec.get("zone_id"):
                        i_rec["zone_id"] = ent_zone
                    if chapter is not None and i_rec.get("chapter") is None:
                        i_rec["chapter"] = chapter
                    if pos_list is not None and i_rec.get("position") is None:
                        i_rec["position"] = pos_list
                    i_rec["frames"] = int(i_rec.get("frames") or 0) + 1
                    i_rec["last_seen"] = ts
                elif len(interactables) < self.max_interactables:
                    interactables[ikey] = {
                        "id": item_id,
                        "name": ent_name,
                        "kind": kind,
                        "zone_id": ent_zone,
                        "chapter": chapter,
                        "position": pos_list,
                        "frames": 1,
                        "first_seen": ts,
                        "last_seen": ts,
                    }
                    discoveries.append(
                        f"new interactable {ikey} '{ent_name or ''}' @zone {ent_zone or '-'}"
                    )

        now_mono = time.monotonic()
        if discoveries or (now_mono - self._last_flush_mono.get(gid, 0.0)) >= self.flush_interval_sec:
            self.flush(game_id=gid, force=True)

        return discoveries

    def flush(self, game_id: str | None = None, force: bool = False) -> None:
        """Atomically persist one or all tracked game discovery stores."""
        targets = [game_id] if game_id is not None else list(self._stores.keys())
        self.out_dir.mkdir(parents=True, exist_ok=True)
        for gid in targets:
            if gid not in self._stores:
                continue
            if not force and not self._dirty.get(gid):
                continue
            target_path = self._file_for_game(gid)
            tmp_path = target_path.with_suffix(".json.tmp")
            payload = json.dumps(self._stores[gid], ensure_ascii=False, indent=1)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, target_path)
            self._dirty[gid] = False
            self._last_flush_mono[gid] = time.monotonic()

    def snapshot(self, game_id: str) -> dict[str, Any]:
        """Return a deep copy of discovered data for game_id (loading from disk if present)."""
        if game_id not in self._stores:
            path = self._file_for_game(game_id)
            if not path.exists():
                return {}
            self._ensure_store(game_id)
        return copy.deepcopy(self._stores[game_id])
