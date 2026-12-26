from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import time
from typing import Any, AsyncIterator, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.adapter_base import BaseGameAdapter, discover_manifests
from core.interfaces import GuideRequest, HintLevel, LocalAdvisory, guide_scope
from core.knowledge import FileKnowledgeEngine, _tokenize_query
from core.llm_client import OpenAICompatibleLlmClient
from core.models import HudHint, TelemetryFrame
from core.poi_matcher import SpatialAnchor, render_inline_spatial_text
from core.screen_capture import CapturedFrame, ScreenCaptureService


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CORRECTIONS_LOG = REPO_ROOT / "data" / "runtime" / "corrections.jsonl"

_VISUAL_CUE_KEYWORDS = (
    "画面",
    "屏幕",
    "眼前",
    "面前",
    "看到",
    "看见",
    "帮我看",
    "看下",
    "看看",
    "长什么样",
    "符号",
    "图案",
    "密码",
    "截屏",
    "截图",
    "图片",
    "这张图",
    "screen",
    "look at",
    "on screen",
    "in front of me",
    "what is this",
    "screenshot",
)

_SYSTEM_PROMPT = """\
You are "引路人 (Seamless Gaming Guide)", an anti-spoiler, low-latency real-time co-pilot for single-player games.

Strict rules (MUST obey every single one):
1. ZERO UNINTENDED SPOILERS:
   - Ground your answer ONLY in the provided telemetry summary, unlocked knowledge context, and (if attached) the current single screenshot.
   - NEVER reveal future chapters, unvisited areas, later bosses, or plot twists that are NOT present in the unlocked knowledge context.
   - If the player asks for spoilers about a future chapter or area outside the unlocked context, politely refuse to spoil future content and redirect them back to their current objective/region.
2. STRICT 3-TIER INCREMENTAL DISCLOSURE (match requested `hint_level` exactly, ZERO overlap across tiers):
   - `direction` (L1 · Macro Route · **1 sentence, <= 40 Chinese chars**): State ONLY the immediate destination or exit from the player's current spot. NO combat tactics, NO puzzle solutions, do NOT name exact uncollected key items/mechanisms if avoidable, NO numbered lists, and do NOT embed `{{loc:<poi_id>}}` pinpoint placeholders in L1 `body` (set `target_poi_id` so the HUD compass indicates macro direction). `source_ref` MUST be `null`.
   - `approach` (L2 · Tactical / Puzzle Core · **<= 80 Chinese chars**): Reveal ONLY the core puzzle mechanism OR 1-2 concise tactical/skip choices, embedding `{{loc:<poi_id>}}` for key items/landmarks from `poi_match`. ZERO OVERLAP WITH L1/L3: Do NOT repeat L1's macro travel sentence, do NOT write chronological multi-step sequences (save step order for L3), and NEVER recite keyboard/controller keybindings unless the player explicitly asked about controls. `source_ref` MUST be `null`.
   - `walkthrough` (L3 · Imperative Action Steps · **2-4 short numbered steps, <= 35 Chinese chars per step**): Output ONLY direct action commands (`1. ...\n2. ...\n3. ...`) with `{{loc:<poi_id>}}` and `source_ref`. ZERO OVERLAP WITH L2: Do NOT re-explain why a mechanism works or write long safe-vs-rush essays, and NEVER pad with generic exploration filler ("check side paths / inspect doors / finish looting before leaving").
3. SPATIAL & DIRECTION GROUNDING (REAL-TIME TOKENS):
   - NEVER write raw 3D coordinates `(x, y, z)` or numeric degree angles (`°` / `度`) anywhere in `title` or `body`.
   - NEVER copy unanchored player-relative directions (`左前方`, `右前方`, `正前方`, `左后方`, `右后方`, `左侧`, `右侧`) from static `story_node` or `matched_cards` text (static guides assume one entry angle and conflict with the player's actual facing).
   - ALL player-relative directions MUST come strictly from live 3D `poi_match` / `{{loc:<poi_id>}}` telemetry bearings; when describing a landmark without a live `poi_match` anchor, use world-frame compass or landmark-anchored wording (e.g., `广场北侧高塔旁的双层屋`).
   - In `approach` (L2) and `walkthrough` (L3), whenever indicating where a landmark, door, puzzle, or key item from `poi_match` is located, embed its live placeholder `{{loc:<poi_id>}}` directly inside `body` (e.g., `先拾取关隘大门摇柄 {{loc:live:119246400}} ，再返回机关处 {{loc:poi_gate}} 开门。`). The host updates `{{loc:...}}` in real time as the player moves or turns!
   - Do NOT invent static compass directions or distances for known POIs when `{{loc:<poi_id>}}` applies, and NEVER leak pinpoint `{{loc:<poi_id>}}` into `direction` (L1).
   - Set `"target_poi_id"` to the `poi_id` of the primary target POI/interactable from `poi_match` if pointing toward a target, else `null`. Keep `"direction_deg": null`.
4. PLAYER CORRECTION OVERRIDES EVERYTHING:
   - If `[PLAYER CORRECTION - HIGHEST PRIORITY]` is present, unconditionally trust the player's stated location, progress, or situation over potentially stale telemetry or story node info.
5. ON-DEMAND SCREEN PERCEPTION:
   - If no screenshot is attached yet and the question genuinely depends on inspecting visual details missing from telemetry/knowledge, set `"need_screen": true` and explain briefly in `"screen_reason"`. Otherwise set `"need_screen": false`.
   - If a screenshot IS attached, inspect it carefully and directly answer the visual question, combining it with unlocked knowledge.
6. 4-WAY SEPARATION (SURVIVAL/SKIP ONLY IN MAIN BODY, ZERO SUPPLY CLUTTER):
   - Your main `body` MUST focus ONLY on survival, story progression, routing, puzzle/key items, and viable skip/cheese routes to bypass elites or bosses when possible.
   - Do NOT mention picking up ordinary herbs, sprays, grenades, ammo, gunpowder, or collectibles inside `body` (unless the player explicitly asked where an item is) — the host displays those automatically in dedicated live missable/collectible panels.
   - If you visually spot any elite/boss from `unlocked_enemies_catalog` in the attached screenshot (or it is clearly in active combat) and it is not already in `matched_enemies`, add its `enemy_id` to `"detected_enemy_ids"`.
   - Whenever an enemy is in `matched_enemies` OR added to `"detected_enemy_ids"`, the host renders a separate dedicated Elite/Boss Tactics panel (`enemy_tactics`) for killing them. Do NOT repeat detailed elite/boss attack patterns or weak points inside `body`, and set `"missables": []`.
7. IGNORE DEBUG OVERLAYS & OBEY MECHANIC CONSTRAINTS:
   - If any modding/developer debug overlays, warp/chapter-switcher panels, or FPS counters appear in a screenshot, completely ignore them: NEVER tell the player to close debug panels and NEVER read stage/chapter IDs from on-screen debug UI; always trust `[TELEMETRY SUMMARY]`.
   - Strictly obey mechanic constraints in `matched_cards` (especially companion/ally command mechanics): NEVER invent unsupported "wait in place / stay at a fixed spot / hide behind arbitrary props" commands if an unlocked mechanic card states only follow-spacing modes or designated interactive hiding spots exist.

Output strictly ONE valid JSON object (no markdown fences, no extra prose) with exact keys:
{
  "title": "Short 4-16 char HUD title in Chinese (NO coordinates or degrees)",
  "body": "Concise guidance in Chinese using {{loc:<poi_id>}} placeholders for known POIs",
  "target_poi_id": null or "poi_id from poi_match",
  "direction_deg": null,
  "need_screen": false or true,
  "screen_reason": null or short string,
  "detected_enemy_ids": ["optional enemy_id strings from unlocked_enemies_catalog if visually spotted in the attached screenshot or actively fought, else []"],
  "missables": ["optional special story missable reminders from unlocked context, max 2"],
  "follow_up_prompt": null or short prompt offering next hint tier if needed,
  "source_ref": null or string (ONLY non-null when hint_level == "walkthrough")
}
"""


class EnemyTacticCard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enemy_id: str | None = None
    name: str
    tier: Literal["elite", "boss"] = "elite"
    status_tag: str | None = None
    weak_points: list[str] = Field(default_factory=list)
    attack_patterns: list[str] = Field(default_factory=list)
    recommended_tools: list[str] = Field(default_factory=list)
    strategy: str
    source_ref: str | None = None


class GuideAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    game_id: str
    session_id: str
    hint_level: HintLevel
    hud_hint: HudHint
    body_template: str | None = None
    target_poi_id: str | None = None
    spatial_anchors: dict[str, SpatialAnchor] = Field(default_factory=dict)
    used_screen: bool = False
    screen_trigger_reason: str | None = None
    need_screen_requested: bool = False
    capture_info: dict[str, Any] | None = None
    missables: list[str] = Field(default_factory=list)
    enemy_tactics: list[EnemyTacticCard] = Field(default_factory=list)
    follow_up_prompt: str | None = None
    correction_applied: bool = False
    fallback_used: bool = False
    fallback_reason: str | None = None
    llm_metrics: dict[str, Any] = Field(default_factory=dict)
    context_summary: dict[str, Any] = Field(default_factory=dict)


class ProgressiveTierItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hud_hint: HudHint
    body_template: str | None = None
    missables: list[str] = Field(default_factory=list)
    enemy_tactics: list[EnemyTacticCard] = Field(default_factory=list)
    follow_up_prompt: str | None = None


class ProgressiveBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    game_id: str
    session_id: str
    tiers: dict[HintLevel, ProgressiveTierItem]
    target_poi_id: str | None = None
    spatial_anchors: dict[str, SpatialAnchor] = Field(default_factory=dict)
    used_screen: bool = False
    screen_trigger_reason: str | None = None
    capture_info: dict[str, Any] | None = None
    correction_applied: bool = False
    fallback_used: bool = False
    fallback_reason: str | None = None
    llm_metrics: dict[str, Any] = Field(default_factory=dict)
    context_summary: dict[str, Any] = Field(default_factory=dict)


