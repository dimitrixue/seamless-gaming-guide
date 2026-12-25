from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.adapter_base import GAMES_DIR
from core.interfaces import HintLevel
from core.models import HudHint, TelemetryFrame, compute_relative_bearing_deg
from core.poi_matcher import MatchedPoi, PoiEntry, bearing_to_direction_label, match_pois, zones_match


class ProgressiveHints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    direction: str = Field(min_length=1)
    approach: str = Field(min_length=1)
    walkthrough: str = Field(min_length=1)


class StoryNode(BaseModel):
    model_config = ConfigDict(extra="allow")

    node_id: str = Field(min_length=1)
    chapter: int
    objective_ids: list[int | str] = Field(default_factory=list)
    title: str = Field(min_length=1)
    preferred_zone_ids: list[int | str] | None = None
    allowed_zone_groups: list[int] | None = None
    hints: ProgressiveHints
    missables: list[str] = Field(default_factory=list)
    recommended_poi_ids: list[str] = Field(default_factory=list)
    source_ref: str | None = None


class KnowledgeCard(BaseModel):
    model_config = ConfigDict(extra="allow")

    card_id: str = Field(min_length=1)
    card_type: str = "tactic"
    chapter: int
    title: str = Field(min_length=1)
    zone_ids: list[str | int] = Field(default_factory=list)
    enemy_kinds: list[str] = Field(default_factory=list)
    quest_ids: list[int | str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    requires_partner: bool = False
    requires_active_quest: bool = False
    difficulty_variants: dict[str, str] | None = None
    hints: ProgressiveHints
    source_ref: str | None = None


class KnowledgePackConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    game_id: str = Field(min_length=1)
    zone_group_divisor: int | None = None
    minimum_chapter_when_unknown: int | None = None
    zone_names: dict[str, str] = Field(default_factory=dict)
    collectible_kinds: list[str] = Field(
        default_factory=lambda: [
            "treasure",
            "collectible",
            "weapon",
            "attachment",
            "blue_medallion",
            "clockwork_castellan",
            "small_key",
        ]
    )
    supply_kinds: list[str] = Field(
        default_factory=lambda: [
            "weapon",
            "valuable",
            "healing",
            "throwable",
            "ammo",
            "resource",
            "drop_item",
        ]
    )
    priority_supply_kinds: list[str] = Field(default_factory=lambda: ["weapon"])
    valuable_kinds: list[str] = Field(default_factory=lambda: ["valuable"])
    progression_item_kinds: list[str] = Field(
        default_factory=lambda: [
            "key_item",
            "puzzle",
        ]
    )
    currency_names: dict[str, str] = Field(default_factory=dict)
    collectible_kind_labels: dict[str, str] = Field(default_factory=dict)
    elite_max_health_threshold: float | None = None
    poi_location_exclusions: list[str] = Field(default_factory=list)
    poi_location_terms: dict[str, list[str]] = Field(default_factory=dict)
    poi_coverage_kinds: list[str] | None = None
    poi_coverage_radius_m: float = 6.0


class EnemyGuideEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    enemy_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    tier: Literal["elite", "boss"] = "elite"
    first_chapter: int = 1
    kind_names: list[str] = Field(default_factory=list)
    shared_kind_names: list[str] = Field(default_factory=list)
    min_max_health: float | None = None
    zone_ids: list[str | int] = Field(default_factory=list)
    exclude_zone_ids: list[str | int] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    weak_points: list[str] = Field(default_factory=list)
    attack_patterns: list[str] = Field(default_factory=list)
    recommended_tools: list[str] = Field(default_factory=list)
    hints: ProgressiveHints
    source_ref: str | None = None


def serialize_enemy_entry(
    enemy: EnemyGuideEntry,
    hint_level: HintLevel,
    *,
    match_source: str,
    live_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize an EnemyGuideEntry with strict progressive hint slicing."""
    if hint_level == "direction":
        weak_points = enemy.weak_points[:2]
        attack_patterns: list[str] = []
        recommended_tools: list[str] = []
        strategy = enemy.hints.direction
        src_ref = None
    elif hint_level == "approach":
        weak_points = list(enemy.weak_points)
        attack_patterns = list(enemy.attack_patterns)
        recommended_tools = list(enemy.recommended_tools)
        strategy = enemy.hints.approach
        src_ref = None
    else:
        weak_points = list(enemy.weak_points)
        attack_patterns = list(enemy.attack_patterns)
        recommended_tools = list(enemy.recommended_tools)
        strategy = enemy.hints.walkthrough
        src_ref = enemy.source_ref

    return {
        "enemy_id": enemy.enemy_id,
        "name": enemy.name,
        "tier": enemy.tier,
        "first_chapter": enemy.first_chapter,
        "match_source": match_source,
        "live_status": live_status,
        "weak_points": weak_points,
        "attack_patterns": attack_patterns,
        "recommended_tools": recommended_tools,
        "hints": _slice_hints(enemy.hints, hint_level),
        "strategy": strategy,
        "source_ref": src_ref,
    }


class _LoadedPack:
    def __init__(
        self,
        config: KnowledgePackConfig,
        story_nodes: list[StoryNode],
        cards: list[KnowledgeCard],
        pois: list[PoiEntry],
        enemies: list[EnemyGuideEntry] | None = None,
    ) -> None:
        self.config = config
        self.story_nodes = story_nodes
        self.cards = cards
        self.pois = pois
        self.enemies = enemies or []
        self.cards_by_id = {c.card_id: c for c in cards}
        self.pois_by_id = {p.poi_id: p for p in pois}


def _tokenize_query(query: str) -> list[str]:
    if not query:
        return []
    tokens = [tok.lower() for tok in re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+", query)]
    expanded: list[str] = []
    for tok in tokens:
        expanded.append(tok)
        # Split long Chinese phrases into 2-char bigrams for resilient matching
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", tok):
            for i in range(len(tok) - 1):
                expanded.append(tok[i : i + 2])
    return list(dict.fromkeys(expanded))


def _slice_hints(hints: ProgressiveHints, hint_level: HintLevel) -> dict[str, str]:
    if hint_level == "direction":
        return {"direction": hints.direction}
    if hint_level == "approach":
        return {"direction": hints.direction, "approach": hints.approach}
    return {
        "direction": hints.direction,
        "approach": hints.approach,
        "walkthrough": hints.walkthrough,
    }


def _active_quest_ids(frame: TelemetryFrame) -> set[str]:
    ext = frame.extensions or {}
    qp = ext.get("quest_progress")
    active = {
        str(objective["id"])
        for objective in ((frame.objective.sub_objectives or []) if frame.objective else [])
        if objective.get("kind") == "quest" and objective.get("id") is not None
    }
    if not isinstance(qp, dict):
        return active
    for order in qp.get("orders") or []:
        if not isinstance(order, dict):
            continue
        phase = str(order.get("phase_name") or "").lower()
        if phase in ("", "inprogress", "start"):
            qid = order.get("quest_id")
            if qid is not None:
                active.add(str(qid))
    return active


def _location_target(frame: TelemetryFrame, config: KnowledgePackConfig, query: str,
                     unlocked: list[PoiEntry]) -> MatchedPoi | None:
    """Match a location question against nearby, uncollected, annotated points only."""
    if not query or not config.poi_location_terms or not frame.pose or not frame.pose.position:
        return None
    text = re.sub(r"\s+", "", query.casefold())
    if any(term in text for term in config.poi_location_exclusions):
        return None
    kinds = {k for k, aliases in config.poi_location_terms.items()
             if any(a.casefold().replace(" ", "") in text for a in aliases)}
    if re.search(r"奖励|剧情|多少|几张|几个|总数|收集完|用途|有什么用|解锁|前置|任务怎么|是什么", text):
        return None
    if kinds:
        subject = text.strip("0123456789号第?？")
        named = any(subject == a.casefold().replace(" ", "") for k in kinds for a in config.poi_location_terms[k])
        if not named and not re.search(r"哪|找|看不|没看|位置|地方|地点|具体|怎么|收集点|藏|附近|桥|楼|上面|下面|where", text):
            return None
        radius = 120
    else:
        # Resolve a short follow-up only very close to a point during free roam.
        if frame.objective or (frame.session and frame.session.mode == "mission"):
            return None
        question = text.strip("啊呀呢吗？?。！!")
        if not re.fullmatch(
            r"(?:我已经|我|已经)?(?:到这了|到了|在这|这里|附近|这个点|这个|这张|这里的东西|到地方了|收藏品|收藏点|收集品|收集点)?"
            r"(?:却|但是|还是|怎么|，|,)*(?:找不到|没找到|看不见|看不到|在哪儿?|在哪里|在什么地方|怎么找|具体位置|没看到|在?桥[上下]还是桥[上下])",
            question,
        ):
            return None
        kinds = set(config.poi_location_terms)
        radius = 30
    number = re.search(r"(?<![.\d])(\d{1,3})(?![.\d米层楼m])", text)
    candidates = []
    pos = frame.pose.position
    z_up = frame.pose.coord_system and frame.pose.coord_system.up_axis == "z"
    for poi in unlocked:
        if poi.category not in kinds or not poi.summary:
            continue
        if number and not poi.name.endswith(f"{int(number[1]):02d}"):
            continue
        # A rooftop or crane can be directly overhead yet well outside the 3D search radius.
        other = poi.position
        lateral = other.y - pos.y if z_up else other.z - pos.z
        if (other.x - pos.x) ** 2 + lateral ** 2 <= radius ** 2:
            candidates.append(poi)
    if not candidates:
        return None
    matches = match_pois(frame, candidates, zone_group_divisor=config.zone_group_divisor,
                         max_distance=float("inf"), limit=1)
    return next(iter(matches.nearby_pois), None)


class FileKnowledgeEngine:
    """Game-agnostic anti-spoiler structured knowledge and 3D POI retrieval engine."""

    def __init__(self, games_dir: Path | None = None) -> None:
        self.games_dir = games_dir or GAMES_DIR
        self._cache: dict[str, _LoadedPack] = {}

    def _load_json(self, path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def load_pack(self, game_id: str) -> _LoadedPack:
        if game_id in self._cache:
            return self._cache[game_id]

        kb_dir = self.games_dir / game_id / "knowledge"
        config_raw = self._load_json(kb_dir / "config.json", {"game_id": game_id})
        config = KnowledgePackConfig.model_validate(config_raw)

        story_raw = self._load_json(kb_dir / "story_graph.json", [])
        story_nodes = [StoryNode.model_validate(item) for item in story_raw]

        cards_raw = self._load_json(kb_dir / "cards.json", [])
        cards = [KnowledgeCard.model_validate(item) for item in cards_raw]

        pois_raw = self._load_json(kb_dir / "pois.json", [])
        pois = [PoiEntry.model_validate(item) for item in pois_raw]

        enemies_raw = self._load_json(kb_dir / "enemies.json", [])
        enemies = [EnemyGuideEntry.model_validate(item) for item in enemies_raw]

        pack = _LoadedPack(
            config=config,
            story_nodes=story_nodes,
            cards=cards,
            pois=pois,
            enemies=enemies,
        )
        self._cache[game_id] = pack
        return pack

    def resolve_unlocked_enemies_by_ids(
        self,
        game_id: str,
        enemy_ids: list[str],
        current_chapter: int | None,
        hint_level: HintLevel,
    ) -> list[dict[str, Any]]:
        """Resolve visually or explicitly identified enemy IDs while enforcing anti-spoiler chapter gating."""
        if not enemy_ids:
            return []
        pack = self.load_pack(game_id)
        unlocked_by_id = {
            enemy.enemy_id: enemy
            for enemy in pack.enemies
            if current_chapter is None or enemy.first_chapter <= current_chapter
        }
        resolved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_id in enemy_ids:
            eid = str(raw_id or "").strip()
            if not eid or eid in seen:
                continue
            enemy = unlocked_by_id.get(eid)
            if enemy is None:
                continue
            seen.add(eid)
            resolved.append(
                serialize_enemy_entry(
                    enemy,
                    hint_level,
                    match_source="visual_detected",
                    live_status=None,
                )
            )
        return resolved

    async def retrieve(self, frame: TelemetryFrame, query: str, limit: int = 5) -> list[dict[str, Any]]:
        ctx = self.build_context(frame, query=query, hint_level="direction", card_limit=limit)
        return ctx["matched_cards"]

    def build_context(
        self,
        frame: TelemetryFrame,
        query: str = "",
        hint_level: HintLevel = "direction",
        card_limit: int = 5,
    ) -> dict[str, Any]:
        pack = self.load_pack(frame.game_id)
        divisor = pack.config.zone_group_divisor
        current_chapter = (
            frame.region.chapter if frame.region and isinstance(frame.region.chapter, int)
            else pack.config.minimum_chapter_when_unknown
        )
        current_zone = frame.region.zone_id if frame.region else None
        current_obj_id = frame.objective.current_id if frame.objective else None
        difficulty = frame.session.difficulty if frame.session else None

        # 1. Hard anti-spoiler gate: never surface content from future chapters
        unlocked_nodes = [
            node for node in pack.story_nodes if current_chapter is None or node.chapter <= current_chapter
        ]
        unlocked_cards = [
            card for card in pack.cards if current_chapter is None or card.chapter <= current_chapter
        ]

        # 2. 3D POI & live interactable matching
        unlocked_pois = [poi for poi in pack.pois
                         if current_chapter is None or poi.chapter is None or poi.chapter <= current_chapter]
        location = _location_target(frame, pack.config, query, unlocked_pois)
        poi_match = match_pois(
            frame=frame,
            pois=unlocked_pois,
            zone_names=pack.config.zone_names,
            zone_group_divisor=divisor,
        )

        # 3. Active story node match (prefer objective + zone_group alignment)
        current_zone_group: int | None = None
        if current_zone is not None and divisor is not None and divisor > 0:
            try:
                current_zone_group = int(current_zone) // divisor
            except (TypeError, ValueError):
                current_zone_group = None

        def _node_zone_flags(node_obj: StoryNode) -> tuple[bool, bool]:
            pref_hit = (
                current_zone is not None
                and node_obj.preferred_zone_ids is not None
                and any(str(current_zone) == str(zid) for zid in node_obj.preferred_zone_ids)
            )
            group_hit = (
                current_zone_group is not None
                and node_obj.allowed_zone_groups is not None
                and current_zone_group in node_obj.allowed_zone_groups
            )
            return pref_hit, (pref_hit or group_hit)

        same_chapter_zone_hit = any(
            (current_chapter is None or n.chapter == current_chapter) and _node_zone_flags(n)[1]
            for n in unlocked_nodes
        )
        cross_chapter_zone_hit = any(
            (current_chapter is not None and n.chapter < current_chapter) and _node_zone_flags(n)[1]
            for n in unlocked_nodes
        )

        active_node: StoryNode | None = None
        best_node_rank = 0.0
        for node in unlocked_nodes:
            same_chapter = current_chapter is None or node.chapter == current_chapter
            obj_hit = current_obj_id is not None and any(
                str(oid) == str(current_obj_id) for oid in node.objective_ids
            )
            pref_zone_hit, zone_hit = _node_zone_flags(node)
            if same_chapter:
                if obj_hit and pref_zone_hit:
                    rank = 6.0
                elif obj_hit and zone_hit:
                    rank = 5.0
                elif obj_hit and (same_chapter_zone_hit or not cross_chapter_zone_hit):
                    rank = 4.0
                elif pref_zone_hit:
                    rank = 3.0
                elif zone_hit:
                    rank = 2.0
                else:
                    rank = 0.0
            else:
                if obj_hit and pref_zone_hit:
                    rank = 1.8
                elif obj_hit and zone_hit:
                    rank = 1.6
                elif pref_zone_hit:
                    rank = 1.5
                elif zone_hit:
                    rank = 1.0
                else:
                    rank = 0.0
            if rank > best_node_rank:
                best_node_rank = rank
                active_node = node
                if rank == 6.0:
                    break

        # 4. Score unlocked cards using telemetry signals + query tokens
        tokens = _tokenize_query(query)
        triggered_card_ids = {p.ref_card_id for p in poi_match.triggered_pois if p.ref_card_id}
        nearby_card_ids = {p.ref_card_id for p in poi_match.nearby_pois if p.ref_card_id}
        active_enemy_names = {
            (e.name or "").lower()
            for e in (frame.entities.nearby_hostiles if frame.entities and frame.entities.nearby_hostiles else [])
        }
        active_quests = _active_quest_ids(frame)
        has_partner = bool(frame.entities and frame.entities.allies)

        scored_cards: list[tuple[float, KnowledgeCard]] = []
        for card in unlocked_cards:
            if card.requires_partner and not has_partner:
                continue
            is_global_card = len(card.zone_ids) == 0
            zone_matched = bool(
                current_zone is not None and any(zones_match(current_zone, z, divisor) for z in card.zone_ids)
            )
            exact_zone_matched = bool(
                current_zone is not None and any(str(current_zone) == str(z) for z in card.zone_ids)
            )
            enemy_hit = any(ek.lower() in active_enemy_names for ek in card.enemy_kinds)
            quest_hit = any(str(qid) in active_quests for qid in card.quest_ids)
            if card.requires_active_quest and not quest_hit:
                continue

            score = 0.0
            if card.requires_partner and has_partner and (is_global_card or zone_matched or current_zone is None):
                score += 2.2
            if current_chapter is not None and card.chapter == current_chapter:
                score += 1.5
            if card.card_id in triggered_card_ids:
                score += 6.0
            elif card.card_id in nearby_card_ids:
                score += 2.5

            if zone_matched:
                score += 2.0
                if exact_zone_matched:
                    score += 2.5
            if enemy_hit:
                score += 4.0
            if quest_hit:
                score += 2.0 if card.requires_active_quest else 1.0

            has_local_signal = (
                is_global_card
                or current_zone is None
                or zone_matched
                or card.card_id in triggered_card_ids
                or card.card_id in nearby_card_ids
                or enemy_hit
                or quest_hit
            )

            if tokens:
                title_tags = " ".join([card.title, *card.tags]).lower()
                searchable = f"{title_tags} {card.hints.direction} {card.hints.approach}".lower()
                direct_title_hits = sum(1 for tok in tokens if tok in card.title.lower())
                title_hits = sum(1 for tok in tokens if tok in title_tags)
                body_hits = sum(1 for tok in tokens if tok in searchable)
                if body_hits > 0 and (has_local_signal or title_hits > 0):
                    score += body_hits * 5.0 + title_hits * 4.0 + direct_title_hits * 2.0
                elif not card.requires_active_quest and card.card_id not in triggered_card_ids and not (
                    card.requires_partner and (is_global_card or zone_matched)
                ):
                    score -= 3.0

            if score >= 2.0:
                scored_cards.append((score, card))

        scored_cards.sort(key=lambda item: (-item[0], item[1].chapter, item[1].card_id))
        top_cards = scored_cards[:card_limit]

        # 5. Match live drops / nearby POIs against query if provided
        query_matched_pois: list[MatchedPoi] = []
        if tokens:
            for item in [*poi_match.nearby_pois, *poi_match.nearby_live_interactables]:
                haystack = f"{item.name} {item.category} {item.summary or ''}".lower()
                if any(tok in haystack for tok in tokens):
                    query_matched_pois.append(item)

        if location:
            query_matched_pois = [location, *(p for p in query_matched_pois if p.poi_id != location.poi_id)]

        # 5b. Match unlocked elites / bosses from enemies.json (live alive hostiles first, then query mentions)
        unlocked_enemies = [
            enemy
            for enemy in pack.enemies
            if current_chapter is None or enemy.first_chapter <= current_chapter
        ]
        alive_by_kind: dict[str, list[dict[str, Any]]] = {}
        observer_pos = frame.pose.position if frame.pose else None
        coord_sys = frame.pose.coord_system if frame.pose else None
        observer_yaw = None
        if frame.pose:
            if frame.pose.camera and frame.pose.camera.yaw_deg is not None:
                observer_yaw = frame.pose.camera.yaw_deg
            else:
                observer_yaw = frame.pose.heading_yaw_deg

        if frame.entities and frame.entities.nearby_hostiles:
            for ent in frame.entities.nearby_hostiles:
                if ent.status == "dead" or (ent.health is not None and ent.health <= 0):
                    continue
                kname = (ent.name or "").strip().lower()
                if not kname:
                    continue
                rel_bearing: float | None = None
                dir_label: str | None = None
                if (
                    observer_pos is not None
                    and ent.position is not None
                    and observer_yaw is not None
                    and coord_sys is not None
                ):
                    rel_bearing = round(
                        compute_relative_bearing_deg(observer_pos, observer_yaw, ent.position, coord_sys),
                        1,
                    )
                    dir_label = bearing_to_direction_label(rel_bearing)
                alive_by_kind.setdefault(kname, []).append(
                    {
                        "distance_m": round(float(ent.distance), 2) if ent.distance is not None else None,
                        "health": ent.health,
                        "max_health": ent.max_health,
                        "relative_bearing_deg": rel_bearing,
                        "direction_label": dir_label,
                    }
                )
        for entries in alive_by_kind.values():
            entries.sort(key=lambda item: item["distance_m"] if item["distance_m"] is not None else 9999.0)

        matched_enemy_candidates: list[tuple[tuple[int, float, int, str], EnemyGuideEntry, str, dict[str, Any] | None]] = []
        for enemy in unlocked_enemies:
            zone_allowed = True
            if current_zone is not None:
                if enemy.zone_ids and not any(zones_match(current_zone, z, divisor) for z in enemy.zone_ids):
                    zone_allowed = False
                if zone_allowed and enemy.exclude_zone_ids and any(
                    zones_match(current_zone, z, divisor) for z in enemy.exclude_zone_ids
                ):
                    zone_allowed = False

            live_matches: list[dict[str, Any]] = []
            if zone_allowed:
                for kn in enemy.kind_names:
                    live_matches.extend(alive_by_kind.get(kn.lower(), []))
                if enemy.shared_kind_names and enemy.min_max_health is not None:
                    min_hp = float(enemy.min_max_health)
                    for skn in enemy.shared_kind_names:
                        for item in alive_by_kind.get(skn.lower(), []):
                            max_hp = item.get("max_health")
                            if max_hp is not None and not isinstance(max_hp, bool) and float(max_hp) >= min_hp:
                                live_matches.append(item)
            if live_matches:
                live_matches.sort(key=lambda item: item["distance_m"] if item["distance_m"] is not None else 9999.0)
                closest = dict(live_matches[0])
                closest["alive_count"] = len(live_matches)
                dist_val = float(closest["distance_m"]) if closest["distance_m"] is not None else 9999.0
                sort_key = (0, dist_val, 0 if enemy.tier == "boss" else 1, enemy.enemy_id)
                matched_enemy_candidates.append((sort_key, enemy, "live_nearby", closest))
                continue

            if tokens:
                enemy_haystack = " ".join([enemy.name, *enemy.aliases]).lower()
                if any(tok in enemy_haystack for tok in tokens):
                    sort_key = (1, 9999.0, 0 if enemy.tier == "boss" else 1, enemy.enemy_id)
                    matched_enemy_candidates.append((sort_key, enemy, "query", None))

        matched_enemy_candidates.sort(key=lambda item: item[0])
        serialized_enemies: list[dict[str, Any]] = [
            serialize_enemy_entry(
                enemy,
                hint_level,
                match_source=match_source,
                live_status=live_status,
            )
            for _, enemy, match_source, live_status in matched_enemy_candidates[:2]
        ]
        unlocked_enemies_catalog = [
            {
                "enemy_id": enemy.enemy_id,
                "name": enemy.name,
                "tier": enemy.tier,
                "aliases": enemy.aliases,
            }
            for enemy in unlocked_enemies
        ]

        # 6. Serialize with strict progressive hint slicing
        serialized_node = None
        if active_node is not None:
            serialized_node = {
                "node_id": active_node.node_id,
                "chapter": active_node.chapter,
                "title": active_node.title,
                "hints": _slice_hints(active_node.hints, hint_level),
                "missables": active_node.missables,
                "recommended_pois": [
                    p.model_dump(mode="json")
                    for p in poi_match.nearby_pois
                    if p.poi_id in active_node.recommended_poi_ids
                ],
                "source_ref": active_node.source_ref if hint_level == "walkthrough" else None,
            }

        serialized_cards = []
        for score, card in top_cards:
            card_payload: dict[str, Any] = {
                "card_id": card.card_id,
                "card_type": card.card_type,
                "chapter": card.chapter,
                "title": card.title,
                "relevance_score": round(score, 2),
                "hints": _slice_hints(card.hints, hint_level),
            }
            if hint_level == "walkthrough":
                card_payload["source_ref"] = card.source_ref
                if card.difficulty_variants:
                    card_payload["difficulty_variants"] = card.difficulty_variants
                    if difficulty and difficulty in card.difficulty_variants:
                        card_payload["matched_difficulty_note"] = card.difficulty_variants[difficulty]
            serialized_cards.append(card_payload)

        # 7. Build ready-to-render HudHint
        suggested_hint: HudHint | None = None
        target_poi: MatchedPoi | None = query_matched_pois[0] if query_matched_pois else None
        if target_poi is None and top_cards:
            best_card_id = top_cards[0][1].card_id
            for p in poi_match.nearby_pois:
                if p.ref_card_id == best_card_id:
                    target_poi = p
                    break
        if target_poi is None and serialized_node and serialized_node["recommended_pois"]:
            target_poi = MatchedPoi.model_validate(serialized_node["recommended_pois"][0])

        direction_deg = target_poi.relative_bearing_deg if target_poi else None
        poi_loc = ""
        if target_poi and target_poi.direction_label:
            vert = f" · {target_poi.vertical_label}" if target_poi.vertical_label else ""
            poi_loc = f"[{target_poi.name} · {target_poi.direction_label}{vert} · 约{round(target_poi.distance_m)}米] "
        if location:
            height = f" · {location.vertical_label}" if location.vertical_label else ""
            suggested_hint = HudHint(
                game_id=frame.game_id, hint_level=hint_level,
                title=f"{location.name} · {location.distance_m:.1f} 米{height}",
                body=location.summary, direction_deg=location.relative_bearing_deg, ttl_sec=12,
            )
        elif top_cards and (tokens or poi_match.triggered_pois):
            best_card = top_cards[0][1]
            body = _slice_hints(best_card.hints, hint_level).get(hint_level) or best_card.hints.direction
            if poi_loc:
                body = f"{poi_loc}{body}"
            suggested_hint = HudHint(
                game_id=frame.game_id,
                hint_level=hint_level,
                title=best_card.title,
                body=body,
                direction_deg=direction_deg,
                source_ref=best_card.source_ref if hint_level == "walkthrough" else None,
            )
        elif active_node is not None:
            body = _slice_hints(active_node.hints, hint_level).get(hint_level) or active_node.hints.direction
            if poi_loc:
                body = f"{poi_loc}{body}"
            suggested_hint = HudHint(
                game_id=frame.game_id,
                hint_level=hint_level,
                title=active_node.title,
                body=body,
                direction_deg=direction_deg,
                source_ref=active_node.source_ref if hint_level == "walkthrough" else None,
            )

        return {
            "game_id": frame.game_id,
            "chapter": current_chapter,
            "zone_id": poi_match.zone_id,
            "zone_display_name": poi_match.zone_display_name,
            "objective_text": frame.objective.current_text if frame.objective else None,
            "hint_level": hint_level,
            "query": query,
            "active_story_node": serialized_node,
            "matched_cards": serialized_cards,
            "matched_enemies": serialized_enemies,
            "unlocked_enemies_catalog": unlocked_enemies_catalog,
            "poi_match": poi_match.model_dump(mode="json"),
            "query_matched_pois": [p.model_dump(mode="json") for p in query_matched_pois],
            "location_target_id": location.poi_id if location else None,
            "suggested_hud_hint": suggested_hint.model_dump(mode="json") if suggested_hint else None,
        }
