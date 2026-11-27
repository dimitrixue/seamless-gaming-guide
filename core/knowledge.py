from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from core.adapter_base import GAMES_DIR
from core.interfaces import HintLevel
from core.models import HudHint, TelemetryFrame
from core.poi_matcher import MatchedPoi, PoiEntry, match_pois, zones_match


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
    difficulty_variants: dict[str, str] | None = None
    hints: ProgressiveHints
    source_ref: str | None = None


class KnowledgePackConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    game_id: str = Field(min_length=1)
    zone_group_divisor: int | None = None
    zone_names: dict[str, str] = Field(default_factory=dict)


class _LoadedPack:
    def __init__(
        self,
        config: KnowledgePackConfig,
        story_nodes: list[StoryNode],
        cards: list[KnowledgeCard],
        pois: list[PoiEntry],
    ) -> None:
        self.config = config
        self.story_nodes = story_nodes
        self.cards = cards
        self.pois = pois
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
    if not isinstance(qp, dict):
        return set()
    active: set[str] = set()
    for order in qp.get("orders") or []:
        if not isinstance(order, dict):
            continue
        phase = str(order.get("phase_name") or "").lower()
        if phase in ("", "inprogress", "start"):
            qid = order.get("quest_id")
            if qid is not None:
                active.add(str(qid))
    return active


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

        pack = _LoadedPack(config=config, story_nodes=story_nodes, cards=cards, pois=pois)
        self._cache[game_id] = pack
        return pack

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
        current_chapter = frame.region.chapter if frame.region and isinstance(frame.region.chapter, int) else None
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
        poi_match = match_pois(
            frame=frame,
            pois=pack.pois,
            zone_names=pack.config.zone_names,
            zone_group_divisor=divisor,
        )

        # 3. Active story node match
        active_node: StoryNode | None = None
        for node in unlocked_nodes:
            if current_chapter is not None and node.chapter != current_chapter:
                continue
            if current_obj_id is not None and any(str(oid) == str(current_obj_id) for oid in node.objective_ids):
                active_node = node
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

        scored_cards: list[tuple[float, KnowledgeCard]] = []
        for card in unlocked_cards:
            score = 0.0
            if current_chapter is not None and card.chapter == current_chapter:
                score += 1.5
            if card.card_id in triggered_card_ids:
                score += 6.0
            elif card.card_id in nearby_card_ids:
                score += 2.5

            if current_zone is not None and any(zones_match(current_zone, z, divisor) for z in card.zone_ids):
                score += 2.0
            if any(ek.lower() in active_enemy_names for ek in card.enemy_kinds):
                score += 4.0
            if any(str(qid) in active_quests for qid in card.quest_ids):
                score += 1.0

            if tokens:
                title_tags = " ".join([card.title, *card.tags]).lower()
                searchable = f"{title_tags} {card.hints.direction} {card.hints.approach}".lower()
                title_hits = sum(1 for tok in tokens if tok in title_tags)
                body_hits = sum(1 for tok in tokens if tok in searchable)
                if body_hits > 0:
                    score += body_hits * 5.0 + title_hits * 4.0
                elif card.card_id not in triggered_card_ids:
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
        if top_cards and (tokens or poi_match.triggered_pois):
            best_card = top_cards[0][1]
            body = _slice_hints(best_card.hints, hint_level).get(hint_level) or best_card.hints.direction
            if target_poi and target_poi.direction_label:
                body = f"[{target_poi.name} · {target_poi.direction_label} · {target_poi.distance_m}m] {body}"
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
            if target_poi and target_poi.direction_label:
                body = f"[{target_poi.name} · {target_poi.direction_label} · {target_poi.distance_m}m] {body}"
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
            "poi_match": poi_match.model_dump(mode="json"),
            "query_matched_pois": [p.model_dump(mode="json") for p in query_matched_pois],
            "suggested_hud_hint": suggested_hint.model_dump(mode="json") if suggested_hint else None,
        }