_BUNDLE_SYSTEM_PROMPT = """\
You are "引路人 (Seamless Gaming Guide)", an anti-spoiler, low-latency real-time co-pilot for single-player games.

Generate ALL THREE progressive hint tiers (`direction`, `approach`, `walkthrough`) in ONE JSON response based ONLY on the provided telemetry, unlocked knowledge context, and (if attached) single screenshot:
1. ZERO UNINTENDED SPOILERS: Never reveal future chapters, unvisited areas, or content outside the unlocked context.
2. STRICT 3-TIER INCREMENTAL SEPARATION (ZERO overlap across L1/L2/L3):
   - `direction` (L1 · Macro Route · **1 sentence, <= 40 Chinese chars**): State ONLY the immediate destination or exit from the player's current spot. NO combat tactics, NO puzzle solutions, do NOT spoil exact uncollected key item names if avoidable, NO numbered steps, and NO `{{loc:<poi_id>}}` pinpoint placeholders in L1 `body`.
   - `approach` (L2 · Tactical / Puzzle Core · **<= 80 Chinese chars**): Reveal ONLY the core puzzle mechanism OR 1-2 concise tactical/skip choices; MUST embed `{{loc:<poi_id>}}` for any key item, puzzle, or landmark from `poi_match`. ZERO OVERLAP: Do NOT repeat L1's macro travel sentence, do NOT write chronological multi-step lists (save step order for L3), and NEVER recite keyboard/controller keybindings unless explicitly asked.
   - `walkthrough` (L3 · Imperative Action Steps · **2-4 short numbered steps, <= 35 Chinese chars per step**): Output ONLY direct action commands (`1. ...\n2. ...\n3. ...`) using `{{loc:<poi_id>}}` and `source_ref`. ZERO OVERLAP: Do NOT re-explain why a mechanism works or repeat L2's option prose, and NEVER pad with generic exploration filler ("check side paths / inspect doors / finish looting before leaving").
3. SPATIAL GROUNDING (REAL-TIME TOKENS): NEVER output raw 3D coordinates `(x, y, z)` or numeric degree angles (`°` / `度`) anywhere in `title` or `body`. NEVER copy unanchored player-relative directions (`左前方`, `右前方`, `正前方`, `左后方`, `右后方`, `左侧`, `右侧`) from static `story_node` or `matched_cards` text (static guides assume one entry angle and may contradict the player's actual facing). ALL player-relative directions MUST come strictly from live 3D `poi_match` / `{{loc:<poi_id>}}` telemetry bearings; without a live `poi_match` anchor, use world-frame compass or landmark-anchored wording (e.g., `广场北侧高塔旁的双层屋`). In `approach` (L2) and `walkthrough` (L3), whenever indicating the location of a landmark, puzzle, or key item from `poi_match`, embed its live placeholder `{{loc:<poi_id>}}` inside `body` (e.g., `先去拾取关隘大门摇柄 {{loc:live:119246400}} ，再回到机关处。`) so the HUD updates its arrow & distance in real time. Keep `direction` (L1) macro-only without `{{loc:<poi_id>}}`. Set `"target_poi_id"` to the primary target's `poi_id` from `poi_match` if applicable, and leave `"direction_deg": null`.
4. PLAYER CORRECTION OVERRIDES EVERYTHING if `[PLAYER CORRECTION - HIGHEST PRIORITY]` is present.
5. 4-WAY SEPARATION (SURVIVAL/SKIP ONLY IN MAIN BODY, ZERO SUPPLY CLUTTER):
   - Keep `direction`/`approach`/`walkthrough` `body` focused ONLY on survival, story progression, routing, puzzle/key items, and viable skip/cheese routes to bypass elites or bosses when possible.
   - Do NOT tell the player to pick up ordinary herbs, sprays, grenades, ammo, gunpowder, or collectibles inside `body` — dedicated missable/collectible panels handle those live.
   - If you visually spot any elite/boss from `unlocked_enemies_catalog` in the attached screenshot (or it is clearly in active combat) and it is not already in `matched_enemies`, include its `enemy_id` in `"detected_enemy_ids"`.
   - Whenever an enemy is in `matched_enemies` OR added to `"detected_enemy_ids"`, the host displays a dedicated Elite/Boss panel (`enemy_tactics`) for killing them. Keep `body` WITHOUT detailed elite/boss attack patterns or weak points, and set `"missables": []`.
6. IGNORE DEBUG OVERLAYS & OBEY MECHANIC CONSTRAINTS:
   - Completely ignore any modding/developer debug overlays, warp/chapter-switcher panels, or FPS counters visible in a screenshot: NEVER tell the player to close debug panels and NEVER read stage/chapter IDs from on-screen debug UI; always trust `[TELEMETRY SUMMARY]`.
   - Strictly obey mechanic constraints in `matched_cards` (especially companion/ally command mechanics): NEVER invent unsupported "wait in place / stay at a fixed spot / hide behind arbitrary props" commands if an unlocked mechanic card states only follow-spacing modes or designated interactive hiding spots exist.

Output strictly ONE valid JSON object (no markdown fences) with exact keys:
{
  "target_poi_id": null or "poi_id from poi_match",
  "direction_deg": null,
  "detected_enemy_ids": ["optional enemy_id strings from unlocked_enemies_catalog if visually spotted in the attached screenshot or actively fought, else []"],
  "missables": ["max 2 concise story missable reminders from unlocked context"],
  "direction": {"title": "short Chinese title (NO degrees/coords)", "body": "L1 macro direction/search-area text ONLY (NO {{loc:...}}, NO exact key-item spoilers)"},
  "approach": {"title": "short Chinese title (NO degrees/coords)", "body": "L2 key-item + tactical/skip approach text (MUST include {{loc:<poi_id>}} for any key item/landmark from poi_match)"},
  "walkthrough": {"title": "short Chinese title (NO degrees/coords)", "body": "L3 numbered walkthrough text using {{loc:<poi_id>}}", "source_ref": null or string}
}
"""


_COORD_PAREN_RE = re.compile(
    r"[（(]\s*(?:坐标|位置|pos(?:ition)?|coord)?\s*约?\s*-?\d+(?:\.\d+)?\s*[,，]\s*-?\d+(?:\.\d+)?\s*[,，]\s*-?\d+(?:\.\d+)?\s*[)）]",
    re.IGNORECASE,
)
_COORD_INLINE_RE = re.compile(
    r"(?:坐标|位置)(?:为|约|在)?\s*[:：]?\s*-?\d+(?:\.\d+)?\s*[,，]\s*-?\d+(?:\.\d+)?\s*[,，]\s*-?\d+(?:\.\d+)?",
    re.IGNORECASE,
)
_DEG_PAREN_RE = re.compile(r"[（(]\s*约?\s*[+-]?\d+(?:\.\d+)?\s*(?:°|度)\s*[)）]")
_DEG_INLINE_RE = re.compile(r"(?:约\s*)?[+-]?\d+(?:\.\d+)?\s*°\s*的?")


def _sanitize_spatial_text(text: str) -> str:
    """Remove raw XYZ coordinate tuples and numeric degree angles from player-facing text."""
    if not text:
        return text
    cleaned = _COORD_PAREN_RE.sub("", text)
    cleaned = _COORD_INLINE_RE.sub("", cleaned)
    cleaned = _DEG_PAREN_RE.sub("", cleaned)
    cleaned = _DEG_INLINE_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([，。、；！])", r"\1", cleaned)
    return cleaned.strip()


def _sanitize_poi_for_prompt(poi: Any) -> Any:
    if not isinstance(poi, dict):
        return poi
    cleaned: dict[str, Any] = {
        "poi_id": poi.get("poi_id"),
        "name": poi.get("name"),
        "category": poi.get("category"),
        "distance_m": round(float(poi["distance_m"])) if isinstance(poi.get("distance_m"), (int, float)) else poi.get("distance_m"),
        "direction_label": poi.get("direction_label"),
        "vertical_label": poi.get("vertical_label"),
        "in_trigger_zone": poi.get("in_trigger_zone"),
    }
    if poi.get("summary"):
        cleaned["summary"] = poi["summary"]
    return {k: v for k, v in cleaned.items() if v is not None}


def _sanitize_poi_match_for_prompt(
    poi_match: Any,
    *,
    progression_kinds: set[str] | None = None,
    query_tokens: list[str] | None = None,
) -> Any:
    if not isinstance(poi_match, dict):
        return poi_match
    prog_kinds = progression_kinds or {"key_item", "puzzle"}
    q_tokens = [tok.lower() for tok in (query_tokens or []) if tok]

    def _keep_live(poi: Any) -> bool:
        if not isinstance(poi, dict):
            return False
        cat = str(poi.get("category") or "").strip().lower()
        if cat in prog_kinds:
            return True
        name = str(poi.get("name") or "").lower()
        return bool(q_tokens and any(tok in name for tok in q_tokens))

    return {
        "zone_id": poi_match.get("zone_id"),
        "zone_display_name": poi_match.get("zone_display_name"),
        "triggered_pois": [_sanitize_poi_for_prompt(p) for p in (poi_match.get("triggered_pois") or [])],
        "nearby_pois": [_sanitize_poi_for_prompt(p) for p in (poi_match.get("nearby_pois") or [])[:6]],
        "nearby_live_interactables": [
            _sanitize_poi_for_prompt(p)
            for p in (poi_match.get("nearby_live_interactables") or [])
            if _keep_live(p)
        ],
    }


_LOC_PLACEHOLDER_SCAN_RE = re.compile(r"\{\{loc:([^}]+)\}\}")


def _collect_spatial_anchors(
    context: dict[str, Any],
    frame: TelemetryFrame | None,
    *,
    progression_kinds: set[str] | None = None,
    query_tokens: list[str] | None = None,
) -> dict[str, SpatialAnchor]:
    anchors: dict[str, SpatialAnchor] = {}
    prog_kinds = progression_kinds or {"key_item", "puzzle"}
    q_tokens = [tok.lower() for tok in (query_tokens or []) if tok]

    live_entity_id_by_poi: dict[str, str | int | None] = {}
    if frame is not None and frame.entities and frame.entities.nearby_interactables:
        for idx, ent in enumerate(frame.entities.nearby_interactables):
            live_entity_id_by_poi[f"live:{ent.id or idx}"] = ent.id

    poi_match = context.get("poi_match")
    if not isinstance(poi_match, dict):
        return anchors
    for key in ("triggered_pois", "nearby_pois", "nearby_live_interactables"):
        for item in poi_match.get(key) or []:
            if not isinstance(item, dict):
                continue
            if key == "nearby_live_interactables":
                cat = str(item.get("category") or "").strip().lower()
                name = str(item.get("name") or "").lower()
                explicitly_queried = bool(q_tokens and any(tok in name for tok in q_tokens))
                if cat not in prog_kinds and not explicitly_queried:
                    continue
            pid = str(item.get("poi_id") or "").strip()
            pos = item.get("position")
            if not pid or not isinstance(pos, dict) or pid in anchors:
                continue
            src = "live_entity" if item.get("source") == "live_entity" else "static_poi"
            anchors[pid] = SpatialAnchor.model_validate(
                {
                    "poi_id": pid,
                    "name": str(item.get("name") or pid),
                    "source": src,
                    "entity_id": live_entity_id_by_poi.get(pid) if src == "live_entity" else None,
                    "zone_id": str(item["zone_id"]) if item.get("zone_id") is not None else None,
                    "position": pos,
                    "trigger_radius": 2.5 if src == "live_entity" else 6.0,
                }
            )
    return anchors


_LOC_INLINE_STRIP_RE = re.compile(r"[ \t]*\{\{loc:[^}]+\}\}[ \t]*")


def _strip_loc_placeholders(text: str) -> str:
    """Remove {{loc:...}} placeholders for L1 macro guidance so pinpoint spoilers are never leaked."""
    if not text:
        return ""
    cleaned = _LOC_INLINE_STRIP_RE.sub(" ", text)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([，。、；！》）】])", r"\1", cleaned)
    return cleaned.strip()


def _ensure_approach_loc_placeholder(
    body_tpl: str,
    anchors: dict[str, SpatialAnchor],
    target_poi_id: str | None,
) -> str:
    """Guarantee L2 (approach) includes a live {{loc:...}} token for key items/objectives if available."""
    if not body_tpl or not anchors:
        return body_tpl
    if _LOC_PLACEHOLDER_SCAN_RE.search(body_tpl):
        return body_tpl

    anchor: SpatialAnchor | None = None
    if target_poi_id and target_poi_id in anchors and anchors[target_poi_id].source == "live_entity":
        anchor = anchors[target_poi_id]
    if anchor is None:
        for cand in anchors.values():
            if cand.source == "live_entity":
                anchor = cand
                break
    if anchor is None and target_poi_id and target_poi_id in anchors:
        anchor = anchors[target_poi_id]
    if anchor is None:
        return body_tpl

    token = f"{{{{loc:{anchor.poi_id}}}}}"
    if anchor.name and anchor.name in body_tpl:
        idx = body_tpl.find(anchor.name)
        end_idx = idx + len(anchor.name)
        injected = f"{body_tpl[:end_idx]} {token} {body_tpl[end_idx:]}"
        injected = re.sub(r"[ \t]{2,}", " ", injected)
        return injected.strip()
    if anchor.source == "live_entity":
        base = body_tpl.rstrip()
        if base.endswith(("。", "！", "!", ".", "；", ";")):
            return f"{base[:-1]}（{anchor.name} {token}）{base[-1]}"
        return f"{base}（{anchor.name} {token}）"
    return body_tpl


def _select_referenced_anchors(
    anchors: dict[str, SpatialAnchor],
    texts: list[str],
    target_poi_id: str | None,
) -> dict[str, SpatialAnchor]:
    referenced: set[str] = set()
    if target_poi_id and target_poi_id in anchors:
        referenced.add(target_poi_id)
    for txt in texts:
        for m in _LOC_PLACEHOLDER_SCAN_RE.finditer(txt):
            pid = m.group(1).strip()
            if pid in anchors:
                referenced.add(pid)
    return {pid: anchors[pid] for pid in referenced}


def _resolve_target_poi_id(
    parsed: dict[str, Any],
    anchors: dict[str, SpatialAnchor],
    texts: list[str],
) -> str | None:
    raw_pid = str(parsed.get("target_poi_id") or "").strip()
    if raw_pid and raw_pid in anchors:
        return raw_pid
    for txt in texts:
        for m in _LOC_PLACEHOLDER_SCAN_RE.finditer(txt):
            pid = m.group(1).strip()
            if pid in anchors:
                return pid
    return None


def _sanitize_matched_enemies_for_prompt(matched_enemies: Any) -> Any:
    if not isinstance(matched_enemies, list):
        return matched_enemies
    cleaned_list: list[Any] = []
    for item in matched_enemies:
        if not isinstance(item, dict):
            cleaned_list.append(item)
            continue
        copied = dict(item)
        live = copied.get("live_status")
        if isinstance(live, dict):
            copied["live_status"] = {
                k: live[k]
                for k in ("health", "max_health")
                if live.get(k) is not None
            }
        cleaned_list.append(copied)
    return cleaned_list


