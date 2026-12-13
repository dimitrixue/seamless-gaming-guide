from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.knowledge import StoryNode
from core.models import Vec3
from core.poi_matcher import PoiEntry


class SkeletonObjective(BaseModel):
    model_config = ConfigDict(extra="allow")

    objective_id: int | str
    chapter: int
    title: str = Field(min_length=1)
    preferred_zone_ids: list[str] = Field(default_factory=list)
    allowed_zone_groups: list[int] = Field(default_factory=list)
    source_ref: str = "catalog_skeleton"


class SkeletonZone(BaseModel):
    model_config = ConfigDict(extra="allow")

    zone_id: str = Field(min_length=1)
    display_name: str = Field(min_length=1)
    chapter: int | None = None
    aliases: list[str] = Field(default_factory=list)


class SkeletonPoi(BaseModel):
    model_config = ConfigDict(extra="allow")

    poi_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    category: str = "landmark"
    chapter: int | None = None
    zone_id: str | int
    position: Vec3
    trigger_radius: float = Field(default=8.0, gt=0)
    summary: str | None = None
    tags: list[str] = Field(default_factory=list)


class SkeletonCatalogItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    item_id: int | str
    name: str
    kind: str = "unknown"
    caption: str | None = None


class SkeletonCatalogEnemy(BaseModel):
    model_config = ConfigDict(extra="allow")

    kind_id: int | str
    kind_name: str


class SkeletonCatalogQuest(BaseModel):
    model_config = ConfigDict(extra="allow")

    quest_id: int | str
    enum_name: str | None = None
    complete_hint: str | None = None
    clear_hint_pos_text: str | None = None


class SkeletonInput(BaseModel):
    model_config = ConfigDict(extra="allow")

    game_id: str = Field(min_length=1, pattern=r"^[a-z0-9_\-]+$")
    zone_group_divisor: int | None = None
    objectives: list[SkeletonObjective] = Field(default_factory=list)
    zones: list[SkeletonZone] = Field(default_factory=list)
    pois: list[SkeletonPoi] = Field(default_factory=list)
    items: list[SkeletonCatalogItem] = Field(default_factory=list)
    enemies: list[SkeletonCatalogEnemy] = Field(default_factory=list)
    quests: list[SkeletonCatalogQuest] = Field(default_factory=list)


def _zone_sort_key(key: str) -> tuple[int, Any]:
    s = str(key).strip()
    if s.lstrip("-").isdigit():
        return (0, int(s))
    return (1, s)


def _coerce_zone_id_value(raw_zone_id: str | int) -> str | int:
    s = str(raw_zone_id).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def _derive_zone_groups(zone_ids: list[str], divisor: int | None) -> list[int]:
    if not divisor or divisor <= 0:
        return []
    groups: list[int] = []
    for zid in zone_ids:
        s = str(zid).strip()
        if s.lstrip("-").isdigit():
            grp = int(s) // divisor
            if grp not in groups:
                groups.append(grp)
    return groups


