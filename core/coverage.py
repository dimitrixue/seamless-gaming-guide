from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
from typing import Any

from core.discovery import load_discovery
from core.knowledge import FileKnowledgeEngine, StoryNode
from core.models import EntitiesState, EntityEntry, ObjectiveState, RegionState, TelemetryFrame
from core.poi_matcher import zones_match


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_int_if_digit(value: Any) -> int | str:
    s = str(value).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def _max_int_chapter(chapters: list[Any] | None) -> int | None:
    vals: list[int] = []
    for ch in chapters or []:
        if ch is None:
            continue
        s = str(ch).strip()
        if s.lstrip("-").isdigit():
            vals.append(int(s))
    return max(vals) if vals else None


def _zone_in_story_node(zone_id: str, node: StoryNode, divisor: int | None) -> bool:
    if node.preferred_zone_ids and any(str(pz) == str(zone_id) for pz in node.preferred_zone_ids):
        return True
    if divisor and divisor > 0 and str(zone_id).lstrip("-").isdigit() and node.allowed_zone_groups:
        grp = int(zone_id) // divisor
        if grp in node.allowed_zone_groups:
            return True
    return False


def _evaluate_objectives(
    engine: FileKnowledgeEngine,
    pack: Any,
    game_id: str,
    objectives: dict[str, Any],
    zones_map: dict[str, Any],
    zone_names: dict[str, str],
    divisor: int | None,
    ts_fallback: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    nodes_by_id = {n.node_id: n for n in pack.story_nodes}
    bound_obj_ids = {str(oid) for node in pack.story_nodes for oid in node.objective_ids}

    objective_issues: list[dict[str, Any]] = []
    unmapped_objectives: list[dict[str, Any]] = []

    for obj_id_str in sorted(objectives.keys()):
        info = objectives[obj_id_str]
        if not isinstance(info, dict):
            continue
        max_ch = _max_int_chapter(info.get("chapters"))
        raw_zones = info.get("zones") if isinstance(info.get("zones"), dict) else {}
        zone_items = sorted(raw_zones.items(), key=lambda kv: (-int(kv[1] or 0), str(kv[0])))
        checks: list[tuple[str | None, int]] = (
            [(str(z), int(cnt or 0)) for z, cnt in zone_items]
            if zone_items
            else [(None, int(info.get("frames") or 0))]
        )

        obj_val = _to_int_if_digit(obj_id_str)
        obj_text = info.get("text")
        for z_str, z_frames in checks:
            frame = TelemetryFrame(
                game_id=game_id,
                timestamp=str(info.get("last_seen") or ts_fallback),
                region=RegionState(chapter=max_ch, zone_id=z_str),
                objective=ObjectiveState(current_id=obj_val, current_text=obj_text),
            )
            ctx = engine.build_context(frame, hint_level="direction")
            active_dict = ctx.get("active_story_node")
            matched_id = active_dict.get("node_id") if isinstance(active_dict, dict) else None
            matched_node = nodes_by_id.get(matched_id) if matched_id else None

            issue: str | None = None
            if matched_node is None:
                issue = "no_node"
            elif not any(str(oid) == str(obj_id_str) for oid in matched_node.objective_ids):
                issue = "objective_not_bound"
            elif (
                z_str is not None
                and (matched_node.preferred_zone_ids or matched_node.allowed_zone_groups)
                and not _zone_in_story_node(z_str, matched_node, divisor)
            ):
                issue = "zone_mismatch"

            if issue is not None:
                z_name = (
                    zone_names.get(z_str)
                    or ((zones_map.get(z_str) or {}).get("zone_name") if z_str else None)
                )
                objective_issues.append(
                    {
                        "objective_id": obj_id_str,
                        "text": obj_text,
                        "chapter": max_ch,
                        "zone": z_str,
                        "zone_name": z_name,
                        "frames": z_frames,
                        "matched_node_id": matched_id,
                        "issue": issue,
                    }
                )

        if obj_id_str not in bound_obj_ids:
            top_zones = [str(z) for z, _ in zone_items[:4]]
            allowed_groups: list[int] = []
            if divisor and divisor > 0:
                for z in top_zones:
                    if str(z).lstrip("-").isdigit():
                        grp = int(z) // divisor
                        if grp not in allowed_groups:
                            allowed_groups.append(grp)
            stub = {
                "node_id": f"auto_{game_id}_{obj_id_str}",
                "chapter": max_ch if max_ch is not None else 1,
                "objective_ids": [obj_val],
                "title": str(obj_text or "").strip() or "TODO",
                "preferred_zone_ids": top_zones,
                "allowed_zone_groups": allowed_groups,
                "hints": {
                    "direction": "TODO",
                    "approach": "TODO",
                    "walkthrough": "TODO",
                },
                "missables": [],
                "recommended_poi_ids": [],
                "source_ref": "TODO",
            }
            unmapped_objectives.append(
                {
                    "objective_id": obj_id_str,
                    "text": obj_text,
                    "chapter": max_ch,
                    "chapters": info.get("chapters") or [],
                    "zones": raw_zones,
                    "frames": int(info.get("frames") or 0),
                    "stub": stub,
                }
            )

    return objective_issues, unmapped_objectives


def _evaluate_zones(
    pack: Any,
    zones_map: dict[str, Any],
    zone_names: dict[str, str],
    divisor: int | None,
) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    for z_str in sorted(zones_map.keys()):
        z_info = zones_map[z_str]
        if not isinstance(z_info, dict):
            continue
        chapters = z_info.get("chapters") or []
        frames = int(z_info.get("frames") or 0)
        raw_name = z_info.get("zone_name")

        if z_str not in zone_names:
            issues.append(
                {
                    "zone_id": z_str,
                    "zone_name": raw_name,
                    "chapters": chapters,
                    "frames": frames,
                    "issue": "unnamed_zone",
                }
            )

        covered = (
            any(_zone_in_story_node(z_str, node, divisor) for node in pack.story_nodes)
            or any(any(zones_match(z_str, cz, divisor) for cz in card.zone_ids) for card in pack.cards)
            or any(poi.across_zones or zones_match(z_str, poi.zone_id, divisor) for poi in pack.pois)
        )
        if not covered:
            issues.append(
                {
                    "zone_id": z_str,
                    "zone_name": zone_names.get(z_str) or raw_name,
                    "chapters": chapters,
                    "frames": frames,
                    "issue": "uncovered_zone",
                }
            )
    return issues


def _evaluate_hostiles(
    engine: FileKnowledgeEngine,
    pack: Any,
    game_id: str,
    hostiles: dict[str, Any],
    divisor: int | None,
    ts_fallback: str,
) -> list[dict[str, Any]]:
    threshold = pack.config.elite_max_health_threshold
    issues: list[dict[str, Any]] = []

    for kind_name in sorted(hostiles.keys()):
        info = hostiles[kind_name]
        if not isinstance(info, dict):
            continue
        kind_low = kind_name.lower()
        kind_ids = info.get("kind_ids") or []
        first_kid = kind_ids[0] if kind_ids else None
        max_hp = info.get("max_health_max")

        chapters: list[int | None] = []
        for ch in info.get("chapters") or []:
            s = str(ch).strip()
            if s.lstrip("-").isdigit():
                ci = int(s)
                if ci not in chapters:
                    chapters.append(ci)
        if not chapters:
            chapters = [None]

        zone_keys = [str(z) for z in (info.get("zones") or {}).keys() if str(z).strip()]
        zones_check: list[str | None] = zone_keys if zone_keys else [None]

        ref_enemies = [
            e
            for e in pack.enemies
            if kind_low in {k.lower() for k in e.kind_names}
            or kind_low in {k.lower() for k in e.shared_kind_names}
        ]
        candidate_ids = [e.enemy_id for e in ref_enemies]

        gated_chapters: list[int] = []
        gated_zones: list[str] = []
        unmapped_hit = False

        for ch_val in chapters:
            for z_val in zones_check:
                frame = TelemetryFrame(
                    game_id=game_id,
                    timestamp=str(info.get("last_seen") or ts_fallback),
                    region=RegionState(chapter=ch_val, zone_id=z_val),
                    entities=EntitiesState(
                        nearby_hostiles=[
                            EntityEntry(
                                id=first_kid,
                                name=kind_name,
                                kind="enemy",
                                max_health=max_hp,
                                health=max_hp,
                                status="alert",
                                distance=5.0,
                            )
                        ]
                    ),
                )
                ctx = engine.build_context(frame, hint_level="direction")
                matched_ids = [
                    e["enemy_id"]
                    for e in (ctx.get("matched_enemies") or [])
                    if isinstance(e, dict) and e.get("enemy_id")
                ]
                if matched_ids:
                    continue

                blocked_by_gate = False
                for enemy in ref_enemies:
                    ch_blocked = ch_val is not None and enemy.first_chapter > ch_val
                    z_blocked = False
                    if z_val is not None:
                        if enemy.zone_ids and not any(zones_match(z_val, ez, divisor) for ez in enemy.zone_ids):
                            z_blocked = True
                        if enemy.exclude_zone_ids and any(
                            zones_match(z_val, ez, divisor) for ez in enemy.exclude_zone_ids
                        ):
                            z_blocked = True
                    if ch_blocked or z_blocked:
                        blocked_by_gate = True
                        break

                if blocked_by_gate:
                    if ch_val is not None and ch_val not in gated_chapters:
                        gated_chapters.append(ch_val)
                    if z_val is not None and z_val not in gated_zones:
                        gated_zones.append(z_val)
                elif (
                    threshold is not None
                    and max_hp is not None
                    and float(max_hp) >= float(threshold)
                ):
                    unmapped_hit = True

        if gated_chapters or gated_zones:
            issues.append(
                {
                    "kind": kind_name,
                    "kind_ids": kind_ids,
                    "max_health_max": max_hp,
                    "chapters": gated_chapters or (info.get("chapters") or []),
                    "zones": gated_zones or zone_keys,
                    "candidate_enemy_ids": candidate_ids,
                    "issue": "gated_mapping",
                }
            )
        elif unmapped_hit:
            issues.append(
                {
                    "kind": kind_name,
                    "kind_ids": kind_ids,
                    "max_health_max": max_hp,
                    "chapters": info.get("chapters") or [],
                    "zones": zone_keys,
                    "candidate_enemy_ids": candidate_ids,
                    "issue": "unmapped_elite",
                }
            )

    return issues


def _evaluate_missing_pois(
    pack: Any,
    interactables: dict[str, Any],
    divisor: int | None,
) -> list[dict[str, Any]]:
    raw_kinds = (
        pack.config.poi_coverage_kinds
        if pack.config.poi_coverage_kinds is not None
        else [*(pack.config.priority_supply_kinds or []), *(pack.config.progression_item_kinds or [])]
    )
    target_kinds = {str(k).strip().lower() for k in raw_kinds if str(k).strip()}
    radius = float(pack.config.poi_coverage_radius_m)

    missing: list[dict[str, Any]] = []
    for ikey in sorted(interactables.keys()):
        info = interactables[ikey]
        if not isinstance(info, dict):
            continue
        kind = str(info.get("kind") or "").strip().lower()
        pos = info.get("position")
        if kind not in target_kinds or not isinstance(pos, list) or len(pos) != 3:
            continue

        ix, iy, iz = float(pos[0]), float(pos[1]), float(pos[2])
        izone = info.get("zone_id")
        covered = False
        for poi in pack.pois:
            if izone is not None and not zones_match(izone, poi.zone_id, divisor):
                continue
            dx = ix - poi.position.x
            dy = iy - poi.position.y
            dz = iz - poi.position.z
            if math.sqrt(dx * dx + dy * dy + dz * dz) <= radius:
                covered = True
                break
        if covered:
            continue

        item_id = str(info.get("id") or "").strip()
        item_name = str(info.get("name") or "").strip() or f"{kind}_{item_id}"
        ch_int = _max_int_chapter([info.get("chapter")])
        zone_val: int | str = _to_int_if_digit(izone) if izone is not None else ""
        suggested_poi = {
            "poi_id": f"auto_{kind}_{item_id}",
            "name": item_name,
            "category": kind,
            "chapter": ch_int if ch_int is not None else 1,
            "zone_id": zone_val,
            "position": {"x": round(ix, 3), "y": round(iy, 3), "z": round(iz, 3)},
            "trigger_radius": 4.0,
            "summary": "TODO",
            "tags": [],
        }
        missing.append(
            {
                "key": ikey,
                "id": item_id,
                "name": item_name,
                "kind": kind,
                "chapter": ch_int,
                "zone_id": str(izone) if izone is not None else None,
                "position": [round(ix, 3), round(iy, 3), round(iz, 3)],
                "suggested_poi": suggested_poi,
            }
        )
    return missing


def _evaluate_corrections(corrections_path: Path | None, game_id: str) -> list[dict[str, Any]]:
    if corrections_path is None or not corrections_path.exists():
        return []
    grouped: dict[tuple[Any, Any, Any], dict[str, Any]] = {}
    text = corrections_path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("game_id") and str(rec["game_id"]) != game_id:
            continue
        reg = rec.get("telemetry_region") if isinstance(rec.get("telemetry_region"), dict) else {}
        obj = rec.get("telemetry_objective") if isinstance(rec.get("telemetry_objective"), dict) else {}
        ch = reg.get("chapter")
        zid = str(reg["zone_id"]) if reg.get("zone_id") is not None else None
        oid = str(obj["current_id"]) if obj.get("current_id") is not None else None
        gkey = (ch, zid, oid)
        bucket = grouped.setdefault(
            gkey,
            {"chapter": ch, "zone_id": zid, "objective_id": oid, "count": 0, "recent_corrections": []},
        )
        bucket["count"] += 1
        note = str(rec.get("player_correction") or rec.get("question") or "").strip()
        if note:
            bucket["recent_corrections"].append(note)
            if len(bucket["recent_corrections"]) > 2:
                bucket["recent_corrections"] = bucket["recent_corrections"][-2:]

    ranked = sorted(
        grouped.values(),
        key=lambda item: (-int(item["count"]), str(item["chapter"]), str(item["zone_id"]), str(item["objective_id"])),
    )
    return ranked[:10]


def build_coverage_report(
    engine: FileKnowledgeEngine,
    discovery: dict[str, Any],
    corrections_path: Path | None = None,
) -> dict[str, Any]:
    """Cross-check telemetry discovery records against a loaded knowledge pack."""
    game_id = str(discovery.get("game_id") or "").strip()
    if not game_id:
        raise ValueError("Discovery data is missing 'game_id'.")
    pack = engine.load_pack(game_id)
    divisor = pack.config.zone_group_divisor
    zone_names = {str(k): str(v) for k, v in (pack.config.zone_names or {}).items()}
    ts_fallback = str(discovery.get("updated_at") or _utc_now_iso())

    objectives = discovery.get("objectives") if isinstance(discovery.get("objectives"), dict) else {}
    zones_map = discovery.get("zones") if isinstance(discovery.get("zones"), dict) else {}
    hostiles = discovery.get("hostiles") if isinstance(discovery.get("hostiles"), dict) else {}
    interactables = discovery.get("interactables") if isinstance(discovery.get("interactables"), dict) else {}

    objective_issues, unmapped_objectives = _evaluate_objectives(
        engine, pack, game_id, objectives, zones_map, zone_names, divisor, ts_fallback
    )
    zone_issues = _evaluate_zones(pack, zones_map, zone_names, divisor)
    hostile_issues = _evaluate_hostiles(engine, pack, game_id, hostiles, divisor, ts_fallback)
    missing_pois = _evaluate_missing_pois(pack, interactables, divisor)
    correction_hotspots = _evaluate_corrections(corrections_path, game_id)

    summary = {
        "objective_issues": len(objective_issues),
        "unmapped_objectives": len(unmapped_objectives),
        "zone_issues": len(zone_issues),
        "hostile_issues": len(hostile_issues),
        "missing_pois": len(missing_pois),
        "correction_hotspots": len(correction_hotspots),
    }
    return {
        "game_id": game_id,
        "generated_at": _utc_now_iso(),
        "discovery_stats": {
            "total_frames": int(discovery.get("total_frames") or 0),
            "objectives": len(objectives),
            "zones": len(zones_map),
            "hostiles": len(hostiles),
            "interactables": len(interactables),
        },
        "summary": summary,
        "objective_issues": objective_issues,
        "unmapped_objectives": unmapped_objectives,
        "zone_issues": zone_issues,
        "hostile_issues": hostile_issues,
        "missing_pois": missing_pois,
        "correction_hotspots": correction_hotspots,
    }


def render_coverage_markdown(report: dict[str, Any]) -> str:
    """Render a human-readable Chinese Markdown coverage report (capped at 50 rows per section)."""
    gid = report["game_id"]
    stats = report["discovery_stats"]
    summary = report["summary"]
    lines: list[str] = [
        f"# 知识库覆盖率与遥测发现报告 · `{gid}`",
        "",
        f"- 生成时间: `{report['generated_at']}`",
        f"- 累计遥测帧: **{stats['total_frames']}**（目标 {stats['objectives']} / 区域 {stats['zones']} / 敌人 kind {stats['hostiles']} / 交互物 {stats['interactables']}）",
        "",
        "## 问题汇总",
        "",
        "| 检查项 | 数量 | 说明 |",
        "| :--- | :---: | :--- |",
        f"| 目标-区域匹配问题 (`objective_issues`) | **{summary['objective_issues']}** | 缺节点 / 未绑定目标 / 区域错配 |",
        f"| 未绑定目标 (`unmapped_objectives`) | **{summary['unmapped_objectives']}** | `story_graph.json` 尚未覆盖的 `objective_id`（含 stub 草稿） |",
        f"| 区域覆盖问题 (`zone_issues`) | **{summary['zone_issues']}** | 缺少中文地名 (`unnamed_zone`) 或无任何节点/卡片/POI 覆盖 (`uncovered_zone`) |",
        f"| 敌人/BOSS 映射问题 (`hostile_issues`) | **{summary['hostile_issues']}** | 高血量未映射精英 (`unmapped_elite`) 或被章节/区域门控误挡 (`gated_mapping`) |",
        f"| 关键物品 POI 缺口 (`missing_pois`) | **{summary['missing_pois']}** | 高优武器/关键推进道具附近缺少静态 POI 锚点 |",
        f"| F9 玩家纠偏热点 (`correction_hotspots`) | **{summary['correction_hotspots']}** | 高频触发人工纠偏的 `(章节, 区域, 目标)` 组合 |",
        "",
    ]

    def _cap(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
        return items[:50], max(0, len(items) - 50)

    obj_issues = report["objective_issues"]
    lines.append("## 1. 目标-区域匹配问题 (`objective_issues`)")
    if not obj_issues:
        lines.append("\n> 无问题。\n")
    else:
        shown, extra = _cap(obj_issues)
        lines.extend(["", "| 目标 ID | 文本 | 章节 | 区域 | 地名 | 命中节点 | 问题类型 | 帧数 |", "| :--- | :--- | :---: | :---: | :--- | :--- | :--- | :---: |"])
        for row in shown:
            lines.append(
                f"| `{row['objective_id']}` | {row.get('text') or '-'} | {row.get('chapter') or '-'} | `{row.get('zone') or '-'}` | "
                f"{row.get('zone_name') or '-'} | `{row.get('matched_node_id') or '-'}` | `{row['issue']}` | {row['frames']} |"
            )
        if extra:
            lines.append(f"\n> 其余 {extra} 条见 JSON 报告。")
        lines.append("")

    unmapped = report["unmapped_objectives"]
    lines.append("## 2. 未映射目标与剧情节点草稿 (`unmapped_objectives`)")
    if not unmapped:
        lines.append("\n> 无未映射目标。\n")
    else:
        shown, extra = _cap(unmapped)
        lines.extend(["", "| 目标 ID | 文本 | 章节 | 主要区域 | 帧数 |", "| :--- | :--- | :---: | :--- | :---: |"])
        for row in shown:
            ztxt = ", ".join(list((row.get("zones") or {}).keys())[:4]) or "-"
            lines.append(f"| `{row['objective_id']}` | {row.get('text') or '-'} | {row.get('chapter') or '-'} | `{ztxt}` | {row['frames']} |")
        lines.extend(["", "### 建议 StoryNode Stub 草稿（需人工审核后并入 `story_graph.json`）", "", "```json", json.dumps([r["stub"] for r in shown], ensure_ascii=False, indent=2), "```", ""])
        if extra:
            lines.append(f"> 其余 {extra} 条 stub 见 `_stubs.json`。\n")

    z_issues = report["zone_issues"]
    lines.append("## 3. 区域命名与覆盖问题 (`zone_issues`)")
    if not z_issues:
        lines.append("\n> 无问题。\n")
    else:
        shown, extra = _cap(z_issues)
        lines.extend(["", "| 区域 ID | 地名 | 章节 | 问题类型 | 帧数 |", "| :--- | :--- | :--- | :--- | :---: |"])
        for row in shown:
            lines.append(
                f"| `{row['zone_id']}` | {row.get('zone_name') or '-'} | {row.get('chapters') or '-'} | `{row['issue']}` | {row['frames']} |"
            )
        if extra:
            lines.append(f"\n> 其余 {extra} 条见 JSON 报告。")
        lines.append("")

    h_issues = report["hostile_issues"]
    lines.append("## 4. 敌人 / BOSS 映射问题 (`hostile_issues`)")
    if not h_issues:
        lines.append("\n> 无问题。\n")
    else:
        shown, extra = _cap(h_issues)
        lines.extend(["", "| Kind Name | Kind IDs | 最大血量 | 章节 | 区域 | 候选条目 | 问题类型 |", "| :--- | :--- | :---: | :--- | :--- | :--- | :--- |"])
        for row in shown:
            cands = ", ".join(row.get("candidate_enemy_ids") or []) or "-"
            lines.append(
                f"| `{row['kind']}` | `{row.get('kind_ids')}` | {row.get('max_health_max') or '-'} | {row.get('chapters') or '-'} | "
                f"{row.get('zones') or '-'} | `{cands}` | `{row['issue']}` |"
            )
        if extra:
            lines.append(f"\n> 其余 {extra} 条见 JSON 报告。")
        lines.append("")

    m_pois = report["missing_pois"]
    lines.append("## 5. 关键物品 POI 缺口 (`missing_pois`)")
    if not m_pois:
        lines.append("\n> 无缺口。\n")
    else:
        shown, extra = _cap(m_pois)
        lines.extend(["", "| 类别 | ID | 名称 | 章节 | 区域 | 坐标 |", "| :--- | :--- | :--- | :---: | :---: | :--- |"])
        for row in shown:
            lines.append(
                f"| `{row['kind']}` | `{row['id']}` | {row['name']} | {row.get('chapter') or '-'} | `{row.get('zone_id') or '-'}` | `{row['position']}` |"
            )
        lines.extend(["", "### 建议 POI 片段（需审核后并入 `pois.json`）", "", "```json", json.dumps([r["suggested_poi"] for r in shown], ensure_ascii=False, indent=2), "```", ""])
        if extra:
            lines.append(f"> 其余 {extra} 条见 `_stubs.json`。\n")

    hotspots = report["correction_hotspots"]
    lines.append("## 6. 玩家纠偏热点 (`correction_hotspots`)")
    if not hotspots:
        lines.append("\n> 暂无纠偏记录。\n")
    else:
        lines.extend(["", "| 章节 | 区域 | 目标 ID | 次数 | 最近纠偏内容 |", "| :---: | :---: | :---: | :---: | :--- |"])
        for row in hotspots[:50]:
            notes = " / ".join(row.get("recent_corrections") or []) or "-"
            lines.append(
                f"| {row.get('chapter') or '-'} | `{row.get('zone_id') or '-'}` | `{row.get('objective_id') or '-'}` | **{row['count']}** | {notes} |"
            )
        lines.append("")

    return "\n".join(lines)


def write_coverage_outputs(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    gid = report["game_id"]
    json_path = out_dir / f"coverage_{gid}.json"
    md_path = out_dir / f"coverage_{gid}.md"
    stubs_path = out_dir / f"coverage_{gid}_stubs.json"

    stubs_payload = {
        "story_nodes": [item["stub"] for item in report.get("unmapped_objectives") or []],
        "pois": [item["suggested_poi"] for item in report.get("missing_pois") or []],
    }
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_coverage_markdown(report), encoding="utf-8")
    stubs_path.write_text(json.dumps(stubs_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return md_path, json_path, stubs_path


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[1]
    default_corrections = repo_root / "data" / "runtime" / "corrections.jsonl"

    parser = argparse.ArgumentParser(description="Analyze telemetry discovery against knowledge pack coverage")
    parser.add_argument("--game", required=True, help="Target game_id (e.g. from games/ directory)")
    parser.add_argument("--discovery", type=Path, default=None, help="Path to discovery <game>.json file")
    parser.add_argument("--games-dir", type=Path, default=None, help="Override games root directory")
    parser.add_argument("--corrections", type=Path, default=default_corrections, help="Path to corrections.jsonl")
    parser.add_argument("--out-dir", type=Path, default=None, help="Directory to write coverage report files")
    args = parser.parse_args(argv)

    discovery_path = args.discovery or (repo_root / "data" / "runtime" / "discovery" / f"{args.game}.json")
    if not discovery_path.exists():
        print(
            f"[coverage] 未找到遥测发现文件: {discovery_path}\n"
            f"请先启动实时引导服务并进入游戏推流，系统会自动累积记录到 {discovery_path}。",
            flush=True,
        )
        return 1

    out_dir = args.out_dir or discovery_path.parent
    discovery = load_discovery(discovery_path)
    engine = FileKnowledgeEngine(games_dir=args.games_dir)
    report = build_coverage_report(engine, discovery, corrections_path=args.corrections)
    md_path, json_path, stubs_path = write_coverage_outputs(report, out_dir)

    s = report["summary"]
    print(
        f"[coverage] game={report['game_id']} frames={report['discovery_stats']['total_frames']} | "
        f"obj_issues={s['objective_issues']} unmapped_obj={s['unmapped_objectives']} "
        f"zone_issues={s['zone_issues']} hostile_issues={s['hostile_issues']} "
        f"missing_pois={s['missing_pois']} corrections={s['correction_hotspots']}",
        flush=True,
    )
    print(f"[coverage] markdown={md_path}", flush=True)
    print(f"[coverage] json={json_path}", flush=True)
    print(f"[coverage] stubs={stubs_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