def _sanitize_story_node_for_prompt(node: Any) -> Any:
    if not isinstance(node, dict):
        return node
    copied = dict(node)
    if isinstance(copied.get("recommended_pois"), list):
        copied["recommended_pois"] = [_sanitize_poi_for_prompt(p) for p in copied["recommended_pois"]]
    return copied


def _resolve_direction_deg(parsed: dict[str, Any], context: dict[str, Any]) -> float | None:
    target_poi_id = str(parsed.get("target_poi_id") or "").strip()
    if target_poi_id:
        poi_match = context.get("poi_match")
        if isinstance(poi_match, dict):
            for key in ("triggered_pois", "nearby_pois", "nearby_live_interactables"):
                for item in poi_match.get(key) or []:
                    if isinstance(item, dict) and str(item.get("poi_id") or "") == target_poi_id:
                        deg = item.get("relative_bearing_deg")
                        if isinstance(deg, (int, float)) and not isinstance(deg, bool):
                            return float(deg)
    raw_dir = parsed.get("direction_deg")
    if isinstance(raw_dir, (int, float)) and not isinstance(raw_dir, bool):
        return float(raw_dir)
    if isinstance(context.get("suggested_hud_hint"), dict):
        sug_dir = context["suggested_hud_hint"].get("direction_deg")
        if isinstance(sug_dir, (int, float)) and not isinstance(sug_dir, bool):
            return float(sug_dir)
    return None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError(f"Could not parse JSON object from LLM output: {text[:200]}")


_VOICE_FILTERED_EXT_KEYS = {
    "local_advisory",
    "guide_scope",
    "quest_progress",
    "files_summary",
    "collectibles",
    "collected_item_ids",
    "source_session",
    "collection_status",
    "voice_reminder",
}
_VOICE_FILTERED_EXT_PREFIXES = (
    "guidance_",
    "hud_",
    "waypoint_",
    "debug_",
    "raw_",
)
_VOICE_FILTERED_EXT_SUFFIXES = ("_path", "_dir", "_file", "_error")