def build_knowledge_skeleton(
    skel_input: SkeletonInput,
    existing_pack: Any | None = None,
    *,
    dedup_radius_m: float = 6.0,
) -> dict[str, Any]:
    """Build non-destructive chapter skeletons, catalog index, and deduped zone/POI additions."""
    game_id = skel_input.game_id
    divisor = skel_input.zone_group_divisor
    if divisor is None and existing_pack is not None:
        divisor = existing_pack.config.zone_group_divisor

    # 1. Incremental zone_names (never overwrite existing manual names)
    existing_zone_names: dict[str, str] = (
        {str(k): str(v) for k, v in existing_pack.config.zone_names.items()}
        if existing_pack is not None
        else {}
    )
    new_zone_names: dict[str, str] = {}
    for z in skel_input.zones:
        zk = str(z.zone_id).strip()
        if not zk or zk in existing_zone_names or zk in new_zone_names:
            continue
        new_zone_names[zk] = z.display_name
    merged_zone_names = {
        k: v
        for k, v in sorted(
            {**existing_zone_names, **new_zone_names}.items(),
            key=lambda kv: _zone_sort_key(kv[0]),
        )
    }

    # 2. Incremental deduped POIs (never modify/remove existing manual POIs)
    existing_pois: list[PoiEntry] = list(existing_pack.pois) if existing_pack is not None else []
    accepted_pois: list[PoiEntry] = list(existing_pois)
    seen_poi_ids: set[str] = {p.poi_id for p in existing_pois}
    new_pois: list[dict[str, Any]] = []

    for sp in skel_input.pois:
        if sp.poi_id in seen_poi_ids:
            continue
        z_str = str(sp.zone_id).strip()
        duplicate = False
        for ap in accepted_pois:
            if str(ap.zone_id).strip() != z_str:
                continue
            dx = ap.position.x - sp.position.x
            dy = ap.position.y - sp.position.y
            dz = ap.position.z - sp.position.z
            if math.sqrt(dx * dx + dy * dy + dz * dz) <= dedup_radius_m:
                duplicate = True
                break
        if duplicate:
            continue
        entry = PoiEntry.model_validate(
            {
                "poi_id": sp.poi_id,
                "name": sp.name,
                "category": sp.category,
                "chapter": sp.chapter,
                "zone_id": _coerce_zone_id_value(sp.zone_id),
                "position": sp.position.model_dump(mode="json"),
                "trigger_radius": sp.trigger_radius,
                "summary": sp.summary,
                "tags": list(sp.tags),
            }
        )
        accepted_pois.append(entry)
        seen_poi_ids.add(entry.poi_id)
        new_pois.append(entry.model_dump(mode="json", exclude_none=True))

    merged_pois = [p.model_dump(mode="json", exclude_none=True) for p in accepted_pois]

    # 3. StoryNode skeletons (kept in runtime output, NEVER auto-merged into story_graph.json)
    existing_nodes = list(existing_pack.story_nodes) if existing_pack is not None else []
    bound_ch_obj = {
        (n.chapter, str(oid))
        for n in existing_nodes
        for oid in n.objective_ids
    }
    bound_obj_global = {
        str(oid)
        for n in existing_nodes
        for oid in n.objective_ids
    }

    story_nodes_skeleton: list[dict[str, Any]] = []
    seen_skel_keys: set[tuple[int, str]] = set()
    for obj in skel_input.objectives:
        oid_str = str(obj.objective_id).strip()
        key = (obj.chapter, oid_str)
        if key in seen_skel_keys or key in bound_ch_obj or oid_str in bound_obj_global:
            continue
        seen_skel_keys.add(key)

        pref_zones = [str(z).strip() for z in obj.preferred_zone_ids if str(z).strip()]
        allowed_groups = (
            list(obj.allowed_zone_groups)
            if obj.allowed_zone_groups
            else _derive_zone_groups(pref_zones, divisor)
        )
        pref_set = set(pref_zones)
        rec_pois: list[str] = []
        for p in accepted_pois:
            if p.chapter is not None and p.chapter != obj.chapter:
                continue
            if pref_set and str(p.zone_id).strip() not in pref_set:
                continue
            rec_pois.append(p.poi_id)
            if len(rec_pois) >= 4:
                break

        node_payload: dict[str, Any] = {
            "node_id": f"skel_{game_id}_ch{obj.chapter}_{oid_str}",
            "chapter": obj.chapter,
            "objective_ids": [obj.objective_id],
            "title": f"第 {obj.chapter} 章 · {obj.title}",
            "hints": {
                "direction": f"当前目标：{obj.title}（骨架待补全）。",
                "approach": "TODO",
                "walkthrough": "TODO",
            },
            "missables": [],
            "recommended_poi_ids": rec_pois,
            "source_ref": obj.source_ref,
        }
        if pref_zones:
            node_payload["preferred_zone_ids"] = pref_zones
        if allowed_groups:
            node_payload["allowed_zone_groups"] = allowed_groups
        validated = StoryNode.model_validate(node_payload)
        story_nodes_skeleton.append(validated.model_dump(mode="json", exclude_none=True))

    # 4. Build catalog_index & per-chapter statistics
    chapters_set: set[int] = set()
    for n in existing_nodes:
        chapters_set.add(int(n.chapter))
    for obj in skel_input.objectives:
        chapters_set.add(int(obj.chapter))
    for z in skel_input.zones:
        if z.chapter is not None:
            chapters_set.add(int(z.chapter))
    for p in accepted_pois:
        if p.chapter is not None:
            chapters_set.add(int(p.chapter))

    existing_nodes_by_ch: dict[int, list[dict[str, Any]]] = {}
    for n in existing_nodes:
        existing_nodes_by_ch.setdefault(int(n.chapter), []).append(
            {
                "node_id": n.node_id,
                "title": n.title,
                "objective_ids": list(n.objective_ids),
            }
        )

    skel_nodes_by_ch: dict[int, list[dict[str, Any]]] = {}
    for sn in story_nodes_skeleton:
        skel_nodes_by_ch.setdefault(int(sn["chapter"]), []).append(sn)

    zones_by_ch: dict[int, list[dict[str, Any]]] = {}
    seen_ch_zones: set[tuple[int, str]] = set()
    zones_by_id: dict[str, dict[str, Any]] = {}
    for z in skel_input.zones:
        zk = str(z.zone_id).strip()
        z_rec = {
            "zone_id": zk,
            "display_name": merged_zone_names.get(zk, z.display_name),
            "chapter": z.chapter,
            "aliases": list(z.aliases),
        }
        if zk not in zones_by_id:
            zones_by_id[zk] = z_rec
        else:
            existing_aliases = zones_by_id[zk]["aliases"]
            for al in z.aliases:
                if al not in existing_aliases:
                    existing_aliases.append(al)
        if z.chapter is not None:
            ch_key = (int(z.chapter), zk)
            if ch_key not in seen_ch_zones:
                seen_ch_zones.add(ch_key)
                zones_by_ch.setdefault(int(z.chapter), []).append(z_rec)
    for zk, zname in merged_zone_names.items():
        if zk not in zones_by_id:
            zones_by_id[zk] = {"zone_id": zk, "display_name": zname, "chapter": None, "aliases": []}

    pois_by_ch: dict[int, list[dict[str, Any]]] = {}
    for p in merged_pois:
        if p.get("chapter") is not None:
            pois_by_ch.setdefault(int(p["chapter"]), []).append(
                {
                    "poi_id": p["poi_id"],
                    "name": p["name"],
                    "category": p.get("category"),
                    "zone_id": str(p["zone_id"]),
                }
            )

    objectives_by_id: dict[str, dict[str, Any]] = {}
    objs_by_ch: dict[int, list[dict[str, Any]]] = {}
    for obj in skel_input.objectives:
        oid_str = str(obj.objective_id).strip()
        rec = {
            "objective_id": obj.objective_id,
            "chapter": obj.chapter,
            "title": obj.title,
            "preferred_zone_ids": list(obj.preferred_zone_ids),
            "allowed_zone_groups": (
                list(obj.allowed_zone_groups)
                if obj.allowed_zone_groups
                else _derive_zone_groups(list(obj.preferred_zone_ids), divisor)
            ),
            "covered_in_pack": (obj.chapter, oid_str) in bound_ch_obj or oid_str in bound_obj_global,
        }
        objectives_by_id[oid_str] = rec
        objs_by_ch.setdefault(int(obj.chapter), []).append(rec)

    chapters_index: dict[str, Any] = {}
    chapters_summary: list[dict[str, Any]] = []
    for ch in sorted(chapters_set):
        ch_objs = objs_by_ch.get(ch, [])
        ch_ex_nodes = existing_nodes_by_ch.get(ch, [])
        ch_sk_nodes = skel_nodes_by_ch.get(ch, [])
        ch_zones = zones_by_ch.get(ch, [])
        ch_pois = pois_by_ch.get(ch, [])
        chapters_index[str(ch)] = {
            "chapter": ch,
            "existing_story_nodes": ch_ex_nodes,
            "skeleton_objectives": ch_objs,
            "zones": ch_zones,
            "pois": ch_pois,
        }
        chapters_summary.append(
            {
                "chapter": ch,
                "existing_story_nodes": len(ch_ex_nodes),
                "catalog_objectives": len(ch_objs),
                "skeleton_nodes_new": len(ch_sk_nodes),
                "zones": len(ch_zones),
                "pois_total": len(ch_pois),
            }
        )

    catalog_index = {
        "game_id": game_id,
        "zone_group_divisor": divisor,
        "chapters": chapters_index,
        "objectives_by_id": objectives_by_id,
        "zones_by_id": zones_by_id,
        "items": [item.model_dump(mode="json") for item in skel_input.items],
        "enemies": [enemy.model_dump(mode="json") for enemy in skel_input.enemies],
        "quests": [quest.model_dump(mode="json") for quest in skel_input.quests],
    }

    summary = {
        "game_id": game_id,
        "chapters_covered": len(chapters_set),
        "existing_story_nodes": len(existing_nodes),
        "catalog_objectives_total": len(skel_input.objectives),
        "skeleton_nodes_new": len(story_nodes_skeleton),
        "existing_zone_names": len(existing_zone_names),
        "new_zone_names": len(new_zone_names),
        "merged_zone_names": len(merged_zone_names),
        "existing_pois": len(existing_pois),
        "new_pois": len(new_pois),
        "merged_pois": len(merged_pois),
        "catalog_items": len(skel_input.items),
        "catalog_enemies": len(skel_input.enemies),
        "catalog_quests": len(skel_input.quests),
    }

    return {
        "game_id": game_id,
        "summary": summary,
        "chapters_summary": chapters_summary,
        "new_zone_names": new_zone_names,
        "merged_zone_names": merged_zone_names,
        "new_pois": new_pois,
        "merged_pois": merged_pois,
        "story_nodes_skeleton": story_nodes_skeleton,
        "catalog_index": catalog_index,
    }


