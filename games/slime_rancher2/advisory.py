"""SR2 deterministic pod navigation, using only confirmed uncollected native models."""
from __future__ import annotations

from math import dist

from core.knowledge import FileKnowledgeEngine

from core.advisory import LocalAdvisory
from core.models import HudHint, TelemetryFrame, compute_relative_bearing_deg
from core.poi_matcher import SpatialAnchor, render_inline_spatial_text
from games.slime_rancher2.adapter import PODS_BY_GAME_ID
from games.slime_rancher2.regions import REGIONAL_STAGE
from games.slime_rancher2.guide import catalog_entry, search


_knowledge = FileKnowledgeEngine()


def _catalog_answer(frame: TelemetryFrame, query: str) -> LocalAdvisory | None:
    if frame.region and isinstance(frame.region.chapter, int):
        pack = _knowledge.load_pack(frame.game_id)
        candidates = [(e, e.name, [e.name, *e.aliases]) for e in pack.enemies
                      if frame.region.chapter >= e.first_chapter]
        candidates.extend((node, node.title, getattr(node, "keywords", [])) for node in pack.story_nodes
                          if frame.region.chapter >= node.chapter
                          and frame.region.zone_id in (node.preferred_zone_ids or []))
        for guide, title, terms in candidates:
            if any(term.casefold() in query.casefold() for term in terms):
                return LocalAdvisory(tiers={
                    level: HudHint(game_id=frame.game_id, hint_level=level, title=title,
                                   body=body, source_ref=guide.source_ref if level == "walkthrough" else None)
                    for level, body in guide.hints.model_dump().items()
                })
    slots = (frame.extensions or {}).get("vacpack_slots")
    matches = search(query, "any", "direction", slots)
    if not matches:
        return None
    entry = catalog_entry(matches[0]["id"])
    if entry is None:
        return None
    zones = entry.get("regions", [])
    if any(zone not in REGIONAL_STAGE for zone in zones):
        return None
    if not frame.region or not isinstance(frame.region.chapter, int):
        return None
    if zones and frame.region.chapter < min(REGIONAL_STAGE[zone] for zone in zones):
        return None
    # A matching chapter alone does not establish which branch of the map was visited.
    current = frame.region.zone_id
    if zones and current not in zones and not ({"rainbow-fields", "conservatory"} & set(zones)):
        return None
    confirmed = (current in entry.get("confirm_regions", ())
                 and any(word and word.casefold() in query.casefold()
                         for word in entry.get("confirm_keywords", ())))
    tiers = {}
    for level in ("direction", "approach", "walkthrough"):
        result = search(query, "any", level, slots, entry["id"], confirmed=confirmed)[0]
        body = result["message"]
        if level == "walkthrough" and result.get("materials"):
            lines = []
            for material in result["materials"]:
                count = material["in_vacpack"]
                if material["kind"] == "currency":
                    count = (frame.economy.currencies or {}).get("newbucks") if frame.economy else None
                current_count = str(int(count)) if count is not None else "未知"
                lines.append(f"{material['name']} {current_count}/{material['required']}")
            body += "\n" + result["verification"] + "。持有量 / 参考需求量\n" + "，".join(lines)
            if result.get("inventory_note"):
                body += "。背包数量未含精炼厂。"
        tiers[level] = HudHint(game_id=frame.game_id, hint_level=level, title=result["name"], body=body,
                               source_ref=entry["sources"][0]["url"] if level == "walkthrough" and result.get("sources") else None)
    return LocalAdvisory(tiers=tiers)


def build_local_advisory(frame: TelemetryFrame, query: str = "") -> LocalAdvisory | None:
    if query.strip() and not any(word in query.lower() for word in ("藏宝球", "宝藏球", "treasure pod")):
        return _catalog_answer(frame, query)
    if not frame.capabilities.entities or not frame.entities or not frame.pose or not frame.pose.position or not frame.region:
        return None
    pods = [entity for entity in (frame.entities.nearby_interactables or [])
            if entity.kind == "treasure_pod" and entity.status == "unopened" and entity.position
            and str(getattr(entity, "stage_id", "")) == str(frame.region.zone_id)]
    if not pods:
        return None
    player = frame.pose.position
    pod = min(pods, key=lambda entity: dist((player.x, player.y, player.z),
                                            (entity.position.x, entity.position.y, entity.position.z)))
    anchor_id = f"live:{pod.id}"
    bearing = None
    yaw = frame.pose.camera.yaw_deg if frame.pose.camera else None
    if yaw is None:
        yaw = frame.pose.heading_yaw_deg
    if yaw is not None:
        bearing = compute_relative_bearing_deg(player, yaw, pod.position, frame.pose.coord_system)
    coarse = ((round(bearing / 45) * 45 + 180) % 360) - 180 if bearing is not None else None
    bodies = {
        "direction": "附近有游戏确认未开启的藏宝球，可先观察周围可到达的平台。",
        "approach": f"结合高度差检查洞口和岩台；方位参考 {{{{loc:{anchor_id}}}}}。直线指向不代表可走路线。",
        "walkthrough": f"1. 接近球体 {{{{loc:{anchor_id}}}}}。\n2. 使用游戏交互键开启。\n3. 开启后收集面板自动移除该球。",
    }
    reward = PODS_BY_GAME_ID.get(pod.id, {}).get("reward")
    if reward:
        bodies["walkthrough"] += f"\n目录奖励参考：{reward}"
    anchor = SpatialAnchor(poi_id=anchor_id, name=pod.name or "藏宝球", source="live_entity",
                           entity_id=pod.id, zone_id=str(frame.region.zone_id), position=pod.position,
                           bearing_step_deg=45, missing_is_collected=False)
    tiers = {}
    for level, body in bodies.items():
        precise = level == "walkthrough"
        live_anchor = anchor.model_copy(update={"bearing_step_deg": 0}) if precise else anchor
        tiers[level] = HudHint(
            game_id=frame.game_id, hint_level=level, title=pod.name or "附近藏宝球",
            body=render_inline_spatial_text(body, {anchor_id: live_anchor}, frame),
            direction_deg=bearing if precise else coarse,
            source_ref="游戏只读藏宝球模型" if precise else None,
        )
    return LocalAdvisory(
        tiers=tiers, body_templates={level: text for level, text in bodies.items() if level != "direction"},
        target_poi_id=anchor_id, spatial_anchors={anchor_id: anchor},
    )