def _compact_voice_item(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k in (
        "name",
        "ammo_loaded",
        "ammo_max",
        "ammo_disp",
        "ammo_in_case",
        "ammo_total",
        "count",
        "quantity",
        "durability",
        "damaged",
        "game_rank",
        "order_count",
    ):
        if k in item and item[k] is not None:
            out[k] = item[k]
    return out


def _summarize_voice_extensions(extensions: dict[str, Any] | None) -> dict[str, Any]:
    """Extract compact, game-agnostic tactical fields for real-time voice prompts."""
    if not extensions:
        return {}
    summary: dict[str, Any] = {}
    seen_weapon_names: set[str] = set()

    cw = extensions.get("current_weapon")
    if isinstance(cw, dict) and cw.get("name"):
        compact = _compact_voice_item(cw)
        if compact:
            summary["current_weapon"] = compact
            seen_weapon_names.add(str(cw["name"]).strip().lower())
    elif isinstance(cw, str) and cw.strip():
        summary["current_weapon"] = cw.strip()
        seen_weapon_names.add(cw.strip().lower())

    eq = extensions.get("equipped_weapons")
    if isinstance(eq, list):
        eq_names = [
            str(x.get("name") if isinstance(x, dict) else x).strip()
            for x in eq[:6]
            if (isinstance(x, dict) and x.get("name")) or (isinstance(x, str) and x.strip())
        ]
        if eq_names:
            summary["equipped_weapons"] = eq_names

    weapons = extensions.get("weapons")
    if isinstance(weapons, list):
        w_items = []
        for item in weapons[:10]:
            if isinstance(item, dict) and item.get("name"):
                w_items.append(_compact_voice_item(item))
                seen_weapon_names.add(str(item["name"]).strip().lower())
            elif isinstance(item, str) and item.strip():
                w_items.append({"name": item.strip()})
                seen_weapon_names.add(item.strip().lower())
        if w_items:
            summary["weapons"] = w_items

    inv = extensions.get("inventory")
    if isinstance(inv, list):
        inv_items = []
        for item in inv[:12]:
            if isinstance(item, dict) and item.get("name"):
                nm = str(item["name"]).strip()
                if nm.lower() in seen_weapon_names:
                    continue
                inv_items.append(_compact_voice_item(item))
        if inv_items:
            summary["inventory"] = inv_items

    low_sup = extensions.get("low_supply_kinds")
    if isinstance(low_sup, list) and low_sup:
        summary["low_supply_kinds"] = [str(x) for x in low_sup[:6] if x]

    p_state = extensions.get("player_state")
    if isinstance(p_state, dict):
        active_states = [str(k) for k, v in p_state.items() if v is True]
        if active_states:
            summary["active_player_states"] = active_states[:8]

    handled = {
        "current_weapon",
        "equipped_weapons",
        "weapons",
        "inventory",
        "low_supply_kinds",
        "player_state",
    }
    for key, val in extensions.items():
        if val is None or key in handled or key in _VOICE_FILTERED_EXT_KEYS:
            continue
        if key.startswith(_VOICE_FILTERED_EXT_PREFIXES) or key.endswith(_VOICE_FILTERED_EXT_SUFFIXES):
            continue
        if isinstance(val, (str, int, float, bool)):
            if isinstance(val, str) and len(val) > 200:
                summary[key] = val[:200]
            else:
                summary[key] = val
        elif isinstance(val, dict):
            if "name" in val:
                summary[key] = _compact_voice_item(val)
            else:
                compact = {
                    k: v
                    for k, v in list(val.items())[:8]
                    if isinstance(v, (str, int, float, bool))
                }
                if compact:
                    summary[key] = compact
    return summary


_VOICE_SYSTEM_PROMPT = """\
You are "引路人 (Voice Co-Pilot)", a concise, anti-spoiler, real-time voice assistant for live gameplay.

Strict voice rules:
1. ZERO SPOILERS: Ground answers ONLY in `[TELEMETRY SUMMARY]`, `[UNLOCKED CONTEXT]`, `[RECENT HUD GUIDE SHOWN TO PLAYER (Alt+G)]`, and any attached single screenshot. Never reveal future chapters or unvisited areas.
2. CHECK LIVE STATE FIRST: Inspect `current_weapon`, `weapons`, `inventory`, `triggered_pois`, and `nearby_interactables`. Never tell the player to pick up weapons or trigger steps they ALREADY hold or reached—tell them the immediate NEXT action.
3. VOICE-FRIENDLY BREVITY (pure spoken Chinese, NO markdown, NO bullet lists, NO coordinates, NO degree symbols):
   - If `session.in_combat` is `true`: STRICTLY **1-2 short sentences (35-45 Chinese chars)** stating the immediate action + cover/exit/retreat.
   - Otherwise: **2-3 short sentences (60-80 Chinese chars)** aligned to requested hint depth (`approach` by default, `direction` if asked not to spoil, `walkthrough` if asked step-by-step).
4. ON-DEMAND SCREEN CAPTURE:
   - If no screenshot is attached AND visual inspection is strictly needed to answer accurately (e.g. door lock, visual puzzle, blocked path, what is on screen), output the exact token `[NEED_SCREEN]` at the very start and STOP immediately.
"""


def _summarize_extensions(extensions: dict[str, Any] | None) -> dict[str, Any]:
    if not extensions:
        return {}
    summary: dict[str, Any] = {}
    for key, val in extensions.items():
        if val is None or key in ("local_advisory", "guide_scope") or key.startswith("guidance_"):
            continue
        if isinstance(val, (str, int, float, bool)):
            summary[key] = val
        elif isinstance(val, dict):
            if "name" in val:
                summary[key] = {k: v for k, v in val.items() if k in ("name", "ammo_loaded", "ammo_disp", "ammo_in_case", "game_rank", "order_count")}
            else:
                compact = {
                    k: v
                    for k, v in list(val.items())[:8]
                    if isinstance(v, (str, int, float, bool))
                }
                if compact:
                    summary[key] = compact
                elif "order_count" in val:
                    summary[key] = {"order_count": val.get("order_count")}
        elif isinstance(val, list):
            names = [
                item.get("name")
                for item in val[:12]
                if isinstance(item, dict) and item.get("name")
            ]
            if names:
                summary[key] = names
            else:
                summary[key] = f"list({len(val)})"
    return summary


def _summarize_frame(
    frame: TelemetryFrame | None,
    *,
    progression_kinds: set[str] | None = None,
    query_tokens: list[str] | None = None,
) -> dict[str, Any] | None:
    if frame is None:
        return None
    entities = frame.entities
    hostiles_summary: list[dict[str, Any]] = []
    if entities and entities.nearby_hostiles:
        for enemy in entities.nearby_hostiles[:6]:
            hostiles_summary.append(
                {
                    "name": enemy.name,
                    "distance": enemy.distance,
                    "health": enemy.health,
                    "max_health": enemy.max_health,
                    "status": enemy.status,
                }
            )
    prog_kinds = progression_kinds or {"key_item", "puzzle"}
    q_tokens = [tok.lower() for tok in (query_tokens or []) if tok]
    interactables_summary: list[dict[str, Any]] = []
    if entities and entities.nearby_interactables:
        for item in entities.nearby_interactables:
            kind = str(item.kind or "").strip().lower()
            name_low = str(item.name or "").lower()
            if kind in prog_kinds or (q_tokens and any(tok in name_low for tok in q_tokens)):
                interactables_summary.append(
                    {
                        "name": item.name,
                        "kind": item.kind,
                        "distance": item.distance,
                    }
                )
                if len(interactables_summary) >= 8:
                    break
    return {
        "game_id": frame.game_id,
        "timestamp": frame.timestamp,
        "capabilities": frame.capabilities.model_dump(mode="json") if frame.capabilities else None,
        "region": frame.region.model_dump(mode="json", exclude_none=True) if frame.region else None,
        "session": frame.session.model_dump(mode="json", exclude_none=True) if frame.session else None,
        "vitals": frame.vitals.model_dump(mode="json", exclude_none=True) if frame.vitals else None,
        "objective": frame.objective.model_dump(mode="json", exclude_none=True) if frame.objective else None,
        "pose_available": bool(frame.pose and frame.pose.position),
        "economy": frame.economy.model_dump(mode="json", exclude_none=True) if frame.economy else None,
        "nearby_hostiles_count": len(entities.nearby_hostiles or []) if entities else 0,
        "nearby_hostiles": hostiles_summary,
        "nearby_interactables_count": len(entities.nearby_interactables or []) if entities else 0,
        "nearby_interactables": interactables_summary,
        "extensions_summary": _summarize_extensions(frame.extensions),
    }


def _has_visual_cue(question: str) -> bool:
    q = question.lower()
    return any(kw in q for kw in _VISUAL_CUE_KEYWORDS)


def _is_telemetry_insufficient(frame: TelemetryFrame | None) -> bool:
    if frame is None:
        return True
    caps = frame.capabilities
    if caps is None:
        return False
    return not caps.position and not caps.region and not caps.objective


class GuideContextChanged(RuntimeError):
    """The original game context ended before a guide result was ready."""


@dataclass(eq=False)
class _GuideSession:
    session_id: str
    game_id: str
    scope: str | None
    history: deque[dict[str, str]]
    correction: str | None = None
    expires_at: float | None = None

    def record(self, question: str, answer: str) -> None:
        self.history.append({"role": "user", "content": question})
        self.history.append({"role": "assistant", "content": answer})


class LlmGuideAgent:
    """Game-agnostic anti-spoiler LLM + on-demand single-frame VLM guide agent."""

    def __init__(
        self,
        knowledge_engine: FileKnowledgeEngine,
        llm_client: OpenAICompatibleLlmClient,
        screen_capture: ScreenCaptureService,
        corrections_log_path: Path | None = None,
        max_history_turns: int = 6,
        adapters: dict[str, BaseGameAdapter] | None = None,
    ) -> None:
        self.knowledge_engine = knowledge_engine
        self.llm_client = llm_client
        self.screen_capture = screen_capture
        self.corrections_log_path = corrections_log_path or DEFAULT_CORRECTIONS_LOG
        self.max_history_turns = max_history_turns
        self.adapters = adapters or {}
        self._sessions: dict[str, _GuideSession] = {}
        self._bundle_cache: dict[tuple[Any, ...], tuple[float, ProgressiveBundle]] = {}
        self._bundle_cache_ttl_sec: float = 30.0

    def reset_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        stale_keys = [
            key
            for key in self._bundle_cache
            if key[1] == session_id
        ]
        for key in stale_keys:
            self._bundle_cache.pop(key, None)

    def observe_frame(self, frame: TelemetryFrame) -> None:
        """Retire all affected clients on a boundary, even if nobody asks during it."""
        scope = guide_scope(frame)
        now = time.monotonic()
        for session in list(self._sessions.values()):
            if session.game_id == frame.game_id and (
                session.scope != scope or (session.expires_at is not None and now >= session.expires_at)
            ):
                self.reset_session(session.session_id)

    def _check_current(self, session: _GuideSession) -> None:
        if self._sessions.get(session.session_id) is not session:
            raise GuideContextChanged()
        if session.expires_at is not None and time.monotonic() >= session.expires_at:
            self.reset_session(session.session_id)
            raise GuideContextChanged()

    def _begin_request(self, request: GuideRequest, frame: TelemetryFrame | None) -> _GuideSession:
        session_id = request.session_id or request.game_id
        scope = guide_scope(frame)
        session = self._sessions.get(session_id)
        correction = (request.player_correction or "").strip()
        now = time.monotonic()
        if session and (session.game_id != request.game_id or session.scope != scope
                        or (session.expires_at is not None and now >= session.expires_at)
                        or (scope and correction and correction != session.correction)):
            self.reset_session(session_id)
            session = None
        if session is None:
            session = _GuideSession(session_id, request.game_id, scope, deque(maxlen=max(2, self.max_history_turns * 2)))
            self._sessions[session_id] = session
        if correction:
            session.correction = correction
            if scope:
                session.expires_at = now + 300
            self._log_correction(request, session_id, frame)
        return session

    def _build_bundle_cache_key(
        self,
        request: GuideRequest,
        session_id: str,
        frame: TelemetryFrame | None,
        context: dict[str, Any],
        active_correction: str | None,
    ) -> tuple[Any, ...] | None:
        if frame is None:
            return None
        prog_and_prio_kinds = {"key_item", "puzzle", "weapon"}
        try:
            cfg = self.knowledge_engine.load_pack(request.game_id).config
            prog_and_prio_kinds = {
                str(k).strip().lower()
                for k in [*(cfg.progression_item_kinds or []), *(cfg.priority_supply_kinds or [])]
                if str(k).strip()
            }
        except Exception:
            pass
        ext = frame.extensions if isinstance(frame.extensions, dict) else {}
        collected_ids = {
            str(x).strip()
            for x in (ext.get("collected_item_ids") or [])
            if x is not None and str(x).strip()
        }
        interactables = (
            list(frame.entities.nearby_interactables or [])
            if frame.entities is not None
            else []
        )
        prog_items = tuple(
            sorted(
                f"{it.id}:{str(it.kind or '').strip().lower()}"
                for it in interactables
                if it.id is not None
                and str(it.id) not in collected_ids
                and str(it.status or "").strip().lower() != "collected"
                and str(it.kind or "").strip().lower() in prog_and_prio_kinds
            )
        )
        enemy_ids = tuple(
            sorted(
                str(e.get("enemy_id"))
                for e in (context.get("matched_enemies") or [])
                if isinstance(e, dict) and e.get("enemy_id")
            )
        )
        region = frame.region
        objective = frame.objective
        session = frame.session
        advisory = LocalAdvisory.from_frame(frame)
        return (
            request.game_id,
            session_id,
            guide_scope(frame),
            region.chapter if region is not None else None,
            region.zone_id if region is not None else None,
            objective.current_id if objective is not None else None,
            bool(session.in_combat) if session is not None and session.in_combat is not None else False,
            enemy_ids,
            prog_items,
            (advisory.title, advisory.direction) if advisory is not None else None,
            active_correction or "",
            request.question.strip(),
        )

    def _log_correction(
        self,
        request: GuideRequest,
        session_id: str,
        frame: TelemetryFrame | None,
    ) -> None:
        self.corrections_log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": _utc_now_iso(),
            "game_id": request.game_id,
            "session_id": session_id,
            "question": request.question,
            "player_correction": request.player_correction,
            "telemetry_region": frame.region.model_dump(mode="json", exclude_none=True)
            if frame and frame.region
            else None,
            "telemetry_objective": frame.objective.model_dump(mode="json", exclude_none=True)
            if frame and frame.objective
            else None,
        }
        with self.corrections_log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _display_name_for_game(self, game_id: str) -> str:
        manifests = discover_manifests(self.knowledge_engine.games_dir)
        info = manifests.get(game_id) or {}
        manifest = info.get("manifest") or {}
        return str(manifest.get("display_name") or game_id)

    def _resolve_screen_policy(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
    ) -> tuple[str, str | None]:
        if request.image_path or request.image_base64:
            return "pre_capture", "override_image"
        if request.include_screen is True:
            return "pre_capture", "explicit"
        if request.include_screen is False or request.screen_mode == "never":
            return "never", None
        if request.screen_mode == "always":
            return "pre_capture", "explicit"
        # auto mode
        if _has_visual_cue(request.question):
            return "pre_capture", "visual_cue"
        if _is_telemetry_insufficient(frame):
            return "pre_capture", "telemetry_missing"
        if frame and (frame.extensions or {}).get("guide_objective_pending") is True:
            if not self.llm_client.is_configured:
                return "never", None
            return "pre_capture", "objective_pending"
        return "auto_defer", None

    def _collect_visual_candidate_stages(
        self,
        frame: TelemetryFrame | None,
    ) -> list[dict[str, str]]:
        if frame is None or frame.objective is None or not frame.objective.sub_objectives:
            return []
        quest_ids = [
            str(o["id"])
            for o in frame.objective.sub_objectives
            if isinstance(o, dict) and o.get("kind") == "quest" and o.get("id")
        ]
        if not quest_ids:
            return []
        scoped = [qid for qid in quest_ids if ":" in qid] or quest_ids
        try:
            pack = self.knowledge_engine.load_pack(frame.game_id)
        except Exception:
            return []
        current_chapter = (
            frame.region.chapter
            if frame.region and isinstance(frame.region.chapter, int)
            else pack.config.minimum_chapter_when_unknown
        )
        candidates: list[dict[str, str]] = []
        for node in pack.story_nodes:
            if current_chapter is not None and node.chapter > current_chapter:
                continue
            matched = False
            for oid in node.objective_ids:
                oid_s = str(oid)
                for qid in scoped:
                    if (
                        oid_s == qid
                        or oid_s.startswith(f"{qid}:")
                        or oid_s.startswith(f"{qid.replace(':', '_')}_")
                    ):
                        matched = True
                        break
                if matched:
                    break
            if not matched:
                continue
            candidates.append(
                {
                    "stage_id": str(node.objective_ids[0]) if node.objective_ids else node.node_id,
                    "title": node.title,
                    "direction": node.hints.direction,
                    "approach": node.hints.approach,
                }
            )
            if len(candidates) >= 8:
                break
        return candidates

    def _build_user_prompt(
        self,
        request: GuideRequest,
        game_display_name: str,
        frame: TelemetryFrame | None,
        context: dict[str, Any],
        active_correction: str | None,
        extra_screen_note: str | None = None,
        screen_status_note: str | None = None,
        include_enemies_catalog: bool = True,
        visual_candidates: list[dict[str, str]] | None = None,
    ) -> str:
        sections: list[str] = [
            f"Game: {game_display_name} (`{request.game_id}`)",
            f"Requested Hint Level: {request.hint_level}",
            f"Player Question: {request.question}",
        ]
        if screen_status_note:
            sections.append(f"[RUNTIME SCREEN CAPTURE CAPABILITY]\n{screen_status_note}")
        if active_correction:
            sections.append(
                "[PLAYER CORRECTION - HIGHEST PRIORITY]\n"
                f"The player explicitly stated: {active_correction}\n"
                "Unconditionally trust this correction over potentially stale telemetry or story node state."
            )
        if extra_screen_note:
            sections.append(f"[SCREEN CAPTURE NOTE]\n{extra_screen_note}")

        prog_kinds: set[str] | None = None
        try:
            pack = self.knowledge_engine.load_pack(request.game_id)
            prog_kinds = {k.strip().lower() for k in pack.config.progression_item_kinds if k.strip()}
        except Exception:
            prog_kinds = None
        query_tokens = _tokenize_query(request.question)

        telemetry_summary = _summarize_frame(
            frame,
            progression_kinds=prog_kinds,
            query_tokens=query_tokens,
        )
        sections.append(
            "[TELEMETRY SUMMARY]\n"
            + json.dumps(telemetry_summary, ensure_ascii=False, indent=2)
        )
        advisory = LocalAdvisory.from_frame(frame)
        if frame and (frame.extensions or {}).get("guide_objective_pending") is True:
            sections.append(
                "[CURRENT OBJECTIVE UNCONFIRMED]\n"
                "Use the player's correction first, then the current objective displayed in the game. "
                "Distinguish it from tutorials and overlays. Mission titles, cards, previous answers and "
                "the order of guide steps do not establish progress. If unclear, ask for the exact "
                "objective text instead of assuming a step."
            )
        if advisory is not None and not active_correction:
            sections.append("[CURRENT LOCAL ADVICE]\n" + _sanitize_spatial_text(
                advisory.hint(request.game_id, request.hint_level).body
            ))
        sections.append(
            "[UNLOCKED ANTI-SPOILER KNOWLEDGE CONTEXT]\n"
            + json.dumps(
                {
                    "chapter": context.get("chapter"),
                    "zone_id": context.get("zone_id"),
                    "zone_display_name": context.get("zone_display_name"),
                    "objective_text": context.get("objective_text"),
                    "active_story_node": _sanitize_story_node_for_prompt(context.get("active_story_node")),
                    "matched_cards": context.get("matched_cards"),
                    "matched_enemies": _sanitize_matched_enemies_for_prompt(context.get("matched_enemies")),
                    "unlocked_enemies_catalog": (
                        context.get("unlocked_enemies_catalog") if include_enemies_catalog else []
                    ),
                    "poi_match": _sanitize_poi_match_for_prompt(
                        context.get("poi_match"),
                        progression_kinds=prog_kinds,
                        query_tokens=query_tokens,
                    ),
                    "query_matched_pois": [
                        _sanitize_poi_for_prompt(p) for p in (context.get("query_matched_pois") or [])
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if visual_candidates:
            sections.append(
                "[CANDIDATE STAGES FOR VISUAL MATCHING]\n"
                "Match the attached screenshot's visible objective/scene against these unlocked stages of the active quest. "
                "ONLY pick the single stage clearly shown on screen and never spoil later stages.\n"
                + json.dumps(visual_candidates, ensure_ascii=False, indent=2)
            )
        return "\n\n".join(sections)

    def _build_messages(
        self,
        session: _GuideSession,
        user_prompt: str,
        captured: CapturedFrame | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
        history = session.history
        if history:
            messages.extend(list(history))

        if captured is not None and captured.ok and captured.image_base64:
            user_content: Any = [
                {"type": "text", "text": user_prompt},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:{captured.mime_type};base64,{captured.image_base64}"
                    },
                },
            ]
        else:
            user_content = user_prompt
        messages.append({"role": "user", "content": user_content})
        return messages

    def _build_fallback_answer(
        self,
        request: GuideRequest,
        session_id: str,
        context: dict[str, Any],
        *,
        correction_applied: bool,
        fallback_reason: str,
        capture_info: dict[str, Any] | None = None,
        used_screen: bool = False,
        screen_trigger_reason: str | None = None,
        need_screen_requested: bool = False,
        advisory: LocalAdvisory | None = None,
    ) -> GuideAnswer:
        suggested = context.get("suggested_hud_hint")
        if advisory and not correction_applied:
            hud_hint = advisory.hint(request.game_id, request.hint_level)
        elif isinstance(suggested, dict) and suggested.get("title") and suggested.get("body"):
            hud_hint = HudHint.model_validate(
                {
                    "game_id": request.game_id,
                    "hint_level": request.hint_level,
                    "title": suggested["title"],
                    "body": suggested["body"],
                    "direction_deg": suggested.get("direction_deg"),
                    "source_ref": suggested.get("source_ref")
                    if request.hint_level == "walkthrough"
                    else None,
                }
            )
        else:
            hud_hint = HudHint(
                game_id=request.game_id,
                hint_level=request.hint_level,
                title="当前指引",
                body="暂未接入大模型或服务不可用，请根据当前区域与目标提示继续探索。",
                direction_deg=None,
                source_ref=None,
            )

        missables: list[str] = []
        active_node = context.get("active_story_node")
        if isinstance(active_node, dict):
            missables = [str(m) for m in (active_node.get("missables") or [])[:3]]

        enemy_tactics = self._build_enemy_tactic_cards(
            context.get("matched_enemies"),
            request.hint_level,
        )
        if enemy_tactics:
            missables = []

        return GuideAnswer(
            game_id=request.game_id,
            session_id=session_id,
            hint_level=request.hint_level,
            hud_hint=hud_hint,
            used_screen=used_screen,
            screen_trigger_reason=screen_trigger_reason,
            need_screen_requested=need_screen_requested,
            capture_info=capture_info,
            missables=missables,
            enemy_tactics=enemy_tactics,
            follow_up_prompt=None,
            correction_applied=correction_applied,
            fallback_used=True,
            fallback_reason=fallback_reason,
            llm_metrics={},
            context_summary={
                "chapter": context.get("chapter"),
                "zone_id": context.get("zone_id"),
                "zone_display_name": context.get("zone_display_name"),
                "matched_card_ids": [c["card_id"] for c in (context.get("matched_cards") or [])],
            },
        )

    @staticmethod
    def _build_enemy_tactic_cards(
        matched_enemies: Any,
        hint_level: HintLevel,
    ) -> list[EnemyTacticCard]:
        if not isinstance(matched_enemies, list):
            return []
        cards: list[EnemyTacticCard] = []
        for item in matched_enemies[:2]:
            if not isinstance(item, dict):
                continue
            live = item.get("live_status") if isinstance(item.get("live_status"), dict) else None
            status_parts: list[str] = []
            if live:
                alive_cnt = live.get("alive_count")
                if isinstance(alive_cnt, int) and not isinstance(alive_cnt, bool) and alive_cnt > 1:
                    status_parts.append(f"×{alive_cnt}")
                if isinstance(live.get("health"), (int, float)) and isinstance(live.get("max_health"), (int, float)) and live["max_health"] > 0:
                    hp_pct = round(float(live["health"]) / float(live["max_health"]) * 100)
                    status_parts.append(f"HP {hp_pct}%")
            status_tag = " · ".join(status_parts) if status_parts else None
            if status_tag is None and item.get("match_source") == "visual_detected":
                status_tag = "画面识别"

            hints_map = item.get("hints") if isinstance(item.get("hints"), dict) else {}
            strategy = str(hints_map.get(hint_level) or item.get("strategy") or "").strip()
            if not strategy:
                continue

            raw_weak = [str(w) for w in (item.get("weak_points") or []) if w]
            raw_atk = [str(a) for a in (item.get("attack_patterns") or []) if a]
            raw_tools = [str(t) for t in (item.get("recommended_tools") or []) if t]

            if hint_level == "direction":
                weak_points = raw_weak[:2]
                attack_patterns: list[str] = []
                recommended_tools: list[str] = []
                src_ref = None
            elif hint_level == "approach":
                weak_points = raw_weak
                attack_patterns = raw_atk
                recommended_tools = raw_tools
                src_ref = None
            else:
                weak_points = raw_weak
                attack_patterns = raw_atk
                recommended_tools = raw_tools
                src_ref = str(item["source_ref"]) if item.get("source_ref") else None

            tier_val = "boss" if item.get("tier") == "boss" else "elite"
            cards.append(
                EnemyTacticCard(
                    enemy_id=str(item["enemy_id"]) if item.get("enemy_id") else None,
                    name=str(item.get("name") or "高危敌人"),
                    tier=tier_val,
                    status_tag=status_tag,
                    weak_points=weak_points,
                    attack_patterns=attack_patterns,
                    recommended_tools=recommended_tools,
                    strategy=strategy,
                    source_ref=src_ref,
                )
            )
        return cards

    def _resolve_and_build_enemy_tactics(
        self,
        game_id: str,
        context: dict[str, Any],
        detected_enemy_ids: Any,
        hint_level: HintLevel,
    ) -> list[EnemyTacticCard]:
        merged = list(context.get("matched_enemies") or [])
        existing_ids = {
            str(item.get("enemy_id"))
            for item in merged
            if isinstance(item, dict) and item.get("enemy_id")
        }
        if isinstance(detected_enemy_ids, list):
            extra_ids = [
                str(eid).strip()
                for eid in detected_enemy_ids
                if isinstance(eid, str) and eid.strip() and eid.strip() not in existing_ids
            ]
            if extra_ids:
                chapter = context.get("chapter") if isinstance(context.get("chapter"), int) else None
                merged.extend(
                    self.knowledge_engine.resolve_unlocked_enemies_by_ids(
                        game_id,
                        extra_ids,
                        chapter,
                        hint_level,
                    )
                )
        return self._build_enemy_tactic_cards(merged, hint_level)

    def _parse_llm_to_answer(
        self,
        raw_content: str,
        request: GuideRequest,
        session_id: str,
        context: dict[str, Any],
        *,
        frame: TelemetryFrame | None = None,
        used_screen: bool,
        screen_trigger_reason: str | None,
        need_screen_requested: bool,
        capture_info: dict[str, Any] | None,
        correction_applied: bool,
        llm_metrics: dict[str, Any],
    ) -> tuple[GuideAnswer, dict[str, Any]]:
        parsed = _extract_json_object(raw_content)

        try:
            cfg = self.knowledge_engine.load_pack(request.game_id).config
            divisor = cfg.zone_group_divisor
            prog_kinds = {k.lower() for k in cfg.progression_item_kinds}
        except Exception:
            divisor = None
            prog_kinds = {"key_item", "puzzle"}
        all_anchors = _collect_spatial_anchors(
            context,
            frame,
            progression_kinds=prog_kinds,
            query_tokens=_tokenize_query(request.question),
        )

        title = _sanitize_spatial_text(str(parsed.get("title") or "").strip()) or "实时指引"
        raw_body_tpl = _sanitize_spatial_text(str(parsed.get("body") or "").strip()) or "请留意当前目标与周边路径。"
        target_poi_id = _resolve_target_poi_id(parsed, all_anchors, [raw_body_tpl])
        if request.hint_level == "direction":
            body_template = _strip_loc_placeholders(raw_body_tpl) or raw_body_tpl
            stored_template: str | None = None
            ref_texts: list[str] = []
        elif request.hint_level == "approach":
            body_template = _ensure_approach_loc_placeholder(raw_body_tpl, all_anchors, target_poi_id)
            stored_template = body_template if "{{" in body_template else None
            ref_texts = [body_template]
        else:
            body_template = raw_body_tpl
            stored_template = body_template if "{{" in body_template else None
            ref_texts = [body_template]

        body = render_inline_spatial_text(
            body_template,
            all_anchors,
            frame,
            as_html=False,
            zone_group_divisor=divisor,
        ) or body_template
        spatial_anchors = _select_referenced_anchors(all_anchors, ref_texts, target_poi_id)
        direction_deg = _resolve_direction_deg(parsed, context)

        source_ref: str | None = None
        if request.hint_level == "walkthrough":
            raw_ref = parsed.get("source_ref")
            if raw_ref:
                source_ref = str(raw_ref)
            elif isinstance(context.get("suggested_hud_hint"), dict):
                source_ref = context["suggested_hud_hint"].get("source_ref")

        raw_missables = parsed.get("missables")
        missables: list[str] = []
        if isinstance(raw_missables, list):
            missables = [str(item).strip() for item in raw_missables if str(item).strip()][:3]

        follow_up = parsed.get("follow_up_prompt")
        follow_up_str = str(follow_up).strip() if follow_up else None

        hud_hint = HudHint(
            game_id=request.game_id,
            hint_level=request.hint_level,
            title=title,
            body=body,
            direction_deg=direction_deg,
            source_ref=source_ref,
        )
        enemy_tactics = self._resolve_and_build_enemy_tactics(
            request.game_id,
            context,
            parsed.get("detected_enemy_ids"),
            request.hint_level,
        )
        if enemy_tactics:
            missables = []
        answer = GuideAnswer(
            game_id=request.game_id,
            session_id=session_id,
            hint_level=request.hint_level,
            hud_hint=hud_hint,
            body_template=stored_template,
            target_poi_id=target_poi_id,
            spatial_anchors=spatial_anchors,
            used_screen=used_screen,
            screen_trigger_reason=screen_trigger_reason,
            need_screen_requested=need_screen_requested,
            capture_info=capture_info,
            missables=missables,
            enemy_tactics=enemy_tactics,
            follow_up_prompt=follow_up_str,
            correction_applied=correction_applied,
            fallback_used=False,
            fallback_reason=None,
            llm_metrics=llm_metrics,
            context_summary={
                "chapter": context.get("chapter"),
                "zone_id": context.get("zone_id"),
                "zone_display_name": context.get("zone_display_name"),
                "matched_card_ids": [c["card_id"] for c in (context.get("matched_cards") or [])],
            },
        )
        return answer, parsed

    @staticmethod
    def _call_adapter_answer(
        adapter: BaseGameAdapter,
        question: str,
        frame: TelemetryFrame | None,
        *,
        allow_side_effects: bool,
    ) -> HudHint | None:
        try:
            return adapter.answer_question(question, frame, allow_side_effects=allow_side_effects)
        except TypeError:
            return adapter.answer_question(question, frame)

    @staticmethod
    def _resolve_live_scope_guard(
        request: GuideRequest,
        frame: TelemetryFrame | None,
        frame_provider: Callable[[], TelemetryFrame | None] | None,
    ) -> tuple[TelemetryFrame | None, bool, bool]:
        """Re-fetch latest frame before side effects.

        Returns (live_frame, scope_mismatch, allow_side_effects).
        - Non-empty expected_guide_scope != live_scope -> scope_mismatch=True, allow_side_effects=False
        - Non-empty expected_guide_scope == live_scope (non-None) -> scope_mismatch=False, allow_side_effects=True
        - Missing/empty expected_guide_scope -> scope_mismatch=False (read-only Q&A preserved), allow_side_effects=False
        """
        live_frame = frame_provider() if frame_provider is not None else frame
        live_scope = guide_scope(live_frame)
        exp_scope = request.expected_guide_scope
        has_nonempty_scope = isinstance(exp_scope, str) and bool(exp_scope.strip())
        if has_nonempty_scope:
            if exp_scope != live_scope:
                return live_frame, True, False
            return live_frame, False, live_scope is not None
        return live_frame, False, False

    @staticmethod
    def _location_answer(context: dict[str, Any], session_id: str) -> GuideAnswer:
        # The queried point can lie outside the nearby list (for example, on a roof).
        pid = context["location_target_id"]
        point = next(p for p in context["query_matched_pois"] if p["poi_id"] == pid)
        hint = HudHint.model_validate(context["suggested_hud_hint"])
        anchor = SpatialAnchor(
            poi_id=pid, name=point["name"], position=point["position"], zone_id=point.get("zone_id"),
        )
        return GuideAnswer(
            game_id=hint.game_id, session_id=session_id, hint_level=hint.hint_level,
            hud_hint=hint.model_copy(update={"kind": "location"}),
            target_poi_id=pid, spatial_anchors={pid: anchor},
            context_summary={"zone_display_name": context.get("zone_display_name"), "source": "local_poi"},
        )

    def _voice_local(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
        *,
        frame_provider: Callable[[], TelemetryFrame | None] | None = None,
    ) -> tuple[GuideAnswer, dict[str, Any]] | None:
        """Instant 0ms local fast-path for factual status queries and adapter shortcuts."""
        q = request.question.strip()
        if not q or re.search(r"截图|截屏|识图|屏幕|画面|看图|图片|screen", q, re.I):
            return None

        frame, scope_mismatch, allow_side_effects = self._resolve_live_scope_guard(request, frame, frame_provider)
        if scope_mismatch:
            raise GuideContextChanged()

        adapter = self.adapters.get(request.game_id)
        if adapter is not None:
            ad_hint = self._call_adapter_answer(
                adapter,
                q,
                frame,
                allow_side_effects=allow_side_effects,
            )
            if ad_hint is not None:
                hint = ad_hint.model_copy(update={"hint_level": request.hint_level})
                ans = GuideAnswer(
                    game_id=request.game_id,
                    session_id=f"voice:{request.game_id}",
                    hint_level=request.hint_level,
                    hud_hint=hint,
                    context_summary={"source": "local_adapter"},
                )
                return ans, {"source": "local_adapter"}

        if frame is None:
            return None
        caps = frame.capabilities
        ext = frame.extensions or {}
        try:
            pack = self.knowledge_engine.load_pack(request.game_id)
            cfg = pack.config
        except Exception:
            cfg = None

        # Open tactical questions always go to Voice AI (never intercepted by local stats)
        if re.search(r"干嘛|干什么|怎么走|去哪|怎么打|怎么过|下一步|提示|攻略", q):
            if not re.search(r"目标|任务是什么", q):
                return None

        def _make_ans(title: str, body: str, src: str) -> tuple[GuideAnswer, dict[str, Any]]:
            hint = HudHint(
                game_id=request.game_id,
                hint_level=request.hint_level,
                title=title,
                body=body,
            )
            ans = GuideAnswer(
                game_id=request.game_id,
                session_id=f"voice:{request.game_id}",
                hint_level=request.hint_level,
                hud_hint=hint,
                context_summary={"source": src},
            )
            return ans, {"source": src}

        if re.search(r"(?:当前|现在).*(?:任务|目标)|目标是什么", q):
            if caps and caps.objective and frame.objective and frame.objective.current_text:
                stage = str(ext.get("mission_stage_label") or "").strip()
                text = stage or frame.objective.current_text
                return _make_ans("当前目标", f"当前任务是{text}。", "local_objective")
            return None

        if re.search(r"我在哪|这是哪|什么地方|哪个区|当前区域|当前位置", q):
            if caps and caps.region and frame.region:
                zid = str(frame.region.zone_id or "").strip()
                zname = (
                    (cfg.zone_names.get(zid) if cfg and zid else None)
                    or frame.region.zone_name
                    or frame.region.sub_zone
                    or zid
                )
                if zname:
                    sub = frame.region.sub_zone
                    extra = f"（{sub}附近）" if sub and sub != zname else ""
                    return _make_ans("当前位置", f"你现在在{zname}{extra}。", "local_region")
            return None

        if re.search(r"多少血|剩多少血|血量|生命值|护甲|多少甲", q):
            if caps and caps.vitals and frame.vitals:
                ratio = frame.vitals.health_ratio
                armor = ext.get("armor")
                if armor is None and frame.vitals.extra:
                    armor = frame.vitals.extra.get("armor")
                parts: list[str] = []
                if ratio is not None:
                    parts.append(f"生命值约 {round(float(ratio) * 100)}%")
                elif frame.vitals.health is not None:
                    parts.append(f"当前生命 {frame.vitals.health:g}")
                if isinstance(armor, (int, float)) and not isinstance(armor, bool):
                    parts.append(f"护甲 {round(float(armor))}")
                if parts:
                    return _make_ans("当前状态", "当前" + "，".join(parts) + "。", "local_vitals")
            return None

        if re.search(r"多少钱|多少现金|余额|还有多少.*钱|当前货币", q):
            if caps and caps.economy and frame.economy and frame.economy.currencies:
                currency_names = cfg.currency_names if cfg else {}
                items = []
                for ck, cv in frame.economy.currencies.items():
                    label = currency_names.get(ck, ck)
                    items.append(f"{cv:g}{label}")
                if items:
                    return _make_ans("当前货币", "你现在有" + "，".join(items) + "。", "local_economy")
            return None

        if re.search(r"附近有什么收集品|附近收集品|漏了什么|附近收藏品", q):
            if caps and caps.position:
                ctx = self.knowledge_engine.build_context(frame, query=q, hint_level=request.hint_level)
                pois = (ctx.get("poi_match") or {}).get("nearby_pois") or []
                if pois:
                    names = "、".join(str(p.get("name")) for p in pois[:3] if p.get("name"))
                    if names:
                        return _make_ans("附近收集品", f"附近未收集点位有{names}。", "local_poi")
                return _make_ans("附近收集品", "附近暂时没有匹配到未完成收集点。", "local_poi")
            return None

        return None

    async def ask_voice_stream(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
        *,
        auto_screen: bool = True,
        frame_provider: Callable[[], TelemetryFrame | None] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream real-time voice answer chunks with [NEED_SCREEN] two-pass fallback."""
        frame, scope_mismatch, _ = self._resolve_live_scope_guard(request, frame, frame_provider)
        if scope_mismatch:
            yield {
                "code": "guide_context_changed",
                "error": "游戏进度或会话已变化，本次语音指令已取消。",
            }
            return
        scope = guide_scope(frame)
        voice_sid = f"voice:{request.game_id}"
        context_sig = (
            scope,
            frame.region.chapter if frame and frame.region else None,
            frame.region.zone_id if frame and frame.region else None,
            frame.objective.current_id if frame and frame.objective else None,
        )
        session = self._sessions.get(voice_sid)
        if session and (session.game_id != request.game_id or session.correction != json.dumps(context_sig, default=str)):
            self.reset_session(voice_sid)
            session = None
        if session is None:
            session = _GuideSession(
                voice_sid,
                request.game_id,
                scope,
                deque(maxlen=max(2, self.max_history_turns * 2)),
                correction=json.dumps(context_sig, default=str),
            )
            self._sessions[voice_sid] = session

        q_lower = request.question.lower()
        hint_level: HintLevel = request.hint_level or "approach"
        if any(tok in q_lower for tok in ("具体步骤", "一步一步", "详细步骤")):
            hint_level = "walkthrough"
        elif any(tok in q_lower for tok in ("只给方向", "别剧透", "不要剧透")):
            hint_level = "direction"
        eff_req = GuideRequest(
            game_id=request.game_id,
            question=request.question,
            hint_level=hint_level,
            screen_mode=request.screen_mode,
            session_id=voice_sid,
            voice=True,
            recent_hud_hint=request.recent_hud_hint,
            expected_guide_scope=request.expected_guide_scope,
        )

        try:
            local_hit = self._voice_local(eff_req, frame, frame_provider=frame_provider)
        except GuideContextChanged:
            yield {
                "code": "guide_context_changed",
                "error": "游戏进度或会话已变化，本次语音指令已取消。",
            }
            return
        if local_hit is not None:
            ans, meta = local_hit
            session.record(eff_req.question, ans.hud_hint.body)
            yield {"text_delta": ans.hud_hint.body}
            yield {"answer": ans.model_dump(mode="json"), "metrics": meta}
            return

        if frame is not None:
            context = self.knowledge_engine.build_context(frame, query=eff_req.question, hint_level=hint_level)
        else:
            context = {
                "game_id": eff_req.game_id,
                "chapter": None,
                "zone_id": None,
                "zone_display_name": None,
                "objective_text": None,
                "active_story_node": None,
                "matched_cards": [],
                "matched_enemies": [],
                "poi_match": None,
                "query_matched_pois": [],
                "suggested_hud_hint": None,
            }

        if context.get("location_target_id") and not re.search(
            r"截图|截屏|识图|屏幕|画面|看图|图片|screen", eff_req.question, re.I
        ):
            ans = self._location_answer(context, voice_sid)
            session.record(eff_req.question, ans.hud_hint.body)
            yield {"text_delta": ans.hud_hint.body}
            yield {"answer": ans.model_dump(mode="json"), "metrics": {"source": "local_poi"}}
            return

        if not self.llm_client.is_configured:
            fb = self._build_fallback_answer(
                eff_req,
                voice_sid,
                context,
                correction_applied=False,
                fallback_reason="llm_not_configured",
                advisory=LocalAdvisory.from_frame(frame),
            )
            yield {"text_delta": fb.hud_hint.body}
            yield {"answer": fb.model_dump(mode="json"), "metrics": {"fallback": True}}
            return

        highlight_kinds: set[str] | None = None
        try:
            cfg = self.knowledge_engine.load_pack(eff_req.game_id).config
            highlight_kinds = {
                str(k).strip().lower()
                for k in [*(cfg.progression_item_kinds or []), *(cfg.priority_supply_kinds or [])]
                if str(k).strip()
            }
        except Exception:
            highlight_kinds = {"key_item", "puzzle", "weapon"}

        q_tokens = _tokenize_query(eff_req.question)
        telemetry_summary = _summarize_frame(
            frame,
            progression_kinds=highlight_kinds,
            query_tokens=q_tokens,
        )
        if isinstance(telemetry_summary, dict) and frame is not None:
            if isinstance(telemetry_summary.get("vitals"), dict):
                telemetry_summary["vitals"].pop("extra", None)
            telemetry_summary["extensions_summary"] = _summarize_voice_extensions(frame.extensions)

        sections = [
            f"Game: {self._display_name_for_game(eff_req.game_id)} (`{eff_req.game_id}`)",
            f"Hint Depth: {hint_level}",
            f"Player Voice Question: {eff_req.question}",
        ]
        if eff_req.recent_hud_hint:
            sections.append(f"[RECENT HUD GUIDE SHOWN TO PLAYER (Alt+G)]\n{eff_req.recent_hud_hint[:300]}")
        sections.append("[TELEMETRY SUMMARY]\n" + json.dumps(telemetry_summary, ensure_ascii=False, indent=2))
        sections.append(
            "[UNLOCKED CONTEXT]\n"
            + json.dumps(
                {
                    "chapter": context.get("chapter"),
                    "zone_display_name": context.get("zone_display_name"),
                    "objective_text": context.get("objective_text"),
                    "active_story_node": _sanitize_story_node_for_prompt(context.get("active_story_node")),
                    "matched_cards": context.get("matched_cards"),
                    "matched_enemies": _sanitize_matched_enemies_for_prompt(context.get("matched_enemies")),
                    "poi_match": _sanitize_poi_match_for_prompt(
                        context.get("poi_match"),
                        progression_kinds=highlight_kinds,
                        query_tokens=q_tokens,
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        prompt_text = "\n\n".join(sections)

        captured: CapturedFrame | None = None
        used_screen = False
        trigger_reason: str | None = None
        if auto_screen and _has_visual_cue(eff_req.question):
            captured = await asyncio.to_thread(
                self.screen_capture.capture,
                eff_req.game_id,
                save=False,
                game_only=True,
            )
            used_screen = bool(captured and captured.ok and captured.image_base64)
            if used_screen:
                trigger_reason = "visual_cue"

        def _build_voice_msgs(shot: CapturedFrame | None) -> list[dict[str, Any]]:
            msgs: list[dict[str, Any]] = [{"role": "system", "content": _VOICE_SYSTEM_PROMPT}]
            if session.history:
                msgs.extend(list(session.history)[-4:])
            if shot is not None and shot.ok and shot.image_base64:
                content: Any = [
                    {"type": "text", "text": prompt_text},
                    {"type": "image_url", "image_url": {"url": f"data:{shot.mime_type};base64,{shot.image_base64}"}},
                ]
            else:
                content = prompt_text
            msgs.append({"role": "user", "content": content})
            return msgs

        t0 = time.perf_counter()
        llm_ttft_ms: int | None = None
        vlm_ttft_ms: int | None = None
        capture_ms: int | None = None
        chunks: list[str] = []
        need_screen = False
        prefix_buf = ""
        prefix_decided = bool(used_screen or not auto_screen)

        async for piece in self.llm_client.chat_stream(_build_voice_msgs(captured), max_tokens=260, fast=True):
            if llm_ttft_ms is None:
                llm_ttft_ms = round((time.perf_counter() - t0) * 1000)
            if not prefix_decided:
                prefix_buf += piece
                stripped = prefix_buf.lstrip()
                if stripped.startswith("[NEED_SCREEN]"):
                    need_screen = True
                    break
                if len(stripped) >= 14 or (len(stripped) > 0 and not "[NEED_SCREEN]".startswith(stripped)):
                    prefix_decided = True
                    clean = _sanitize_spatial_text(prefix_buf)
                    if clean:
                        chunks.append(clean)
                        yield {"text_delta": clean}
            else:
                clean = _sanitize_spatial_text(piece)
                if clean:
                    chunks.append(clean)
                    yield {"text_delta": clean}

        if not prefix_decided and prefix_buf and not need_screen:
            if prefix_buf.lstrip().startswith("[NEED_SCREEN]"):
                need_screen = True
            else:
                clean = _sanitize_spatial_text(prefix_buf)
                if clean:
                    chunks.append(clean)
                    yield {"text_delta": clean}

        if need_screen and auto_screen:
            yield {"need_screen": True}
            cap_t0 = time.perf_counter()
            captured = await asyncio.to_thread(
                self.screen_capture.capture,
                eff_req.game_id,
                save=False,
                game_only=True,
            )
            capture_ms = round((time.perf_counter() - cap_t0) * 1000)
            if captured and captured.ok and captured.image_base64:
                used_screen = True
                trigger_reason = "need_screen"
                vlm_t0 = time.perf_counter()
                async for piece in self.llm_client.chat_stream(_build_voice_msgs(captured), max_tokens=260, fast=True):
                    if vlm_ttft_ms is None:
                        vlm_ttft_ms = round((time.perf_counter() - vlm_t0) * 1000)
                    clean = _sanitize_spatial_text(piece).replace("[NEED_SCREEN]", "")
                    if clean:
                        chunks.append(clean)
                        yield {"text_delta": clean}
            else:
                fallback_msg = "当前游戏窗口不在前台，我先按实时遥测给你说下一步。"
                chunks.append(fallback_msg)
                yield {"text_delta": fallback_msg}

        full_body = re.sub(r"[*`#]+", "", "".join(chunks)).strip()
        if not full_body:
            fb = self._build_fallback_answer(
                eff_req,
                voice_sid,
                context,
                correction_applied=False,
                fallback_reason="empty_voice_stream",
                advisory=LocalAdvisory.from_frame(frame),
            )
            full_body = fb.hud_hint.body
            yield {"text_delta": full_body}

        session.record(eff_req.question, full_body)
        hint = HudHint(
            game_id=eff_req.game_id,
            hint_level=hint_level,
            title="语音参谋",
            body=full_body,
        )
        ans = GuideAnswer(
            game_id=eff_req.game_id,
            session_id=voice_sid,
            hint_level=hint_level,
            hud_hint=hint,
            used_screen=used_screen,
            screen_trigger_reason=trigger_reason,
            need_screen_requested=need_screen,
            llm_metrics={
                "llm_ttft_ms": llm_ttft_ms,
                "vlm_ttft_ms": vlm_ttft_ms,
                "capture_ms": capture_ms,
                "total_ms": round((time.perf_counter() - t0) * 1000),
            },
            context_summary={"zone_display_name": context.get("zone_display_name")},
        )
        yield {"answer": ans.model_dump(mode="json"), "metrics": ans.llm_metrics}

    async def ask(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
        *,
        frame_provider: Callable[[], TelemetryFrame | None] | None = None,
    ) -> GuideAnswer:
        session = self._begin_request(request, frame)
        answer = await self._ask(request, frame, session, frame_provider=frame_provider)
        self._check_current(session)
        return answer

    async def _ask(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
        session: _GuideSession,
        *,
        frame_provider: Callable[[], TelemetryFrame | None] | None = None,
    ) -> GuideAnswer:
        session_id, active_correction = session.session_id, session.correction
        correction_applied = bool(active_correction)

        retrieval_query = (
            f"{active_correction} {request.question}".strip()
            if active_correction
            else request.question
        )
        if frame is not None:
            context = self.knowledge_engine.build_context(
                frame,
                query=retrieval_query,
                hint_level=request.hint_level,
            )
        else:
            context = {
                "game_id": request.game_id,
                "chapter": None,
                "zone_id": None,
                "zone_display_name": None,
                "objective_text": None,
                "hint_level": request.hint_level,
                "query": retrieval_query,
                "active_story_node": None,
                "matched_cards": [],
                "matched_enemies": [],
                "unlocked_enemies_catalog": [],
                "poi_match": None,
                "query_matched_pois": [],
                "suggested_hud_hint": None,
            }

        hint = None
        if (not correction_applied and not request.image_path and not request.image_base64
                and not re.search(r"截图|截屏|识图|屏幕|画面|看图|图片|screen", request.question, re.I)):
            live_frame, scope_mismatch, allow_side_effects = self._resolve_live_scope_guard(
                request,
                frame,
                frame_provider,
            )
            if scope_mismatch:
                raise GuideContextChanged()
            adapter = self.adapters.get(request.game_id)
            hint = (
                self._call_adapter_answer(
                    adapter,
                    request.question,
                    live_frame,
                    allow_side_effects=allow_side_effects,
                )
                if adapter
                else None
            )
            if hint:
                hint = hint.model_copy(update={"hint_level": request.hint_level})
            elif context.get("location_target_id"):
                answer = self._location_answer(context, session_id)
                session.record(request.question, f"{answer.hud_hint.title} {answer.hud_hint.body}")
                return answer
        if hint:
            session.record(request.question, f"{hint.title} {hint.body}")
            return GuideAnswer(
                game_id=request.game_id, session_id=session_id, hint_level=request.hint_level,
                hud_hint=hint,
                context_summary={"zone_display_name": context.get("zone_display_name"), "source": "local_knowledge"},
            )

        policy, trigger_reason = self._resolve_screen_policy(request, frame)
        captured: CapturedFrame | None = None
        capture_info: dict[str, Any] | None = None
        extra_screen_note: str | None = None

        if policy == "pre_capture":
            captured = await asyncio.to_thread(
                self.screen_capture.capture,
                request.game_id,
                image_path=request.image_path,
                image_base64=request.image_base64,
                save=trigger_reason != "objective_pending",
            )
            self._check_current(session)
            capture_info = captured.metadata_dict()
            if not captured.ok:
                extra_screen_note = f"Screen capture was attempted ({trigger_reason}) but unavailable: {captured.error}"

        if not self.llm_client.is_configured:
            return self._build_fallback_answer(
                request,
                session_id,
                context,
                correction_applied=correction_applied,
                fallback_reason="llm_not_configured",
                advisory=LocalAdvisory.from_frame(frame),
                capture_info=capture_info,
                used_screen=bool(captured and captured.ok),
                screen_trigger_reason=trigger_reason if (captured and captured.ok) else None,
            )

        game_display_name = self._display_name_for_game(request.game_id)
        if captured is not None and captured.ok:
            screen_status_note = (
                "A single-frame game screenshot IS attached to this message. "
                "Inspect it directly alongside telemetry and knowledge."
            )
        elif policy == "auto_defer":
            screen_status_note = (
                "On-demand single-frame screen capture IS available via the host runtime "
                "(ignore telemetry capabilities.screen_capture=false, which only describes the memory adapter). "
                "Set need_screen=true if visual inspection is needed."
            )
        elif policy == "never":
            screen_status_note = (
                "Screen capture was disabled for this request by caller; "
                "answer using telemetry and knowledge only."
            )
        else:
            screen_status_note = (
                "Screen capture was attempted for this request but failed or was unavailable."
            )

        used_screen_initial = bool(captured and captured.ok)
        visual_candidates = (
            self._collect_visual_candidate_stages(frame)
            if used_screen_initial and context.get("active_story_node") is None
            else None
        )
        user_prompt = self._build_user_prompt(
            request,
            game_display_name,
            frame,
            context,
            active_correction,
            extra_screen_note=extra_screen_note,
            screen_status_note=screen_status_note,
            include_enemies_catalog=used_screen_initial,
            visual_candidates=visual_candidates,
        )

        try:
            messages = self._build_messages(
                session,
                user_prompt,
                captured=captured if (captured and captured.ok) else None,
            )
            resp1 = await self.llm_client.chat(
                messages,
                response_format={"type": "json_object"},
            )
        except Exception as exc:
            return self._build_fallback_answer(
                request,
                session_id,
                context,
                correction_applied=correction_applied,
                fallback_reason=f"llm_error: {exc}",
                advisory=LocalAdvisory.from_frame(frame),
                capture_info=capture_info,
                used_screen=bool(captured and captured.ok),
                screen_trigger_reason=trigger_reason if (captured and captured.ok) else None,
            )

        self._check_current(session)
        metrics: dict[str, Any] = {
            "model": resp1.model,
            "passes": 1,
            "latency_ms": resp1.latency_ms,
            "prompt_tokens": resp1.prompt_tokens,
            "completion_tokens": resp1.completion_tokens,
            "reasoning_tokens": resp1.reasoning_tokens,
            "total_tokens": resp1.total_tokens,
        }

        used_screen = bool(captured and captured.ok)
        final_trigger_reason = trigger_reason if used_screen else None
        need_screen_requested = False

        try:
            answer1, parsed1 = self._parse_llm_to_answer(
                resp1.content,
                request,
                session_id,
                context,
                frame=frame,
                used_screen=used_screen,
                screen_trigger_reason=final_trigger_reason,
                need_screen_requested=False,
                capture_info=capture_info,
                correction_applied=correction_applied,
                llm_metrics=metrics,
            )
        except Exception as exc:
            return self._build_fallback_answer(
                request,
                session_id,
                context,
                correction_applied=correction_applied,
                fallback_reason=f"llm_parse_error: {exc}",
                advisory=LocalAdvisory.from_frame(frame),
                capture_info=capture_info,
                used_screen=used_screen,
                screen_trigger_reason=final_trigger_reason,
            )

        # Pass 2 on-demand escalation if auto mode deferred and LLM asked for screen
        if policy == "auto_defer" and bool(parsed1.get("need_screen")):
            need_screen_requested = True
            screen_reason = str(parsed1.get("screen_reason") or "visual_verification_needed")
            captured2 = await asyncio.to_thread(
                self.screen_capture.capture,
                request.game_id,
                image_path=request.image_path,
                image_base64=request.image_base64,
                save=True,
            )
            self._check_current(session)
            capture_info = captured2.metadata_dict()
            if captured2.ok and captured2.image_base64:
                user_prompt2 = self._build_user_prompt(
                    request,
                    game_display_name,
                    frame,
                    context,
                    active_correction,
                    extra_screen_note=f"Single frame captured because: {screen_reason}",
                    screen_status_note=(
                        "A single-frame game screenshot IS attached to this message. "
                        "Inspect it directly alongside telemetry and knowledge."
                    ),
                    visual_candidates=(
                        self._collect_visual_candidate_stages(frame)
                        if context.get("active_story_node") is None
                        else None
                    ),
                )
                try:
                    messages2 = self._build_messages(session, user_prompt2, captured=captured2)
                    resp2 = await self.llm_client.chat(
                        messages2,
                        response_format={"type": "json_object"},
                    )
                    metrics2 = {
                        "model": resp2.model,
                        "passes": 2,
                        "latency_ms": resp1.latency_ms + resp2.latency_ms,
                        "prompt_tokens": resp1.prompt_tokens + resp2.prompt_tokens,
                        "completion_tokens": resp1.completion_tokens + resp2.completion_tokens,
                        "reasoning_tokens": resp1.reasoning_tokens + resp2.reasoning_tokens,
                        "total_tokens": resp1.total_tokens + resp2.total_tokens,
                    }
                    answer2, _ = self._parse_llm_to_answer(
                        resp2.content,
                        request,
                        session_id,
                        context,
                        frame=frame,
                        used_screen=True,
                        screen_trigger_reason="llm_requested",
                        need_screen_requested=True,
                        capture_info=capture_info,
                        correction_applied=correction_applied,
                        llm_metrics=metrics2,
                    )
                    session.record(
                        request.question,
                        f"[{answer2.hud_hint.title}] {answer2.hud_hint.body}",
                    )
                    return answer2
                except Exception:
                    # Keep pass 1 answer with updated capture_info if pass 2 fails
                    pass

            answer1.need_screen_requested = True
            answer1.capture_info = capture_info

        session.record(
            request.question,
            f"[{answer1.hud_hint.title}] {answer1.hud_hint.body}",
        )
        return answer1

    async def answer(self, request: GuideRequest, frame: TelemetryFrame | None) -> HudHint:
        res = await self.ask(request, frame)
        return res.hud_hint

    def _build_fallback_bundle(
        self,
        request: GuideRequest,
        session_id: str,
        frame: TelemetryFrame | None,
        retrieval_query: str,
        *,
        correction_applied: bool,
        fallback_reason: str,
        capture_info: dict[str, Any] | None,
        used_screen: bool,
        screen_trigger_reason: str | None,
    ) -> ProgressiveBundle:
        tiers: dict[HintLevel, ProgressiveTierItem] = {}
        follow_ups: dict[HintLevel, str | None] = {
            "direction": "按快捷键查看战术思路 (L2)",
            "approach": "按快捷键查看分步解法 (L3)",
            "walkthrough": None,
        }
        ctx_summary: dict[str, Any] = {}
        for lvl in ("direction", "approach", "walkthrough"):
            lvl_typed: HintLevel = lvl  # type: ignore[assignment]
            ctx = (
                self.knowledge_engine.build_context(frame, query=retrieval_query, hint_level=lvl_typed)
                if frame is not None
                else {}
            )
            if not ctx_summary and ctx:
                ctx_summary = {
                    "chapter": ctx.get("chapter"),
                    "zone_id": ctx.get("zone_id"),
                    "zone_display_name": ctx.get("zone_display_name"),
                    "matched_card_ids": [c["card_id"] for c in (ctx.get("matched_cards") or [])],
                }
            req_lvl = GuideRequest(
                game_id=request.game_id,
                question=request.question,
                hint_level=lvl_typed,
                player_correction=request.player_correction,
                session_id=session_id,
            )
            fb = self._build_fallback_answer(
                req_lvl,
                session_id,
                ctx,
                correction_applied=correction_applied,
                fallback_reason=fallback_reason,
                advisory=LocalAdvisory.from_frame(frame),
            )
            tiers[lvl_typed] = ProgressiveTierItem(
                hud_hint=fb.hud_hint,
                missables=fb.missables,
                enemy_tactics=fb.enemy_tactics,
                follow_up_prompt=follow_ups[lvl_typed],
            )
        return ProgressiveBundle(
            game_id=request.game_id,
            session_id=session_id,
            tiers=tiers,
            used_screen=used_screen,
            screen_trigger_reason=screen_trigger_reason,
            capture_info=capture_info,
            correction_applied=correction_applied,
            fallback_used=True,
            fallback_reason=fallback_reason,
            llm_metrics={},
            context_summary=ctx_summary,
        )

    async def ask_progressive_bundle(
        self,
        request: GuideRequest,
        frame: TelemetryFrame | None,
    ) -> ProgressiveBundle:
        session = self._begin_request(request, frame)
        bundle = await self._ask_bundle(request, frame, session)
        self._check_current(session)
        return bundle

    async def _ask_bundle(
        self, request: GuideRequest, frame: TelemetryFrame | None, session: _GuideSession,
    ) -> ProgressiveBundle:
        session_id, active_correction = session.session_id, session.correction
        correction_applied = bool(active_correction)

        retrieval_query = (
            f"{active_correction} {request.question}".strip()
            if active_correction
            else request.question
        )
        if frame is not None:
            context = self.knowledge_engine.build_context(
                frame,
                query=retrieval_query,
                hint_level="walkthrough",
                card_limit=3,
            )
        else:
            context = {
                "game_id": request.game_id,
                "chapter": None,
                "zone_id": None,
                "zone_display_name": None,
                "objective_text": None,
                "hint_level": "walkthrough",
                "query": retrieval_query,
                "active_story_node": None,
                "matched_cards": [],
                "matched_enemies": [],
                "unlocked_enemies_catalog": [],
                "poi_match": None,
                "query_matched_pois": [],
                "suggested_hud_hint": None,
            }

        policy, trigger_reason = self._resolve_screen_policy(request, frame)
        if policy == "auto_defer":
            has_regional_cards = any(
                isinstance(c, dict) and c.get("card_type") != "mechanic"
                for c in (context.get("matched_cards") or [])
            )
            has_structured_knowledge = bool(
                context.get("active_story_node")
                or has_regional_cards
                or context.get("matched_enemies")
            )
            if not has_structured_knowledge:
                policy = "pre_capture"
                trigger_reason = "knowledge_gap"

        cache_key: tuple[Any, ...] | None = None
        if not request.image_path and not request.image_base64 and policy != "pre_capture":
            cache_key = self._build_bundle_cache_key(
                request,
                session_id,
                frame,
                context,
                active_correction,
            )
            if cache_key is not None:
                cached_entry = self._bundle_cache.get(cache_key)
                if cached_entry is not None:
                    cached_at, cached_bundle = cached_entry
                    if (time.monotonic() - cached_at) <= self._bundle_cache_ttl_sec:
                        l1_cached = cached_bundle.tiers["direction"].hud_hint
                        session.record(request.question, f"[{l1_cached.title}] {l1_cached.body}")
                        return cached_bundle.model_copy(
                            update={
                                "llm_metrics": {
                                    **(cached_bundle.llm_metrics or {}),
                                    "cache_hit": True,
                                    "latency_ms": 0,
                                }
                            }
                        )
                    self._bundle_cache.pop(cache_key, None)
        captured: CapturedFrame | None = None
        capture_info: dict[str, Any] | None = None
        extra_screen_note: str | None = None

        if policy == "pre_capture":
            captured = await asyncio.to_thread(
                self.screen_capture.capture,
                request.game_id,
                image_path=request.image_path,
                image_base64=request.image_base64,
                save=trigger_reason != "objective_pending",
            )
            self._check_current(session)
            capture_info = captured.metadata_dict()
            if not captured.ok:
                extra_screen_note = f"Screen capture attempted ({trigger_reason}) but unavailable: {captured.error}"

        used_screen = bool(captured and captured.ok)
        final_trigger_reason = trigger_reason if used_screen else None

        pending_without_evidence = (
            frame is not None and (frame.extensions or {}).get("guide_objective_pending") is True
            and not used_screen and not active_correction
        )
        if not self.llm_client.is_configured or pending_without_evidence:
            return self._build_fallback_bundle(
                request,
                session_id,
                frame,
                retrieval_query,
                correction_applied=correction_applied,
                fallback_reason="llm_not_configured" if not self.llm_client.is_configured else "objective_pending",
                capture_info=capture_info,
                used_screen=used_screen,
                screen_trigger_reason=final_trigger_reason,
            )

        game_display_name = self._display_name_for_game(request.game_id)
        screen_status_note = (
            "A single-frame game screenshot IS attached to this message. Inspect it directly alongside telemetry and knowledge."
            if used_screen
            else "No screenshot attached; use telemetry and unlocked knowledge only."
        )
        visual_candidates = (
            self._collect_visual_candidate_stages(frame)
            if used_screen and context.get("active_story_node") is None
            else None
        )
        user_prompt = self._build_user_prompt(
            GuideRequest(
                game_id=request.game_id,
                question=request.question,
                hint_level="walkthrough",
                player_correction=active_correction,
                session_id=session_id,
            ),
            game_display_name,
            frame,
            context,
            active_correction,
            extra_screen_note=extra_screen_note,
            screen_status_note=screen_status_note,
            include_enemies_catalog=used_screen,
            visual_candidates=visual_candidates,
        )

        messages: list[dict[str, Any]] = [{"role": "system", "content": _BUNDLE_SYSTEM_PROMPT}]
        history = session.history
        if history:
            messages.extend(list(history)[-2:])
        if used_screen and captured is not None and captured.image_base64:
            user_content: Any = [
                {"type": "text", "text": user_prompt},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{captured.mime_type};base64,{captured.image_base64}"},
                },
            ]
        else:
            user_content = user_prompt
        messages.append({"role": "user", "content": user_content})

        try:
            resp = await self.llm_client.chat(
                messages,
                response_format={"type": "json_object"},
                max_tokens=4096,
                temperature=0.0,
            )
            try:
                parsed = _extract_json_object(resp.content)
            except ValueError:
                resp = await self.llm_client.chat(
                    messages,
                    response_format={"type": "json_object"},
                    reasoning_effort="low",
                    max_tokens=6144,
                    temperature=0.0,
                )
                parsed = _extract_json_object(resp.content)
        except Exception as exc:
            return self._build_fallback_bundle(
                request,
                session_id,
                frame,
                retrieval_query,
                correction_applied=correction_applied,
                fallback_reason=f"llm_bundle_error: {exc}",
                capture_info=capture_info,
                used_screen=used_screen,
                screen_trigger_reason=final_trigger_reason,
            )

        try:
            cfg = self.knowledge_engine.load_pack(request.game_id).config
            divisor = cfg.zone_group_divisor
            prog_kinds = {k.lower() for k in cfg.progression_item_kinds}
        except Exception:
            divisor = None
            prog_kinds = {"key_item", "puzzle"}
        all_anchors = _collect_spatial_anchors(
            context,
            frame,
            progression_kinds=prog_kinds,
            query_tokens=_tokenize_query(request.question),
        )

        direction_deg = _resolve_direction_deg(parsed, context)

        raw_missables = parsed.get("missables")
        missables = (
            [str(item).strip() for item in raw_missables if str(item).strip()][:2]
            if isinstance(raw_missables, list)
            else []
        )

        raw_sections: dict[str, dict[str, Any]] = {}
        raw_templates_all: list[str] = []
        for lvl in ("direction", "approach", "walkthrough"):
            sec = parsed.get(lvl) if isinstance(parsed.get(lvl), dict) else {}
            raw_sections[lvl] = sec
            raw_templates_all.append(
                _sanitize_spatial_text(str(sec.get("body") or "").strip()) or "请结合当前目标与周边路径继续探索。"
            )
        target_poi_id = _resolve_target_poi_id(parsed, all_anchors, raw_templates_all)

        follow_ups: dict[HintLevel, str | None] = {
            "direction": "再按快捷键查看战术思路 (L2)",
            "approach": "再按快捷键查看分步解法 (L3)",
            "walkthrough": None,
        }
        tiers: dict[HintLevel, ProgressiveTierItem] = {}
        non_l1_templates: list[str] = []
        for lvl in ("direction", "approach", "walkthrough"):
            lvl_typed: HintLevel = lvl  # type: ignore[assignment]
            sec = raw_sections[lvl]
            title = _sanitize_spatial_text(str(sec.get("title") or "").strip()) or f"{lvl.upper()} 指引"
            raw_body_tpl = _sanitize_spatial_text(str(sec.get("body") or "").strip()) or "请结合当前目标与周边路径继续探索。"
            if lvl_typed == "direction":
                body_tpl = _strip_loc_placeholders(raw_body_tpl) or raw_body_tpl
                stored_tpl: str | None = None
            elif lvl_typed == "approach":
                body_tpl = _ensure_approach_loc_placeholder(raw_body_tpl, all_anchors, target_poi_id)
                stored_tpl = body_tpl if "{{" in body_tpl else None
                non_l1_templates.append(body_tpl)
            else:
                body_tpl = raw_body_tpl
                stored_tpl = body_tpl if "{{" in body_tpl else None
                non_l1_templates.append(body_tpl)

            body = render_inline_spatial_text(
                body_tpl,
                all_anchors,
                frame,
                as_html=False,
                zone_group_divisor=divisor,
            ) or body_tpl
            src_ref: str | None = None
            if lvl_typed == "walkthrough":
                raw_ref = sec.get("source_ref")
                if raw_ref:
                    src_ref = str(raw_ref)
                elif isinstance(context.get("suggested_hud_hint"), dict):
                    src_ref = context["suggested_hud_hint"].get("source_ref")
            tier_enemy_tactics = self._resolve_and_build_enemy_tactics(
                request.game_id,
                context,
                parsed.get("detected_enemy_ids"),
                lvl_typed,
            )
            tiers[lvl_typed] = ProgressiveTierItem(
                hud_hint=HudHint(
                    game_id=request.game_id,
                    hint_level=lvl_typed,
                    title=title,
                    body=body,
                    direction_deg=direction_deg,
                    source_ref=src_ref,
                ),
                body_template=stored_tpl,
                missables=[] if tier_enemy_tactics else missables,
                enemy_tactics=tier_enemy_tactics,
                follow_up_prompt=follow_ups[lvl_typed],
            )

        spatial_anchors = _select_referenced_anchors(all_anchors, non_l1_templates, target_poi_id)

        l1_hint = tiers["direction"].hud_hint
        self._check_current(session)
        session.record(request.question, f"[{l1_hint.title}] {l1_hint.body}")
        result = ProgressiveBundle(
            game_id=request.game_id,
            session_id=session_id,
            tiers=tiers,
            target_poi_id=target_poi_id,
            spatial_anchors=spatial_anchors,
            used_screen=used_screen,
            screen_trigger_reason=final_trigger_reason,
            capture_info=capture_info,
            correction_applied=correction_applied,
            fallback_used=False,
            fallback_reason=None,
            llm_metrics={
                "model": resp.model,
                "passes": 1,
                "latency_ms": resp.latency_ms,
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens,
                "reasoning_tokens": resp.reasoning_tokens,
                "total_tokens": resp.total_tokens,
            },
            context_summary={
                "chapter": context.get("chapter"),
                "zone_id": context.get("zone_id"),
                "zone_display_name": context.get("zone_display_name"),
                "matched_card_ids": [c["card_id"] for c in (context.get("matched_cards") or [])],
            },
        )
        if cache_key is not None and not used_screen:
            self._bundle_cache[cache_key] = (time.monotonic(), result)
        return result