def render_skeleton_markdown(result: dict[str, Any]) -> str:
    """Render a Chinese Markdown summary of generated skeletons and safe pack additions."""
    s = result["summary"]
    lines: list[str] = [
        f"# 离线知识库骨架报告 · `{s['game_id']}`",
        "",
        "## 总体统计",
        "",
        "| 统计项 | 数量 | 说明 |",
        "| :--- | :---: | :--- |",
        f"| 覆盖章节数 | **{s['chapters_covered']}** | 已有节点或导入目录覆盖的章节总数 |",
        f"| 目录主线目标总数 | **{s['catalog_objectives_total']}** | 已有正式节点 {s['existing_story_nodes']} 条，待补全骨架 {s['skeleton_nodes_new']} 条 |",
        f"| 区域中文地名 | **{s['merged_zone_names']}** | 原有 {s['existing_zone_names']} 条，本次安全增量 {s['new_zone_names']} 条 |",
        f"| 3D 静态 POI 地标 | **{s['merged_pois']}** | 原有 {s['existing_pois']} 个，本次去重增量 {s['new_pois']} 个 |",
        f"| 目录索引条目 | **{s['catalog_items']}** | 道具 {s['catalog_items']} / 角色敌人 {s['catalog_enemies']} / 悬赏 {s['catalog_quests']} |",
        "",
        "## 分章覆盖明细",
        "",
        "| 章节 | 已有正式节点 | 目录主线目标 | 新增骨架草稿 | 区域数 | POI 总数 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for row in result.get("chapters_summary") or []:
        lines.append(
            f"| 第 {row['chapter']} 章 | {row['existing_story_nodes']} | {row['catalog_objectives']} | "
            f"{row['skeleton_nodes_new']} | {row['zones']} | {row['pois_total']} |"
        )

    lines.extend(["", "## 安全增量预览"])
    new_zones: dict[str, str] = result.get("new_zone_names") or {}
    lines.append(f"\n### 新增中文地名（共 {len(new_zones)} 个，展示前 25 个）\n")
    if not new_zones:
        lines.append("> 无新增地名。\n")
    else:
        lines.extend(["| Zone ID | 中文地名 |", "| :--- | :--- |"])
        for zid, zname in list(new_zones.items())[:25]:
            lines.append(f"| `{zid}` | {zname} |")

    new_pois: list[dict[str, Any]] = result.get("new_pois") or []
    lines.append(f"\n### 新增 3D POI（共 {len(new_pois)} 个，展示前 25 个）\n")
    if not new_pois:
        lines.append("> 无新增 POI。\n")
    else:
        lines.extend(["| POI ID | 名称 | 类别 | 章节 | Zone ID |", "| :--- | :--- | :--- | :---: | :---: |"])
        for p in new_pois[:25]:
            lines.append(
                f"| `{p['poi_id']}` | {p['name']} | `{p.get('category', '-')}` | {p.get('chapter') or '-'} | `{p['zone_id']}` |"
            )

    lines.extend(
        [
            "",
            "> 注：`story_nodes_skeleton.json` 仅存放在运行时骨架目录，**不会**自动写入 `story_graph.json`，以避免阻塞未完善章节的 VLM `knowledge_gap` 自动看图触发。",
        ]
    )
    return "\n".join(lines)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def write_skeleton_outputs(result: dict[str, Any], out_dir: Path) -> dict[str, Path]:
    """Write all skeleton deliverables into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "story_nodes_skeleton": out_dir / "story_nodes_skeleton.json",
        "pois_new": out_dir / "pois_new.json",
        "zone_names_new": out_dir / "zone_names_new.json",
        "catalog_index": out_dir / "catalog_index.json",
        "report": out_dir / "skeleton_report.md",
    }
    _atomic_write_text(
        paths["story_nodes_skeleton"],
        json.dumps(result["story_nodes_skeleton"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        paths["pois_new"],
        json.dumps(result["new_pois"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        paths["zone_names_new"],
        json.dumps(result["new_zone_names"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        paths["catalog_index"],
        json.dumps(result["catalog_index"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(paths["report"], render_skeleton_markdown(result))
    return paths


def apply_safe_skeleton_to_pack(result: dict[str, Any], knowledge_dir: Path) -> dict[str, int]:
    """Safely merge only missing zone_names (config.json) and new deduped POIs (pois.json)."""
    config_path = knowledge_dir / "config.json"
    pois_path = knowledge_dir / "pois.json"

    added_zones = 0
    config_data = json.loads(config_path.read_text(encoding="utf-8"))
    zone_names = config_data.setdefault("zone_names", {})
    for zk, zname in (result.get("new_zone_names") or {}).items():
        if zk not in zone_names:
            zone_names[zk] = zname
            added_zones += 1
    config_data["zone_names"] = {
        k: v
        for k, v in sorted(zone_names.items(), key=lambda kv: _zone_sort_key(str(kv[0])))
    }
    _atomic_write_text(config_path, json.dumps(config_data, ensure_ascii=False, indent=2) + "\n")

    added_pois = 0
    existing_pois = json.loads(pois_path.read_text(encoding="utf-8")) if pois_path.exists() else []
    existing_ids = {str(p.get("poi_id")) for p in existing_pois if isinstance(p, dict) and p.get("poi_id")}
    for np in result.get("new_pois") or []:
        pid = str(np.get("poi_id") or "")
        if pid and pid not in existing_ids:
            existing_pois.append(np)
            existing_ids.add(pid)
            added_pois += 1
    _atomic_write_text(pois_path, json.dumps(existing_pois, ensure_ascii=False, indent=2) + "\n")

    return {"added_zone_names": added_zones, "added_pois": added_pois}
