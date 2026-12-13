from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlparse

import aiohttp
from bs4 import BeautifulSoup
from pydantic import BaseModel, ConfigDict, Field

from core.knowledge import FileKnowledgeEngine, KnowledgeCard, StoryNode
from core.llm_client import OpenAICompatibleLlmClient, load_llm_config


class GuideSourceEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str = Field(min_length=1)
    url: str | None = None
    local_file: str | None = None
    lang: str = "zh"
    selector: str | None = None
    source_group: str | None = None


class ChapterSourceSpec(BaseModel):
    model_config = ConfigDict(extra="allow")

    chapter: int
    primary_sources: list[GuideSourceEntry] = Field(default_factory=list)
    verify_sources: list[GuideSourceEntry] = Field(default_factory=list)


class SourceManifest(BaseModel):
    model_config = ConfigDict(extra="allow")

    game_id: str = Field(min_length=1, pattern=r"^[a-z0-9_\-]+$")
    primary_language: str = "zh"
    audit_keywords: dict[str, list[str]] = Field(default_factory=dict)
    chapters: list[ChapterSourceSpec] = Field(default_factory=list)


class FetchedDocument(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    url: str | None = None
    local_file: str | None = None
    lang: str = "zh"
    source_group: str | None = None
    ok: bool = False
    text: str = ""
    error: str | None = None
    cached: bool = False


_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_VALID_CARD_TYPES = (
    "puzzle",
    "boss",
    "encounter",
    "tactic",
    "hazard",
    "weapon",
    "quest",
    "collectible",
    "treasure",
    "mechanic",
)

_DEFAULT_PRIMARY_MAX_CHARS = 48000
_DEFAULT_VERIFY_MAX_CHARS = 24000

_DEFAULT_AUDIT_KEYWORDS: dict[str, list[str]] = {
    "collectible": ["收集品", "人偶", "雕像", "collectible", "figurine"],
    "quest": ["悬赏", "支线", "委托", "quest", "request", "bounty"],
    "weapon": ["武器", "配件", "武器位置", "weapon", "attachment"],
    "locked_container": ["钥匙", "抽屉", "锁盒", "key", "locked"],
}

_SPATIAL_NEUTRAL_RULE = (
    "- **空间方位去视角化**：严禁在静态文案（L1/L2）中出现“左前方 / 右前方 / 正前方 / 左后方 / 右后方 / 正后方”等假设玩家朝向的相对方位词；"
    "请改用绝对地理方位（如“广场北侧”“二楼南窗”“东岸码头”）或地标锚点（如“火堆旁的高塔与双层木屋”），把“往哪转”交由游戏内实时坐标指针动态提示。"
)

_PROGRESSIVE_HINT_RULES = f"""- **渐进式三层信息梯度（节点与卡片均强制遵守，严禁 L1/L2 复制标题或互相复读）**：
  - `title`（4–16字）：纯短名词标题（如 `村长宅邸阁楼机关`），绝不能直接抄进 `direction` 或 `approach`；
  - `hints.direction`（L1 · 15–50字）：只提供观察方位、地标锚点、触发预警或前去方位；**禁止剧透具体密码/转法步骤**，且不得与 `title` 雷同；
  - `hints.approach`（L2 · 30–110字）：讲清解谜原理、Boss 弱点/克制打法、搜刮动线或路线取舍；**不要写成 `1. 2.` 编号流水账**，且必须比 `direction` 提供实质新增战术/逻辑信息；
  - `hints.walkthrough`（L3 · 2–6 条编号步骤）：以 `1. ` / `2. ` / `3. ` 换行的保姆级可执行点位、密码步数与防漏收尾。
{_SPATIAL_NEUTRAL_RULE}"""

_SYSTEM_PROMPT = f"""你是一个单机剧情/策略游戏的“多源攻略融合与三源交叉核对引擎”。
你的任务是根据给定的：
1) 本章游戏内部骨架字典（objective_id 与官方中文目标、zone_id 与中文地名、poi_id 与坐标点位、官方道具/武器/悬赏/敌人目录）
2) 多家独立中文主攻略文本（`PRIMARY:<站点组>`）
3) 英文 Wiki 攻略文本（`VERIFY:<站点组>`，交叉核对源）

严格按 JSON 格式抽取结构化攻略草稿，要求如下：
- **官方中文词表强约束**：所有地名、关键道具、珍宝、武器、悬赏任务与敌人名称必须优先采用输入字典（`zones`、`reference_items`、`reference_quests`、`reference_enemies`）中的官方中文名称，主动纠正攻略站的错别字、错译或旧称呼。
- **三源 2:1 多数投票与交叉核对**：
  - 优先融合两家中文主源的路线细节、防漏收集与英文核对源的谜题步数/触发条件/Boss弱点；
  - 若 >=2 个独立来源实质一致，verification_status 设为 `"verified"` 并采信多数共识（无需报冲突）；
  - 若仅有单源提及且其他源未提及，设为 `"primary_only"`；
  - 仅在各方存在无法收敛为多数共识的实质性数值/谜题解法/路线顺序分歧时，设为 `"conflict"` 并在 `conflicts` 数组写明各自表述与裁决建议。
- **严谨 ID 对齐**：只能填写输入字典中实际存在的 `objective_id`、`zone_id`、`poi_id`、`quest_ids`、`enemy_kinds`！每个对象只选实际经过/所在的 1-4 个核心 `zone_id`。
{_PROGRESSIVE_HINT_RULES}"""


def _infer_source_group(entry: GuideSourceEntry) -> str:
    if entry.source_group and entry.source_group.strip():
        return entry.source_group.strip().lower()
    if entry.url:
        host = urlparse(entry.url).netloc.lower()
        if host.startswith("www."):
            host = host[4:]
        parts = [p for p in host.split(".") if p]
        if len(parts) >= 2:
            return parts[-2]
        if host:
            return host
    if entry.local_file:
        return "local"
    return "default"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def _decode_html_bytes(raw: bytes) -> str:
    head = raw[:2048].decode("ascii", errors="ignore").lower()
    if "gb2312" in head or "gbk" in head or "gb18030" in head:
        try:
            return raw.decode("gb18030")
        except UnicodeDecodeError:
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _clean_html_to_text(html_raw: str, selector: str | None = None) -> str:
    if "<" not in html_raw and ">" not in html_raw:
        lines = [ln.strip() for ln in html_raw.splitlines() if ln.strip()]
        return "\n".join(lines)

    try:
        soup = BeautifulSoup(html_raw, "lxml")
    except Exception:
        soup = BeautifulSoup(html_raw, "html.parser")

    for tag in soup.find_all(["script", "style", "nav", "footer", "aside", "noscript", "iframe", "ins"]):
        tag.decompose()
    for chrome in soup.select(
        ".page, .pagination, .dedecms_pages, .pages, .nextpage, .prepage, "
        ".gs_ccs_solve, .page_css, .Content_Paging, .gs_comment"
    ):
        chrome.decompose()

    root: Any = None
    if selector:
        matches = soup.select(selector)
        if matches:
            root = matches
    if root is None:
        for fallback in ("article", "main", ".entry-content", ".news_warp_center", ".Mid2L_con", "body"):
            matches = soup.select(fallback)
            if matches:
                root = matches[0]
                break
    if root is None:
        root = soup

    raw_text = (
        "\n".join(el.get_text("\n", strip=True) for el in root)
        if isinstance(root, list)
        else root.get_text("\n", strip=True)
    )

    cleaned_lines: list[str] = []
    for ln in raw_text.splitlines():
        s = re.sub(r"\s+", " ", ln).strip()
        if not s:
            continue
        if s in ("上一页", "下一页", "首页", "尾页", "返回顶部", "目录", "展开", "收起"):
            continue
        if re.fullmatch(r"第\s*\d+\s*页|共\s*\d+\s*页|\d+", s):
            continue
        if re.search(r"本文由.+制作发布|更多相关内容请关注|未经允许禁止转载", s):
            continue
        cleaned_lines.append(s)
    return "\n".join(cleaned_lines)


async def fetch_source_document(
    entry: GuideSourceEntry,
    *,
    cache_dir: Path | None = None,
    refresh_cache: bool = False,
    timeout_sec: float = 20.0,
    session: aiohttp.ClientSession | None = None,
) -> FetchedDocument:
    """Fetch and clean HTML/text from local_file or public URL with disk caching."""
    group = _infer_source_group(entry)
    if entry.local_file:
        lp = Path(entry.local_file)
        if not lp.exists():
            return FetchedDocument(
                name=entry.name,
                local_file=entry.local_file,
                lang=entry.lang,
                source_group=group,
                ok=False,
                error=f"local_file_not_found: {lp}",
            )
        raw_html = _decode_html_bytes(lp.read_bytes())
        text = _clean_html_to_text(raw_html, selector=entry.selector)
        return FetchedDocument(
            name=entry.name,
            local_file=entry.local_file,
            lang=entry.lang,
            source_group=group,
            ok=bool(text),
            text=text,
            error=None if text else "empty_content",
        )

    if not entry.url:
        return FetchedDocument(
            name=entry.name,
            lang=entry.lang,
            source_group=group,
            ok=False,
            error="missing_url_and_local_file",
        )

    cache_key = hashlib.sha256(f"{entry.url}|{entry.selector or ''}".encode("utf-8")).hexdigest()[:12]
    cache_file = (cache_dir / f"{cache_key}.json") if cache_dir is not None else None
    if cache_file is not None and not refresh_cache and cache_file.exists():
        try:
            cached_data = json.loads(cache_file.read_text(encoding="utf-8"))
            if cached_data.get("ok") and cached_data.get("text"):
                return FetchedDocument(
                    name=entry.name,
                    url=entry.url,
                    lang=entry.lang,
                    source_group=group,
                    ok=True,
                    text=str(cached_data["text"]),
                    cached=True,
                )
        except Exception:
            pass

    own_session = session is None
    active_session = session or aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout_sec),
        headers={"User-Agent": _DEFAULT_USER_AGENT},
    )
    try:
        async with active_session.get(entry.url, allow_redirects=True) as resp:
            if resp.status != 200:
                return FetchedDocument(
                    name=entry.name,
                    url=entry.url,
                    lang=entry.lang,
                    source_group=group,
                    ok=False,
                    error=f"HTTP {resp.status}",
                )
            raw_bytes = await resp.read()
        raw_html = _decode_html_bytes(raw_bytes)
        text = _clean_html_to_text(raw_html, selector=entry.selector)
        if cache_file is not None and text:
            _atomic_write_text(
                cache_file,
                json.dumps(
                    {
                        "name": entry.name,
                        "url": entry.url,
                        "lang": entry.lang,
                        "source_group": group,
                        "ok": True,
                        "text": text,
                        "fetched_at": _utc_now_iso(),
                    },
                    ensure_ascii=False,
                    indent=1,
                ),
            )
        return FetchedDocument(
            name=entry.name,
            url=entry.url,
            lang=entry.lang,
            source_group=group,
            ok=bool(text),
            text=text,
            error=None if text else "empty_content",
        )
    except Exception as exc:
        return FetchedDocument(
            name=entry.name,
            url=entry.url,
            lang=entry.lang,
            source_group=group,
            ok=False,
            error=str(exc),
        )
    finally:
        if own_session:
            await active_session.close()


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("LLM output did not contain a valid JSON object")
        parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError("Extracted JSON root must be an object")
    return parsed


def _join_docs_text_by_group(
    docs: list[FetchedDocument],
    tag_prefix: str,
    total_max_chars: int,
) -> str:
    """Fairly split character budget across source groups and pages inside each group."""
    ok_docs = [d for d in docs if d.ok and d.text]
    if not ok_docs or total_max_chars <= 0:
        return ""

    groups: dict[str, list[FetchedDocument]] = {}
    for d in ok_docs:
        grp = (d.source_group or "").strip() or "default"
        groups.setdefault(grp, []).append(d)

    blocks: list[str] = []
    remaining_total = total_max_chars
    group_names = list(groups.keys())

    for g_idx, gname in enumerate(group_names):
        gdocs = groups[gname]
        remaining_groups = len(group_names) - g_idx
        group_budget = remaining_total // remaining_groups
        if group_budget <= 120:
            continue

        remaining_in_group = group_budget
        used_in_group = 0
        for p_idx, doc in enumerate(gdocs):
            remaining_pages = len(gdocs) - p_idx
            page_budget = remaining_in_group // remaining_pages
            loc = doc.url or doc.local_file or doc.name
            header = f"\n[{tag_prefix}:{gname} | {doc.name} | {loc}]\n"
            if page_budget <= len(header) + 60:
                continue
            avail = page_budget - len(header)
            slice_text = doc.text[:avail]
            chunk = header + slice_text
            blocks.append(chunk)
            used = len(chunk)
            used_in_group += used
            remaining_in_group -= used

        remaining_total -= used_in_group

    return "\n".join(blocks).strip()


def _normalize_cmp_text(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(text or "").lower())


def _text_similarity(a: str, b: str) -> float:
    na = _normalize_cmp_text(a)
    nb = _normalize_cmp_text(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


_EGOCENTRIC_DIRECTION_RE = re.compile(r"左前方|右前方|正前方|左后方|右后方|正后方")


def validate_progressive_diversity(
    title: str,
    hints: dict[str, Any],
    *,
    is_story_node: bool = False,
) -> list[str]:
    """Deterministically enforce progressive L1 -> L2 -> L3 non-duplication and spatial neutrality."""
    t_str = str(title or "").strip()
    direction = str((hints or {}).get("direction") or "").strip()
    approach = str((hints or {}).get("approach") or "").strip()
    walkthrough = str((hints or {}).get("walkthrough") or "").strip()

    t_norm = _normalize_cmp_text(t_str)
    d_norm = _normalize_cmp_text(direction)
    a_norm = _normalize_cmp_text(approach)
    w_norm = _normalize_cmp_text(walkthrough)

    violations: list[str] = []
    if len(direction) < 10:
        violations.append("direction_missing_or_short")
    if len(approach) < 18:
        violations.append("approach_missing_or_short")

    if d_norm and t_norm:
        if (
            d_norm == t_norm
            or SequenceMatcher(None, t_norm, d_norm).ratio() >= 0.72
            or (t_norm in d_norm and len(d_norm) <= len(t_norm) + 4)
        ):
            violations.append("direction_equals_title")

    if a_norm and t_norm:
        if a_norm == t_norm or SequenceMatcher(None, t_norm, a_norm).ratio() >= 0.72:
            violations.append("approach_equals_title")

    if a_norm and d_norm:
        if a_norm == d_norm or SequenceMatcher(None, d_norm, a_norm).ratio() >= 0.72:
            violations.append("approach_duplicates_direction")

    step_lines = [
        ln
        for ln in walkthrough.splitlines()
        if re.match(r"^\s*\d+[\.\、\)]", ln.strip())
    ]
    if len(step_lines) < 2:
        violations.append("walkthrough_missing_steps")

    if a_norm and w_norm and SequenceMatcher(None, a_norm, w_norm).ratio() >= 0.78:
        violations.append("walkthrough_duplicates_approach")

    if _EGOCENTRIC_DIRECTION_RE.search(f"{direction} {approach}"):
        violations.append("egocentric_direction_in_hints")

    if is_story_node and len(walkthrough) > 220:
        violations.append("walkthrough_too_long")

    return violations


def audit_chapter_coverage(
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    cards: list[dict[str, Any]],
    audit_keywords: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Scan cleaned source text for collectible/quest/weapon keywords missing from extracted cards."""
    keywords_map = audit_keywords or _DEFAULT_AUDIT_KEYWORDS
    source_blob = "\n".join(
        d.text.lower() for d in [*primary_docs, *verify_docs] if d.ok and d.text
    )

    card_blobs: list[str] = []
    card_types: set[str] = set()
    for c in cards:
        if not isinstance(c, dict):
            continue
        card_types.add(str(c.get("card_type") or "").strip().lower())
        h = c.get("hints") if isinstance(c.get("hints"), dict) else {}
        parts = [
            str(c.get("title") or ""),
            str(c.get("card_type") or ""),
            " ".join(str(t) for t in (c.get("tags") or [])),
            str(h.get("direction") or ""),
            str(h.get("approach") or ""),
            str(h.get("walkthrough") or ""),
        ]
        card_blobs.append(" ".join(parts).lower())
    all_cards_blob = "\n".join(card_blobs)

    present_in_source: list[str] = []
    covered: list[str] = []
    missing_categories: list[str] = []

    for category, kw_list in keywords_map.items():
        kws = [str(k).strip().lower() for k in (kw_list or []) if str(k).strip()]
        if not kws:
            continue
        in_source = any(kw in source_blob for kw in kws)
        in_cards = (category.lower() in card_types) or any(kw in all_cards_blob for kw in kws)
        if in_source:
            present_in_source.append(category)
            if in_cards:
                covered.append(category)
            else:
                missing_categories.append(category)
        elif in_cards:
            covered.append(category)

    return {
        "present_in_source": present_in_source,
        "covered": covered,
        "missing_categories": missing_categories,
    }


def _strip_markup_tags(text: Any) -> str:
    cleaned = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _build_chapter_context_obj(
    game_id: str,
    chapter: int,
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    existing_pack: Any | None = None,
) -> dict[str, Any]:
    objectives = chapter_index.get("skeleton_objectives") or []
    zones = chapter_index.get("zones") or []
    pois = chapter_index.get("pois") or []
    priority_kinds = {
        "weapon",
        "key_item",
        "puzzle",
        "treasure",
        "attachment",
        "small_key",
        "valuable",
        "collectible",
    }
    items = [
        f"{it.get('name')} ({it.get('kind')})"
        for it in (catalog_index.get("items") or [])
        if str(it.get("kind") or "").lower() in priority_kinds and it.get("name")
    ][:120]

    quests: list[dict[str, Any]] = []
    for q in catalog_index.get("quests") or []:
        if not isinstance(q, dict):
            continue
        hint_clean = _strip_markup_tags(q.get("complete_hint"))
        if not hint_clean:
            continue
        q_entry: dict[str, Any] = {
            "quest_id": q.get("quest_id"),
            "enum_name": q.get("enum_name"),
            "complete_hint": hint_clean,
        }
        loc_clean = _strip_markup_tags(q.get("clear_hint_pos_text"))
        if loc_clean:
            q_entry["clear_hint_pos_text"] = loc_clean
        quests.append(q_entry)

    reference_enemies: list[dict[str, Any]] = []
    if existing_pack is not None and getattr(existing_pack, "enemies", None):
        for e in existing_pack.enemies:
            reference_enemies.append(
                {
                    "name": e.name,
                    "tier": e.tier,
                    "kind_names": list(e.kind_names),
                }
            )

    ctx: dict[str, Any] = {
        "game_id": game_id,
        "chapter": chapter,
        "objectives": [
            {
                "objective_id": o.get("objective_id"),
                "title": o.get("title"),
                "candidate_zone_ids": o.get("preferred_zone_ids") or [],
            }
            for o in objectives
        ],
        "zones": [
            {"zone_id": str(z.get("zone_id")), "display_name": z.get("display_name")}
            for z in zones
        ],
        "pois": [
            {
                "poi_id": p.get("poi_id"),
                "name": p.get("name"),
                "category": p.get("category"),
                "zone_id": str(p.get("zone_id")),
            }
            for p in pois[:60]
        ],
        "reference_items": items,
        "reference_quests": quests,
    }
    if reference_enemies:
        ctx["reference_enemies"] = reference_enemies
    return ctx


def _join_chapter_sources(
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    *,
    primary_max_chars: int = _DEFAULT_PRIMARY_MAX_CHARS,
    verify_max_chars: int = _DEFAULT_VERIFY_MAX_CHARS,
) -> tuple[str, str]:
    primary_text = (
        _join_docs_text_by_group(primary_docs, "PRIMARY", primary_max_chars)
        or "(无可用中文主源文本)"
    )
    verify_text = (
        _join_docs_text_by_group(verify_docs, "VERIFY", verify_max_chars)
        or "(无可用英文核对源文本)"
    )
    return primary_text, verify_text


def _build_story_nodes_prompt(
    context_obj: dict[str, Any],
    primary_text: str,
    verify_text: str,
) -> str:
    return (
        "【任务阶段 1/3：主线目标推进流与按区拆分 (`story_nodes`)】\n"
        "请基于以下游戏本章内部字典与完整三源攻略原文，为上方 `objectives` 中的**每一个** `objective_id` 融合抽取结构化主线推进节点。\n"
        "**按区域自动拆分大目标（关键规则）**：\n"
        "- 若某一个 `objective_id` 在同一目标下横跨 **>= 3 个不同区域**或包含多个连续玩法阶段（例如整章仅有一个 `objective_id`，或包含“战后搜刮当前区 → 穿过下一个大区 → 最终决战/终点”多个明显路段），"
        "**必须按区域/阶段将其拆分成 2–4 个共享该 `objective_id` 的独立子节点**！\n"
        "- 拆分后的每个子节点通过不同的 `sub_slug`（纯英文短标识，如 `factory`、`valley`、`manor`、`village_cleanup`）与互不重叠的 `preferred_zone_ids`（每个节点仅填该小阶段实际所在的 **1–3 个核心 `zone_id`**）严格区分，确保玩家走到哪个区域就只触发对应节点，绝不把整章塞进单个 `L3`。\n"
        "- 每个节点（无论是否拆分）的 `hints.walkthrough`（L3）必须精炼聚焦本小阶段：**2–4 条短编号步骤，总字数严格控制在 <= 180 字**（深度机关细节已由知识卡片承接，主线节点只写推进主轴）。\n"
        "- L1/L2 文案严禁使用“左前方/右前方/正前方/左后方/右后方”等相对玩家朝向词，一律改用绝对地理方位或地标锚点。\n\n"
        f"### 本章内部字典\n```json\n{json.dumps(context_obj, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 中文主攻略原文（按来源均分）\n{primary_text}\n\n"
        f"### 英文核对攻略原文\n{verify_text}\n\n"
        "### 输出 JSON 格式要求\n"
        "只输出一个 JSON 对象，包含 `story_nodes` 与 `conflicts` 两个数组：\n"
        "- `story_nodes`: 覆盖 `objectives` 中的全部 `objective_id`（大跨度目标按区域拆为多条）。每个元素包含：\n"
        "  - `objective_id`、`sub_slug`（可选但拆分大目标时必填，小写英文下划线，如 `village_cleanup` / `valley`）、`title`（<=16字纯名词短标题）\n"
        "  - `preferred_zone_ids`（仅选本子节点实际经过的 1-3 个核心 `zone_id`，拆分节点间尽量不重叠）\n"
        "  - `recommended_poi_ids`（<=4 个，必须来自 `pois`）\n"
        "  - `hints`: `{\"direction\": \"L1 15-50字：当前方向与地标锚点（用绝对方位/地标，禁用左前方等视角词），不与title相同\", "
        "\"approach\": \"L2 30-100字：本小阶段路线取舍与核心战术逻辑，不写编号步骤，不复读L1\", "
        "\"walkthrough\": \"L3 2-4条短编号可执行步骤（1. ...\\n2. ...，总计<=180字）\"}`\n"
        "  - `missables`: <=3 条本小阶段核心防漏提醒（免费枪械与小刀等近战武器优先，其次关键道具与可错过珍宝）\n"
        "  - `verification_status` (`\"verified\"` / `\"primary_only\"` / `\"conflict\"`)、`verification_note`。\n"
        "- `conflicts`: 若三源比对后仍有无法达成 2:1 多数共识的实质分歧，列出 `{target, primary_claim, verify_claim, resolution_note}`；无分歧则 `[]`。\n"
    )


def _build_tactic_puzzle_cards_prompt(
    context_obj: dict[str, Any],
    primary_text: str,
    verify_text: str,
) -> str:
    return (
        "【任务阶段 2A/3：机关解谜、Boss/高危伏击战与同伴/地形机制卡片（不设数量上限）】\n"
        "请基于以下本章内部字典与三源攻略原文，尽可能全面地深挖并拆分为独立细粒度卡片，**绝不合并、绝不遗漏**：\n"
        "1. 本章**每一处机关谜题、密码锁、图案转盘、石板/钟表/天平/电路终端谜题**（`card_type=\"puzzle\"`）：若辅助/标准难度与硬核/专家难度解法不同，务必填入 `difficulty_variants` 字典（例如 `{\"Standard\": \"...\", \"Hardcore\": \"...\"}`）；\n"
        "2. 本章**每一场 Boss 战、精英怪初见、多怪围攻/高危房间与伏击点**（`card_type=\"boss\"` / `\"encounter\"` / `\"tactic\"`）：若匹配 `reference_enemies` 中的敌人，务必填写 `enemy_kinds`（使用其 `kind_names`）；\n"
        "3. 本章**重要环境陷阱、可垮塌建筑与同伴专属协作机制**（`card_type=\"hazard\"` / `\"mechanic\"`）：**仅当该卡内容严格依赖同伴同行在场才有效时**，才设 `requires_partner=true`，常规房间与单人可解机关一律 `requires_partner=false`。\n\n"
        f"### 本章内部字典\n```json\n{json.dumps(context_obj, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 中文主攻略原文\n{primary_text}\n\n"
        f"### 英文核对攻略原文\n{verify_text}\n\n"
        "### 输出 JSON 格式要求\n"
        "只输出一个 JSON 对象 `{\"cards\": [...], \"conflicts\": [...]}`（`cards` 数量不限，宁细勿漏）：\n"
        "每张卡必须包含：\n"
        "- `card_id`（简洁小写英文下划线，如 `quarry_hex_puzzle`）\n"
        "- `card_type`（`puzzle` / `boss` / `encounter` / `tactic` / `hazard` / `mechanic`）\n"
        "- `title`（4-16字短标题，禁止当 L1/L2 复读）\n"
        "- `zone_ids`（1-4 个对应 `zone_id`）、`enemy_kinds`（可选，来自 `reference_enemies`）、`requires_partner`（布尔值）、`difficulty_variants`（可选字典）、`tags`\n"
        "- `hints`: 严格三层递增，严禁互相复制，且**L1/L2 禁用“左前方/右前方/正前方/左后方/右后方”等相对视角词**：\n"
        "  - `direction`（L1 · 15-50字：只给绝对地理方位/地标触发线索，不直接报密码或步数，不可等于标题）\n"
        "  - `approach`（L2 · 30-110字：只讲机关机制原理、Boss 弱点/克制思路或走位原则，禁止编号流水账，不可复读 L1）\n"
        "  - `walkthrough`（L3 · 2-6条 `1. ...\\n2. ...` 编号可执行步骤，给出完整解法/实操步骤）\n"
        "- `verification_status` (`\"verified\"` / `\"primary_only\"` / `\"conflict\"`)。\n"
    )


def _build_collectible_cards_prompt(
    context_obj: dict[str, Any],
    primary_text: str,
    verify_text: str,
    existing_titles: list[str],
) -> str:
    return (
        "【任务阶段 2B/3：武器配件、悬赏任务、隐藏人偶与全收集防漏卡片（不设数量上限，严禁合并遗漏）】\n"
        "请仔细核对三源攻略正文，把本章**所有收集向与防漏向细节**逐项拆成独立细粒度卡片（避免与阶段 2A 重复）。\n"
        "必须逐项排查并确保以下 6 类内容全部有独立卡片：\n"
        "1. **地图免费武器与武器配件**（`card_type=\"weapon\"`，最高优先级，写清房间楼层/箱柜/触发路线）；\n"
        "2. **每一项支线/蓝色悬赏任务**（`card_type=\"quest\"`）：对照 `reference_quests` 绑定精确 `quest_ids`（数字ID列表），在 L3 编号步骤中**一一列全所有目标点位**（如每枚蓝色徽章/每只老鼠/指定收集物）；\n"
        "3. **本章隐藏收藏品/破坏物（如发条城主人偶）**（`card_type=\"collectible\"`）：只要攻略提到必单独建 1 张卡，写清听声/方位锚点与精准射击点位；\n"
        "4. **带锁抽屉与小钥匙配对**（`card_type=\"treasure\"` / `\"collectible\"`）：写清钥匙拾取位置与可开启抽屉房间；\n"
        "5. **特殊钥匙柜/神龛/双人协作反锁屋与墙缝收集**（`card_type=\"treasure\"` / `\"collectible\"`）；\n"
        "6. **过章不可逆点前必拿的高价值珍宝与特殊保值技巧**（`card_type=\"treasure\"`）：单向门/电梯/缆车前高价值宝石或特殊不贬值拿法。\n\n"
        f"### 已抽取卡片标题（请勿重复抽取完全相同的卡片）\n{json.dumps(existing_titles, ensure_ascii=False)}\n\n"
        f"### 本章内部字典\n```json\n{json.dumps(context_obj, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 中文主攻略原文\n{primary_text}\n\n"
        f"### 英文核对攻略原文\n{verify_text}\n\n"
        "### 输出 JSON 格式要求\n"
        "只输出一个 JSON 对象 `{\"cards\": [...], \"conflicts\": [...]}`（数量不设上限，能细拆尽量细拆）：\n"
        "每张卡必须包含：\n"
        "- `card_id`（小写英文下划线）、`card_type`（`weapon` / `quest` / `collectible` / `treasure`）、`title`（4-16字短标题）\n"
        "- `zone_ids`（1-4个 `zone_id`）、`quest_ids`（若为悬赏/委托必填，来自 `reference_quests`）、`requires_partner`（仅纯双人托举卡为 true）、`tags`\n"
        "- `hints`: 严格三层递增，严禁互相复制或抄标题，且**L1/L2 禁用“左前方/右前方/正前方/左后方/右后方”等相对视角词**：\n"
        "  - `direction`（L1 · 15-50字：前置条件、绝对地理方位/地标或防错过警告，不可等于标题）\n"
        "  - `approach`（L2 · 30-110字：排查区域范围、先后动线或技巧原理，不写编号清单，不可复读 L1）\n"
        "  - `walkthrough`（L3 · 2-6条 `1. ...\\n2. ...` 编号逐点定位列表）\n"
        "- `verification_status` (`\"verified\"` / `\"primary_only\"` / `\"conflict\"`)。\n"
    )


def _build_coverage_supplement_prompt(
    context_obj: dict[str, Any],
    primary_text: str,
    verify_text: str,
    existing_titles: list[str],
    missing_categories: list[str],
    missing_keywords: dict[str, list[str]],
) -> str:
    return (
        "【任务阶段 3A：章节漏项定向补抽】\n"
        "代码覆盖审计发现本章攻略正文中明确存在以下关键类别词，但现有卡片尚未涵盖。请补充对应缺失卡片：\n"
        f"- 缺失类别: {json.dumps(missing_categories, ensure_ascii=False)}\n"
        f"- 对应关键词线索: {json.dumps(missing_keywords, ensure_ascii=False)}\n"
        f"- 已存在卡片标题（勿重复）: {json.dumps(existing_titles, ensure_ascii=False)}\n\n"
        f"### 本章内部字典\n```json\n{json.dumps(context_obj, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 中文主攻略原文\n{primary_text}\n\n"
        f"### 英文核对攻略原文\n{verify_text}\n\n"
        "只输出 JSON 对象 `{\"cards\": [...]}`，每张卡遵循标准 schema 与严格 L1/L2/L3 梯度（L1!=title、L2!=L1、L3>=2条编号步骤）。\n"
    )


def _build_diversity_repair_prompt(
    failing_items: list[dict[str, Any]],
    primary_text: str,
    verify_text: str,
) -> str:
    return (
        "【任务阶段 3B：L1/L2/L3 梯度、空间去视角化与精炼返修】\n"
        "以下条目未通过三层渐进式文案质量门禁（可能原因：复制标题、L1/L2 复读、过短、缺少编号步骤、"
        "含 `egocentric_direction_in_hints`（出现了“左前方/右前方/正前方/左后方/右后方”等相对玩家朝向词），或 `walkthrough_too_long`（主线节点 L3 超过 220 字））。\n"
        "请保持原本标题与攻略事实完全准确，结合攻略原文为每一条重写规范的 `hints`：\n"
        "- `direction`（L1）：15–50 字，只给绝对地理方位或地标预警（**严禁“左前方/右前方/正前方/左后方/右后方”**），**不剧透密码、不等于标题**\n"
        "- `approach`（L2）：30–110 字，讲清机制原理/战术克制/路线逻辑（同样禁用“左前方”等视角词），**不写编号流水账、不等于 L1 或标题**\n"
        "- `walkthrough`（L3）：至少 2 条 `1. ...\\n2. ...` 编号可执行步骤；若为 `story_node`（主线节点），务必精炼为 2–4 条短步骤且**总字数 <= 180 字**\n\n"
        f"### 待返修条目\n```json\n{json.dumps(failing_items, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 攻略参考原文\n{primary_text}\n\n{verify_text}\n\n"
        "只输出一个 JSON 对象：`{\"repaired_items\": [{\"id\": \"原始id\", \"hints\": {\"direction\": \"...\", \"approach\": \"...\", \"walkthrough\": \"...\"}}]}`。\n"
    )


def _accumulate_metrics(agg: dict[str, Any], metrics: dict[str, Any]) -> None:
    if not metrics:
        return
    if metrics.get("model"):
        agg["model"] = metrics["model"]
    agg["passes"] = int(agg.get("passes", 0)) + 1
    for key in ("latency_ms", "prompt_tokens", "completion_tokens", "total_tokens"):
        val = metrics.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            agg[key] = int(agg.get(key, 0)) + int(val)


async def _call_llm_json(
    llm_client: OpenAICompatibleLlmClient,
    messages: list[dict[str, Any]],
    *,
    label: str,
    retry_delay_sec: float = 3.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    last_exc: Exception | None = None
    attempts = [
        {"reasoning_effort": "low", "max_tokens": 16384},
        {"reasoning_effort": "none", "max_tokens": 8192},
    ]
    for attempt_idx, params in enumerate(attempts):
        resp = None
        for net_try in range(2):
            try:
                resp = await llm_client.chat(
                    messages,
                    response_format={"type": "json_object"},
                    reasoning_effort=params["reasoning_effort"],
                    max_tokens=params["max_tokens"],
                    temperature=0.0,
                )
                break
            except Exception as exc:
                last_exc = exc
                if net_try == 0:
                    if retry_delay_sec > 0:
                        await asyncio.sleep(retry_delay_sec)
                    continue
                resp = None
        if resp is None:
            continue
        try:
            parsed = _extract_json_object(resp.content)
            metrics = {
                "model": resp.model,
                "latency_ms": resp.latency_ms,
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens,
                "total_tokens": resp.total_tokens,
            }
            return parsed, metrics
        except Exception as exc:
            last_exc = exc
            if attempt_idx == 0:
                continue
    raise ValueError(f"{label} JSON extraction failed: {last_exc}") from last_exc


def _build_extraction_prompt(
    game_id: str,
    chapter: int,
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    existing_pack: Any | None = None,
) -> str:
    context_obj = _build_chapter_context_obj(
        game_id=game_id,
        chapter=chapter,
        chapter_index=chapter_index,
        catalog_index=catalog_index,
        existing_pack=existing_pack,
    )
    primary_text, verify_text = _join_chapter_sources(primary_docs, verify_docs)
    return _build_story_nodes_prompt(context_obj, primary_text, verify_text)


async def extract_chapter_draft(
    game_id: str,
    chapter: int,
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    llm_client: OpenAICompatibleLlmClient,
    existing_pack: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run multi-pass (Pass 1 + Pass 2A + Pass 2B) LLM extraction for a single chapter."""
    context_obj = _build_chapter_context_obj(
        game_id=game_id,
        chapter=chapter,
        chapter_index=chapter_index,
        catalog_index=catalog_index,
        existing_pack=existing_pack,
    )
    primary_text, verify_text = _join_chapter_sources(primary_docs, verify_docs)
    agg_metrics: dict[str, Any] = {
        "passes": 0,
        "latency_ms": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }

    # Pass 1: StoryNodes
    p1_raw, m1 = await _call_llm_json(
        llm_client,
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _build_story_nodes_prompt(context_obj, primary_text, verify_text)},
        ],
        label=f"Ch{chapter} Pass1(story_nodes)",
    )
    _accumulate_metrics(agg_metrics, m1)

    # Pass 2A: Puzzles / Bosses / Encounters / Tactics / Hazards
    p2a_raw, m2a = await _call_llm_json(
        llm_client,
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _build_tactic_puzzle_cards_prompt(context_obj, primary_text, verify_text)},
        ],
        label=f"Ch{chapter} Pass2A(tactic_puzzle)",
    )
    _accumulate_metrics(agg_metrics, m2a)
    p2a_cards = p2a_raw.get("cards") if isinstance(p2a_raw.get("cards"), list) else []
    p2a_titles = [
        str(c.get("title")).strip()
        for c in p2a_cards
        if isinstance(c, dict) and str(c.get("title") or "").strip()
    ]

    # Pass 2B: Weapons / Quests / Collectibles / Treasures
    p2b_raw, m2b = await _call_llm_json(
        llm_client,
        [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": _build_collectible_cards_prompt(
                    context_obj,
                    primary_text,
                    verify_text,
                    p2a_titles,
                ),
            },
        ],
        label=f"Ch{chapter} Pass2B(collectibles)",
    )
    _accumulate_metrics(agg_metrics, m2b)
    p2b_cards = p2b_raw.get("cards") if isinstance(p2b_raw.get("cards"), list) else []

    merged_conflicts: list[Any] = []
    for part in (p1_raw, p2a_raw, p2b_raw):
        c_list = part.get("conflicts")
        if isinstance(c_list, list):
            merged_conflicts.extend(c_list)

    merged_draft = {
        "story_nodes": p1_raw.get("story_nodes") if isinstance(p1_raw.get("story_nodes"), list) else [],
        "cards": [*p2a_cards, *p2b_cards],
        "conflicts": merged_conflicts,
    }
    return merged_draft, agg_metrics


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


def _coerce_id(raw: Any) -> int | str:
    s = str(raw).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def _sanitize_card_slug(raw_id: str, game_id: str, chapter: int) -> str:
    slug = re.sub(r"[^a-z0-9_]+", "_", str(raw_id or "").strip().lower()).strip("_")
    prefix_full = f"{game_id}_ch{chapter}_"
    if slug.startswith(prefix_full):
        slug = slug[len(prefix_full) :]
    elif slug.startswith(f"ch{chapter}_"):
        slug = slug[len(f"ch{chapter}_") :]
    elif slug.startswith(f"{game_id}_"):
        slug = slug[len(f"{game_id}_") :]
    slug = slug.strip("_") or "card"
    return f"{prefix_full}{slug}"


def _build_valid_vocab(
    catalog_index: dict[str, Any],
    existing_pack: Any | None,
) -> dict[str, Any]:
    valid_zones: set[str] = {str(k) for k in (catalog_index.get("zones_by_id") or {}).keys()}
    valid_pois: set[str] = {
        str(p.get("poi_id"))
        for ch_data in (catalog_index.get("chapters") or {}).values()
        if isinstance(ch_data, dict)
        for p in (ch_data.get("pois") or [])
        if isinstance(p, dict) and p.get("poi_id")
    }
    valid_quest_ids: set[str] = {
        str(q.get("quest_id"))
        for q in (catalog_index.get("quests") or [])
        if isinstance(q, dict) and q.get("quest_id") is not None
    }
    valid_enemy_kinds_map: dict[str, str] = {}
    for e in catalog_index.get("enemies") or []:
        if isinstance(e, dict) and e.get("kind_name"):
            kn = str(e["kind_name"]).strip()
            if kn:
                valid_enemy_kinds_map[kn.lower()] = kn

    divisor = catalog_index.get("zone_group_divisor")
    if existing_pack is not None:
        valid_zones.update(str(k) for k in existing_pack.config.zone_names.keys())
        valid_pois.update(p.poi_id for p in existing_pack.pois)
        for card in existing_pack.cards:
            for qid in card.quest_ids:
                valid_quest_ids.add(str(qid))
        for enemy in getattr(existing_pack, "enemies", []) or []:
            for kn in [*enemy.kind_names, *enemy.shared_kind_names]:
                k_clean = str(kn).strip()
                if k_clean:
                    valid_enemy_kinds_map[k_clean.lower()] = k_clean
        if divisor is None:
            divisor = existing_pack.config.zone_group_divisor

    return {
        "valid_zones": valid_zones,
        "valid_pois": valid_pois,
        "valid_quest_ids": valid_quest_ids,
        "valid_enemy_kinds_map": valid_enemy_kinds_map,
        "divisor": divisor,
    }


def _align_raw_cards(
    *,
    raw_cards: list[Any],
    game_id: str,
    chapter: int,
    vocab: dict[str, Any],
    chapter_fallback_zones: list[str],
    joined_source_ref: str,
    source_refs: list[str],
    seen_card_ids: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    valid_zones: set[str] = vocab["valid_zones"]
    valid_quest_ids: set[str] = vocab["valid_quest_ids"]
    valid_enemy_kinds_map: dict[str, str] = vocab["valid_enemy_kinds_map"]

    aligned: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []

    for raw_card in raw_cards:
        if not isinstance(raw_card, dict):
            continue
        card_id = _sanitize_card_slug(
            str(raw_card.get("card_id") or raw_card.get("title") or ""),
            game_id,
            chapter,
        )
        if card_id in seen_card_ids:
            suffix = 2
            while f"{card_id}_{suffix}" in seen_card_ids:
                suffix += 1
            card_id = f"{card_id}_{suffix}"
        seen_card_ids.add(card_id)

        card_type = str(raw_card.get("card_type") or "tactic").strip().lower()
        if card_type not in _VALID_CARD_TYPES:
            card_type = "tactic"

        raw_cz = [str(z).strip() for z in (raw_card.get("zone_ids") or []) if str(z).strip()]
        filtered_cz = list(dict.fromkeys(z for z in raw_cz if z in valid_zones))
        if not filtered_cz:
            filtered_cz = list(chapter_fallback_zones)

        raw_qids = raw_card.get("quest_ids") or []
        filtered_qids: list[int | str] = []
        for rq in raw_qids:
            qs = str(rq).strip()
            if qs and qs in valid_quest_ids:
                coerced = _coerce_id(qs)
                if coerced not in filtered_qids:
                    filtered_qids.append(coerced)

        raw_eks = raw_card.get("enemy_kinds") or []
        filtered_eks: list[str] = []
        for re_k in raw_eks:
            ek_key = str(re_k).strip().lower()
            if ek_key and ek_key in valid_enemy_kinds_map:
                canon = valid_enemy_kinds_map[ek_key]
                if canon not in filtered_eks:
                    filtered_eks.append(canon)

        requires_partner = bool(raw_card.get("requires_partner"))

        diff_variants: dict[str, str] | None = None
        raw_dv = raw_card.get("difficulty_variants")
        if isinstance(raw_dv, dict):
            cleaned_dv = {
                str(k).strip(): str(v).strip()
                for k, v in raw_dv.items()
                if str(k).strip() and str(v).strip()
            }
            if cleaned_dv:
                diff_variants = cleaned_dv

        hints_raw = raw_card.get("hints") if isinstance(raw_card.get("hints"), dict) else {}
        c_title = str(raw_card.get("title") or "").strip() or card_id
        # Sentinel fallbacks satisfy Pydantic min_length while ensuring validate_progressive_diversity catches empty slots.
        c_dir = str(hints_raw.get("direction") or "").strip() or "待补充方位"
        c_app = str(hints_raw.get("approach") or "").strip() or "待补充思路"
        c_walk = str(hints_raw.get("walkthrough") or "").strip() or "待补充步骤"
        c_tags = list(dict.fromkeys(str(t).strip() for t in (raw_card.get("tags") or []) if str(t).strip()))

        ver_status = str(raw_card.get("verification_status") or "primary_only").strip().lower()
        if ver_status not in ("verified", "primary_only", "conflict"):
            ver_status = "primary_only"

        card_dict: dict[str, Any] = {
            "card_id": card_id,
            "card_type": card_type,
            "chapter": int(chapter),
            "title": c_title,
            "zone_ids": filtered_cz,
            "enemy_kinds": filtered_eks,
            "quest_ids": filtered_qids,
            "tags": c_tags,
            "requires_partner": requires_partner,
            "difficulty_variants": diff_variants,
            "hints": {
                "direction": c_dir,
                "approach": c_app,
                "walkthrough": c_walk,
            },
            "source_ref": joined_source_ref,
            "verification_status": ver_status,
        }
        validated_card = KnowledgeCard.model_validate(card_dict)
        dumped_card = validated_card.model_dump(mode="json", exclude_none=True)
        aligned.append(dumped_card)

        if ver_status == "conflict":
            conflicts.append(
                {
                    "chapter": int(chapter),
                    "target": dumped_card["card_id"],
                    "primary_claim": dumped_card["title"],
                    "verify_claim": "卡片被标注为 conflict，请复核中英文描述差异",
                    "resolution_note": "请人工对比来源链接确认后再合入",
                    "source_refs": source_refs,
                }
            )
    return aligned, conflicts


def _card_richness_score(card: dict[str, Any]) -> tuple[int, int]:
    hints = card.get("hints") or {}
    div_ok = 1 if not validate_progressive_diversity(card.get("title", ""), hints) else 0
    meta_score = (
        len(str(hints.get("walkthrough") or ""))
        + 80 * int(bool(card.get("quest_ids")))
        + 80 * int(bool(card.get("enemy_kinds")))
        + 80 * int(bool(card.get("difficulty_variants")))
        + 20 * len(card.get("zone_ids") or [])
    )
    return (div_ok, meta_score)


def _dedupe_aligned_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate chapter cards with normalized title similarity >= 0.85, merging metadata."""
    kept: list[dict[str, Any]] = []
    for candidate in cards:
        cand_title = str(candidate.get("title") or "")
        dup_idx: int | None = None
        for idx, existing in enumerate(kept):
            if _text_similarity(cand_title, str(existing.get("title") or "")) >= 0.85:
                dup_idx = idx
                break
        if dup_idx is None:
            kept.append(candidate)
            continue

        cur = kept[dup_idx]
        if _card_richness_score(candidate) > _card_richness_score(cur):
            winner, loser = dict(candidate), cur
        else:
            winner, loser = dict(cur), candidate

        for list_field in ("zone_ids", "enemy_kinds", "quest_ids", "tags"):
            merged_vals = list(winner.get(list_field) or [])
            for val in loser.get(list_field) or []:
                if val not in merged_vals:
                    merged_vals.append(val)
            winner[list_field] = merged_vals
        if not winner.get("difficulty_variants") and loser.get("difficulty_variants"):
            winner["difficulty_variants"] = loser["difficulty_variants"]
        kept[dup_idx] = winner
    return kept


def align_and_validate_chapter_draft(
    *,
    game_id: str,
    chapter: int,
    raw_draft: dict[str, Any],
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    existing_pack: Any | None,
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
) -> dict[str, Any]:
    """Deterministically align IDs to catalog_index/existing_pack and validate via Pydantic."""
    vocab = _build_valid_vocab(catalog_index, existing_pack)
    valid_zones: set[str] = vocab["valid_zones"]
    valid_pois: set[str] = vocab["valid_pois"]
    divisor: int | None = vocab["divisor"]

    chapter_objs: dict[str, dict[str, Any]] = {}
    for obj in chapter_index.get("skeleton_objectives") or []:
        if isinstance(obj, dict) and obj.get("objective_id") is not None:
            chapter_objs[str(obj["objective_id"])] = obj

    chapter_fallback_zones = [
        str(z.get("zone_id"))
        for z in (chapter_index.get("zones") or [])
        if isinstance(z, dict) and z.get("zone_id") is not None
    ][:3]

    source_refs: list[str] = []
    for doc in [*primary_docs, *verify_docs]:
        if doc.ok:
            ref = doc.url or doc.local_file or doc.name
            if ref and ref not in source_refs:
                source_refs.append(ref)
    joined_source_ref = " | ".join(source_refs) if source_refs else f"{game_id}_ch{chapter}_ingested"

    aligned_nodes: list[dict[str, Any]] = []
    conflicts_review: list[dict[str, Any]] = []

    raw_nodes = raw_draft.get("story_nodes") if isinstance(raw_draft.get("story_nodes"), list) else []
    prepared_nodes: list[tuple[dict[str, Any], str, list[str], str]] = []
    seen_oid_zone_keys: set[tuple[str, tuple[str, ...]]] = set()

    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            continue
        oid_raw = raw_node.get("objective_id")
        if oid_raw is None:
            continue
        oid_str = str(oid_raw).strip()
        if oid_str not in chapter_objs:
            continue

        skel_obj = chapter_objs[oid_str]
        raw_pref_zones = [str(z).strip() for z in (raw_node.get("preferred_zone_ids") or []) if str(z).strip()]
        filtered_zones = list(dict.fromkeys(z for z in raw_pref_zones if z in valid_zones))
        if not filtered_zones:
            filtered_zones = [
                str(z)
                for z in (skel_obj.get("preferred_zone_ids") or [])
                if str(z) in valid_zones
            ][:4]

        oid_zone_key = (oid_str, tuple(sorted(filtered_zones)))
        if oid_zone_key in seen_oid_zone_keys:
            continue
        seen_oid_zone_keys.add(oid_zone_key)

        sub_slug = re.sub(r"[^a-z0-9_]+", "_", str(raw_node.get("sub_slug") or "").strip().lower()).strip("_")
        prepared_nodes.append((raw_node, oid_str, filtered_zones, sub_slug))

    oid_counts = Counter(item[1] for item in prepared_nodes)
    oid_seq: Counter[str] = Counter()
    seen_node_ids: set[str] = set()

    for raw_node, oid_str, filtered_zones, sub_slug in prepared_nodes:
        skel_obj = chapter_objs[oid_str]
        oid_seq[oid_str] += 1
        if oid_counts[oid_str] == 1 and not sub_slug:
            base_nid = f"{game_id}_ch{chapter}_{oid_str}"
        else:
            suffix_part = sub_slug or str(oid_seq[oid_str])
            base_nid = f"{game_id}_ch{chapter}_{oid_str}_{suffix_part}"
        node_id = base_nid
        if node_id in seen_node_ids:
            dup_k = 2
            while f"{base_nid}_{dup_k}" in seen_node_ids:
                dup_k += 1
            node_id = f"{base_nid}_{dup_k}"
        seen_node_ids.add(node_id)

        allowed_groups = _derive_zone_groups(filtered_zones, divisor)

        raw_pois = [str(p).strip() for p in (raw_node.get("recommended_poi_ids") or []) if str(p).strip()]
        filtered_pois = list(dict.fromkeys(p for p in raw_pois if p in valid_pois))[:4]

        hints_raw = raw_node.get("hints") if isinstance(raw_node.get("hints"), dict) else {}
        direction_txt = str(hints_raw.get("direction") or "").strip() or "待补充方位"
        approach_txt = str(hints_raw.get("approach") or "").strip() or "待补充思路"
        walkthrough_txt = str(hints_raw.get("walkthrough") or "").strip() or "待补充步骤"

        missables_raw = raw_node.get("missables") if isinstance(raw_node.get("missables"), list) else []
        missables = [str(m).strip() for m in missables_raw if str(m).strip()][:3]

        ver_status = str(raw_node.get("verification_status") or "primary_only").strip().lower()
        if ver_status not in ("verified", "primary_only", "conflict"):
            ver_status = "primary_only"
        ver_note = str(raw_node.get("verification_note") or "").strip() or None

        title_raw = str(raw_node.get("title") or "").strip()
        title = title_raw if title_raw else f"第 {chapter} 章 · {skel_obj.get('title')}"

        node_dict: dict[str, Any] = {
            "node_id": node_id,
            "chapter": int(chapter),
            "objective_ids": [_coerce_id(oid_str)],
            "title": title,
            "preferred_zone_ids": filtered_zones,
            "allowed_zone_groups": allowed_groups,
            "hints": {
                "direction": direction_txt,
                "approach": approach_txt,
                "walkthrough": walkthrough_txt,
            },
            "missables": missables,
            "recommended_poi_ids": filtered_pois,
            "source_ref": joined_source_ref,
            "verification_status": ver_status,
        }
        if ver_note:
            node_dict["verification_note"] = ver_note
        validated = StoryNode.model_validate(node_dict)
        dumped = validated.model_dump(mode="json", exclude_none=True)
        aligned_nodes.append(dumped)

        if ver_status == "conflict":
            conflicts_review.append(
                {
                    "chapter": int(chapter),
                    "target": dumped["node_id"],
                    "primary_claim": ver_note or dumped["title"],
                    "verify_claim": "节点被标注为 conflict，请复核中英文描述差异",
                    "resolution_note": ver_note or "请人工对比来源链接确认后再合入",
                    "source_refs": source_refs,
                }
            )

    seen_card_ids: set[str] = set()
    raw_cards = raw_draft.get("cards") if isinstance(raw_draft.get("cards"), list) else []
    aligned_cards, card_conflicts = _align_raw_cards(
        raw_cards=raw_cards,
        game_id=game_id,
        chapter=chapter,
        vocab=vocab,
        chapter_fallback_zones=chapter_fallback_zones,
        joined_source_ref=joined_source_ref,
        source_refs=source_refs,
        seen_card_ids=seen_card_ids,
    )
    aligned_cards = _dedupe_aligned_cards(aligned_cards)
    conflicts_review.extend(card_conflicts)

    raw_conflicts = raw_draft.get("conflicts") if isinstance(raw_draft.get("conflicts"), list) else []
    for c in raw_conflicts:
        if not isinstance(c, dict):
            continue
        p_claim = str(c.get("primary_claim") or "").strip()
        v_claim = str(c.get("verify_claim") or "").strip()
        r_note = str(c.get("resolution_note") or "").strip()
        if not (p_claim or v_claim or r_note):
            continue
        conflicts_review.append(
            {
                "chapter": int(chapter),
                "target": str(c.get("target") or f"ch{chapter}"),
                "primary_claim": p_claim,
                "verify_claim": v_claim,
                "resolution_note": r_note,
                "source_refs": source_refs,
            }
        )

    return {
        "chapter": int(chapter),
        "expected_objectives": len(chapter_objs),
        "aligned_objectives": len({str(o) for n in aligned_nodes for o in (n.get("objective_ids") or [])}),
        "story_nodes": aligned_nodes,
        "cards": aligned_cards,
        "conflicts": conflicts_review,
        "source_refs": source_refs,
    }


async def _run_pass3_audit_and_repair(
    *,
    game_id: str,
    chapter: int,
    aligned: dict[str, Any],
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    existing_pack: Any | None,
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    audit_keywords: dict[str, list[str]] | None,
    llm_client: OpenAICompatibleLlmClient,
    llm_metrics: dict[str, Any],
    run_coverage: bool = True,
) -> dict[str, Any]:
    """Pass 3A (coverage supplement) and Pass 3B (progressive L1/L2/L3 diversity & spatial auto-repair)."""
    context_obj = _build_chapter_context_obj(
        game_id=game_id,
        chapter=chapter,
        chapter_index=chapter_index,
        catalog_index=catalog_index,
        existing_pack=existing_pack,
    )
    primary_text, verify_text = _join_chapter_sources(primary_docs, verify_docs)
    keywords_map = audit_keywords or _DEFAULT_AUDIT_KEYWORDS

    # Pass 3A: coverage audit & targeted supplement
    if run_coverage:
        initial_audit = audit_chapter_coverage(primary_docs, verify_docs, aligned["cards"], keywords_map)
        missing_cats = list(initial_audit.get("missing_categories") or [])
        if missing_cats and (primary_docs or verify_docs):
            missing_kw_subset = {k: keywords_map[k] for k in missing_cats if k in keywords_map}
            existing_titles = [str(c.get("title") or "") for c in aligned["cards"]]
            try:
                supp_raw, m_supp = await _call_llm_json(
                    llm_client,
                    [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": _build_coverage_supplement_prompt(
                                context_obj=context_obj,
                                primary_text=primary_text,
                                verify_text=verify_text,
                                existing_titles=existing_titles,
                                missing_categories=missing_cats,
                                missing_keywords=missing_kw_subset,
                            ),
                        },
                    ],
                    label=f"Ch{chapter} Pass3A(coverage_supplement)",
                )
                _accumulate_metrics(llm_metrics, m_supp)
                supp_cards_raw = supp_raw.get("cards") if isinstance(supp_raw.get("cards"), list) else []
                if supp_cards_raw:
                    vocab = _build_valid_vocab(catalog_index, existing_pack)
                    chapter_fallback_zones = [
                        str(z.get("zone_id"))
                        for z in (chapter_index.get("zones") or [])
                        if isinstance(z, dict) and z.get("zone_id") is not None
                    ][:3]
                    source_refs = aligned["source_refs"]
                    joined_source_ref = " | ".join(source_refs) if source_refs else f"{game_id}_ch{chapter}_ingested"
                    seen_ids = {str(c.get("card_id")) for c in aligned["cards"]}
                    extra_cards, extra_conflicts = _align_raw_cards(
                        raw_cards=supp_cards_raw,
                        game_id=game_id,
                        chapter=chapter,
                        vocab=vocab,
                        chapter_fallback_zones=chapter_fallback_zones,
                        joined_source_ref=joined_source_ref,
                        source_refs=source_refs,
                        seen_card_ids=seen_ids,
                    )
                    aligned["cards"] = _dedupe_aligned_cards([*aligned["cards"], *extra_cards])
                    aligned["conflicts"].extend(extra_conflicts)
            except Exception:
                pass

    final_audit = audit_chapter_coverage(primary_docs, verify_docs, aligned["cards"], keywords_map)

    # Pass 3B: deterministic diversity + spatial neutrality validation + targeted repair
    def _collect_failing() -> list[dict[str, Any]]:
        failing: list[dict[str, Any]] = []
        for nd in aligned["story_nodes"]:
            v = validate_progressive_diversity(nd["title"], nd["hints"], is_story_node=True)
            if v:
                failing.append(
                    {
                        "id": nd["node_id"],
                        "kind": "story_node",
                        "title": nd["title"],
                        "current_hints": nd["hints"],
                        "violations": v,
                    }
                )
        for cd in aligned["cards"]:
            v = validate_progressive_diversity(cd["title"], cd["hints"], is_story_node=False)
            if v:
                failing.append(
                    {
                        "id": cd["card_id"],
                        "kind": "card",
                        "card_type": cd.get("card_type"),
                        "title": cd["title"],
                        "current_hints": cd["hints"],
                        "violations": v,
                    }
                )
        return failing

    initial_failing = _collect_failing()
    initial_issue_count = len(initial_failing)
    current_failing = initial_failing

    if current_failing:
        nodes_by_id = {nd["node_id"]: nd for nd in aligned["story_nodes"]}
        cards_by_id = {cd["card_id"]: cd for cd in aligned["cards"]}
        for round_idx in range(2):
            if not current_failing:
                break
            try:
                rep_raw, m_rep = await _call_llm_json(
                    llm_client,
                    [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {
                            "role": "user",
                            "content": _build_diversity_repair_prompt(
                                current_failing,
                                primary_text,
                                verify_text,
                            ),
                        },
                    ],
                    label=f"Ch{chapter} Pass3B(diversity_repair_r{round_idx + 1})",
                )
                _accumulate_metrics(llm_metrics, m_rep)
            except Exception:
                break

            repaired_list = rep_raw.get("repaired_items") if isinstance(rep_raw.get("repaired_items"), list) else []
            for entry in repaired_list:
                if not isinstance(entry, dict):
                    continue
                item_id = str(entry.get("id") or "").strip()
                raw_h = entry.get("hints")
                if not item_id or not isinstance(raw_h, dict):
                    continue
                target = nodes_by_id.get(item_id) or cards_by_id.get(item_id)
                if target is None:
                    continue
                cand_hints = {
                    "direction": str(raw_h.get("direction") or "").strip(),
                    "approach": str(raw_h.get("approach") or "").strip(),
                    "walkthrough": str(raw_h.get("walkthrough") or "").strip(),
                }
                if all(cand_hints.values()):
                    target["hints"] = cand_hints
            current_failing = _collect_failing()

    remaining_issue_count = len(current_failing)
    repaired_count = max(0, initial_issue_count - remaining_issue_count)
    return {
        "audit_coverage": final_audit,
        "diversity_initial_issues": initial_issue_count,
        "diversity_repaired_count": repaired_count,
        "diversity_remaining_issues": remaining_issue_count,
    }


async def ingest_chapters(
    *,
    manifest: SourceManifest,
    catalog_index: dict[str, Any],
    llm_client: OpenAICompatibleLlmClient,
    chapters: list[int] | None = None,
    existing_pack: Any | None = None,
    cache_dir: Path | None = None,
    refresh_cache: bool = False,
    checkpoints_dir: Path | None = None,
    rebuild: bool = False,
    rebuild_nodes_only: bool = False,
    fetch_sleep_sec: float = 0.5,
) -> dict[str, Any]:
    """Fetch sources, extract multi-pass verified drafts, align IDs, audit/repair, and summarize."""
    selected = set(chapters) if chapters else None
    all_nodes: list[dict[str, Any]] = []
    all_cards: list[dict[str, Any]] = []
    all_conflicts: list[dict[str, Any]] = []
    chapter_reports: list[dict[str, Any]] = []

    chapters_map = catalog_index.get("chapters") if isinstance(catalog_index.get("chapters"), dict) else {}
    audit_keywords = manifest.audit_keywords or _DEFAULT_AUDIT_KEYWORDS

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20.0),
        headers={"User-Agent": _DEFAULT_USER_AGENT},
    ) as http_session:
        for ch_spec in manifest.chapters:
            if selected is not None and ch_spec.chapter not in selected:
                continue

            ckpt_path = (checkpoints_dir / f"ch_{ch_spec.chapter:02d}.json") if checkpoints_dir is not None else None
            ckpt_data: dict[str, Any] | None = None
            if ckpt_path is not None and ckpt_path.exists():
                try:
                    loaded = json.loads(ckpt_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(loaded, dict)
                        and isinstance(loaded.get("aligned"), dict)
                        and isinstance(loaded.get("chapter_report"), dict)
                    ):
                        ckpt_data = loaded
                except Exception:
                    ckpt_data = None

            if ckpt_data is not None and not rebuild and not rebuild_nodes_only:
                aligned_ckpt = ckpt_data["aligned"]
                all_nodes.extend(aligned_ckpt.get("story_nodes") or [])
                all_cards.extend(aligned_ckpt.get("cards") or [])
                all_conflicts.extend(
                    c
                    for c in (aligned_ckpt.get("conflicts") or [])
                    if isinstance(c, dict)
                    and any(
                        str(c.get(k) or "").strip()
                        for k in ("primary_claim", "verify_claim", "resolution_note")
                    )
                )
                chapter_reports.append(ckpt_data["chapter_report"])
                print(f"[guide_ingestor] ch={ch_spec.chapter} loaded from checkpoint", flush=True)
                continue

            ch_key = str(ch_spec.chapter)
            ch_index = chapters_map.get(ch_key) or {
                "chapter": ch_spec.chapter,
                "skeleton_objectives": [],
                "zones": [],
                "pois": [],
            }

            primary_docs: list[FetchedDocument] = []
            for src in ch_spec.primary_sources:
                doc = await fetch_source_document(
                    src,
                    cache_dir=cache_dir,
                    refresh_cache=refresh_cache,
                    session=http_session,
                )
                primary_docs.append(doc)
                if src.url and not doc.cached and fetch_sleep_sec > 0:
                    await asyncio.sleep(fetch_sleep_sec)

            verify_docs: list[FetchedDocument] = []
            for src in ch_spec.verify_sources:
                doc = await fetch_source_document(
                    src,
                    cache_dir=cache_dir,
                    refresh_cache=refresh_cache,
                    session=http_session,
                )
                verify_docs.append(doc)
                if src.url and not doc.cached and fetch_sleep_sec > 0:
                    await asyncio.sleep(fetch_sleep_sec)

            if rebuild_nodes_only and not rebuild and ckpt_data is not None:
                # Preserve existing verified cards while re-extracting zone-scoped StoryNodes & running Pass 3B repair.
                context_obj = _build_chapter_context_obj(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    existing_pack=existing_pack,
                )
                primary_text, verify_text = _join_chapter_sources(primary_docs, verify_docs)
                llm_metrics: dict[str, Any] = {
                    "passes": 0,
                    "latency_ms": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                }
                p1_raw, m1 = await _call_llm_json(
                    llm_client,
                    [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": _build_story_nodes_prompt(context_obj, primary_text, verify_text)},
                    ],
                    label=f"Ch{ch_spec.chapter} Pass1(rebuild_nodes)",
                )
                _accumulate_metrics(llm_metrics, m1)
                aligned = align_and_validate_chapter_draft(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    raw_draft={
                        "story_nodes": p1_raw.get("story_nodes") if isinstance(p1_raw.get("story_nodes"), list) else [],
                        "cards": [],
                        "conflicts": p1_raw.get("conflicts") if isinstance(p1_raw.get("conflicts"), list) else [],
                    },
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    existing_pack=existing_pack,
                    primary_docs=primary_docs,
                    verify_docs=verify_docs,
                )
                ckpt_aligned = ckpt_data["aligned"]
                preserved_cards = list(ckpt_aligned.get("cards") or [])
                old_node_ids = {str(n.get("node_id")) for n in (ckpt_aligned.get("story_nodes") or [])}
                preserved_card_conflicts = [
                    c
                    for c in (ckpt_aligned.get("conflicts") or [])
                    if isinstance(c, dict)
                    and str(c.get("target") or "") not in old_node_ids
                    and any(
                        str(c.get(k) or "").strip()
                        for k in ("primary_claim", "verify_claim", "resolution_note")
                    )
                ]
                aligned["cards"] = preserved_cards
                seen_conf_keys = {
                    (str(c.get("target") or ""), str(c.get("primary_claim") or ""))
                    for c in aligned["conflicts"]
                }
                for cc in preserved_card_conflicts:
                    ckey = (str(cc.get("target") or ""), str(cc.get("primary_claim") or ""))
                    if ckey not in seen_conf_keys:
                        aligned["conflicts"].append(cc)
                        seen_conf_keys.add(ckey)

                pass3_stats = await _run_pass3_audit_and_repair(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    aligned=aligned,
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    existing_pack=existing_pack,
                    primary_docs=primary_docs,
                    verify_docs=verify_docs,
                    audit_keywords=audit_keywords,
                    llm_client=llm_client,
                    llm_metrics=llm_metrics,
                    run_coverage=False,
                )
            else:
                raw_draft, llm_metrics = await extract_chapter_draft(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    primary_docs=primary_docs,
                    verify_docs=verify_docs,
                    llm_client=llm_client,
                    existing_pack=existing_pack,
                )
                aligned = align_and_validate_chapter_draft(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    raw_draft=raw_draft,
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    existing_pack=existing_pack,
                    primary_docs=primary_docs,
                    verify_docs=verify_docs,
                )
                pass3_stats = await _run_pass3_audit_and_repair(
                    game_id=manifest.game_id,
                    chapter=ch_spec.chapter,
                    aligned=aligned,
                    chapter_index=ch_index,
                    catalog_index=catalog_index,
                    existing_pack=existing_pack,
                    primary_docs=primary_docs,
                    verify_docs=verify_docs,
                    audit_keywords=audit_keywords,
                    llm_client=llm_client,
                    llm_metrics=llm_metrics,
                    run_coverage=True,
                )

            all_nodes.extend(aligned["story_nodes"])
            all_cards.extend(aligned["cards"])
            all_conflicts.extend(aligned["conflicts"])

            status_counts = {"verified": 0, "primary_only": 0, "conflict": 0}
            for item in [*aligned["story_nodes"], *aligned["cards"]]:
                st = str(item.get("verification_status") or "primary_only")
                status_counts[st] = status_counts.get(st, 0) + 1

            card_type_counts = dict(Counter(str(c.get("card_type") or "tactic") for c in aligned["cards"]))

            group_counts: dict[str, dict[str, int]] = {}
            for d in [*primary_docs, *verify_docs]:
                grp = (d.source_group or "").strip() or "default"
                bucket = group_counts.setdefault(grp, {"ok": 0, "total": 0})
                bucket["total"] += 1
                if d.ok:
                    bucket["ok"] += 1

            ch_report = {
                "chapter": ch_spec.chapter,
                "expected_objectives": aligned["expected_objectives"],
                "aligned_objectives": aligned.get(
                    "aligned_objectives",
                    len({str(o) for n in aligned["story_nodes"] for o in (n.get("objective_ids") or [])}),
                ),
                "story_nodes_count": len(aligned["story_nodes"]),
                "cards_count": len(aligned["cards"]),
                "card_type_counts": card_type_counts,
                "conflicts_count": len(aligned["conflicts"]),
                "status_counts": status_counts,
                "primary_ok": sum(1 for d in primary_docs if d.ok),
                "primary_total": len(primary_docs),
                "verify_ok": sum(1 for d in verify_docs if d.ok),
                "verify_total": len(verify_docs),
                "group_counts": group_counts,
                "audit_coverage": pass3_stats["audit_coverage"],
                "diversity_initial_issues": pass3_stats["diversity_initial_issues"],
                "diversity_repaired_count": pass3_stats["diversity_repaired_count"],
                "diversity_remaining_issues": pass3_stats["diversity_remaining_issues"],
                "source_refs": aligned["source_refs"],
                "llm_metrics": llm_metrics,
            }
            chapter_reports.append(ch_report)

            if ckpt_path is not None:
                _atomic_write_text(
                    ckpt_path,
                    json.dumps(
                        {
                            "chapter": ch_spec.chapter,
                            "saved_at": _utc_now_iso(),
                            "aligned": aligned,
                            "chapter_report": ch_report,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
            print(
                f"[guide_ingestor] ch={ch_spec.chapter} done | "
                f"nodes={ch_report['story_nodes_count']}/{ch_report['expected_objectives']} "
                f"cards={ch_report['cards_count']} div_rem={ch_report['diversity_remaining_issues']}",
                flush=True,
            )

    return {
        "game_id": manifest.game_id,
        "generated_at": _utc_now_iso(),
        "chapters": [r["chapter"] for r in chapter_reports],
        "summary": {
            "chapters_processed": len(chapter_reports),
            "story_nodes_draft": len(all_nodes),
            "cards_draft": len(all_cards),
            "conflicts": len(all_conflicts),
        },
        "chapter_reports": chapter_reports,
        "story_nodes_draft": all_nodes,
        "cards_draft": all_cards,
        "conflicts_review": all_conflicts,
    }


def render_ingestion_markdown(result: dict[str, Any]) -> str:
    """Render a Chinese Markdown review report of multi-source extracted drafts."""
    gid = result["game_id"]
    s = result["summary"]
    total_rem_div = sum(int(cr.get("diversity_remaining_issues") or 0) for cr in (result.get("chapter_reports") or []))
    lines: list[str] = [
        f"# 多源攻略抽取与自动对齐审核报告 · `{gid}`",
        "",
        f"- 生成时间: `{result['generated_at']}`",
        (
            f"- 处理章节: `{result['chapters']}` | 剧情节点草稿: **{s['story_nodes_draft']}** | "
            f"知识卡片: **{s['cards_draft']}** | 冲突待核对: **{s['conflicts']}** | "
            f"梯度残留问题: **{total_rem_div}**"
        ),
        "",
        "## 分章核对与防漏审计汇总",
        "",
        "| 章节 | 目标对齐 | 卡片总数 (分类统计) | 各站点抓取 | 覆盖审计 / 缺失 | 梯度门禁 (初检/修复/残留) | 核验状态 (V/P/C) | 耗时 / Tokens |",
        "| :---: | :---: | :--- | :--- | :--- | :---: | :---: | :---: |",
    ]
    for cr in result.get("chapter_reports") or []:
        sc = cr.get("status_counts") or {}
        lm = cr.get("llm_metrics") or {}
        gc = cr.get("group_counts") or {}
        if gc:
            src_summary = " · ".join(f"{k}:{v.get('ok', 0)}/{v.get('total', 0)}" for k, v in gc.items())
        else:
            src_summary = f"主:{cr['primary_ok']}/{cr['primary_total']} · 核:{cr['verify_ok']}/{cr['verify_total']}"

        ct = cr.get("card_type_counts") or {}
        ct_str = ", ".join(f"{k}:{v}" for k, v in sorted(ct.items())) if ct else "-"

        ac = cr.get("audit_coverage") or {}
        cov = ac.get("covered") or []
        mis = ac.get("missing_categories") or []
        audit_str = f"命中:{','.join(cov) or '-'}" + (f" / 缺:{','.join(mis)}" if mis else "")

        div_str = (
            f"{cr.get('diversity_initial_issues', 0)} / "
            f"{cr.get('diversity_repaired_count', 0)} / "
            f"{cr.get('diversity_remaining_issues', 0)}"
        )
        aligned_obj_cnt = cr.get("aligned_objectives", cr["story_nodes_count"])
        obj_col = (
            f"{aligned_obj_cnt}/{cr['expected_objectives']} ({cr['story_nodes_count']}节点)"
            if cr["story_nodes_count"] != aligned_obj_cnt
            else f"{aligned_obj_cnt}/{cr['expected_objectives']}"
        )
        lines.append(
            f"| 第 {cr['chapter']} 章 | {obj_col} | "
            f"**{cr['cards_count']}** ({ct_str}) | {src_summary} | {audit_str} | "
            f"{div_str} | {sc.get('verified', 0)}/{sc.get('primary_only', 0)}/{sc.get('conflict', 0)} | "
            f"{lm.get('latency_ms', '-')}ms / {lm.get('total_tokens', '-')} |"
        )

    conflicts = result.get("conflicts_review") or []
    lines.extend(["", "## 冲突与人工复核清单 (`conflicts_review`)"])
    if not conflicts:
        lines.append("\n> 无实质冲突。\n")
    else:
        for idx, c in enumerate(conflicts, 1):
            lines.append(
                f"\n### {idx}. 第 {c.get('chapter')} 章 · `{c.get('target')}`\n"
                f"- **主源描述**: {c.get('primary_claim')}\n"
                f"- **核对源描述**: {c.get('verify_claim')}\n"
                f"- **审核建议**: {c.get('resolution_note')}"
            )

    lines.extend(["", "## StoryNode 草稿预览"])
    for node in result.get("story_nodes_draft") or []:
        hints = node.get("hints") or {}
        lines.extend(
            [
                f"\n### `{node['node_id']}` · {node['title']} (`{node.get('verification_status')}`)",
                f"- `objective_ids`: `{node.get('objective_ids')}` | `preferred_zone_ids`: `{node.get('preferred_zone_ids')}` | `recommended_poi_ids`: `{node.get('recommended_poi_ids')}`",
                f"- **L1 方向**: {hints.get('direction')}",
                f"- **L2 思路**: {hints.get('approach')}",
                f"- **L3 步骤**:\n{hints.get('walkthrough')}",
                f"- **防漏提醒**: `{node.get('missables') or []}`",
                f"- **来源 (`source_ref`)**: `{node.get('source_ref')}`",
            ]
        )

    lines.extend(["", "## KnowledgeCard 草稿预览"])
    for card in result.get("cards_draft") or []:
        hints = card.get("hints") or {}
        meta_parts = [
            f"`zone_ids`: `{card.get('zone_ids')}`",
            f"`tags`: `{card.get('tags')}`",
        ]
        if card.get("quest_ids"):
            meta_parts.append(f"`quest_ids`: `{card.get('quest_ids')}`")
        if card.get("enemy_kinds"):
            meta_parts.append(f"`enemy_kinds`: `{card.get('enemy_kinds')}`")
        if card.get("requires_partner"):
            meta_parts.append("`requires_partner`: `True`")
        lines.extend(
            [
                f"\n### `{card['card_id']}` · [{card.get('card_type')}] {card['title']} (`{card.get('verification_status')}`)",
                f"- {' | '.join(meta_parts)}",
                *([f"- `difficulty_variants`: `{card['difficulty_variants']}`"] if card.get("difficulty_variants") else []),
                f"- **L1**: {hints.get('direction')}",
                f"- **L2**: {hints.get('approach')}",
                f"- **L3**:\n{hints.get('walkthrough')}",
                f"- **来源 (`source_ref`)**: `{card.get('source_ref')}`",
            ]
        )

    return "\n".join(lines)


def _match_card_similarity_score(existing_card: Any, ingested_card: dict[str, Any]) -> float:
    score = 0.0
    ex_q = {str(x) for x in (existing_card.quest_ids or [])}
    in_q = {str(x) for x in (ingested_card.get("quest_ids") or [])}
    if ex_q and in_q:
        score += 10.0 * len(ex_q & in_q)

    ex_z = {str(x) for x in (existing_card.zone_ids or [])}
    in_z = {str(x) for x in (ingested_card.get("zone_ids") or [])}
    if ex_z and in_z:
        score += 3.0 * len(ex_z & in_z)

    def _bigrams(txt: str) -> set[str]:
        toks = re.findall(r"[a-z0-9_]+|[\u4e00-\u9fff]+", txt.lower())
        out: set[str] = set()
        for t in toks:
            out.add(t)
            if re.fullmatch(r"[\u4e00-\u9fff]{2,}", t):
                for i in range(len(t) - 1):
                    out.add(t[i : i + 2])
        return out

    ex_tokens = _bigrams(" ".join([existing_card.title, *(existing_card.tags or [])]))
    in_hints = ingested_card.get("hints") or {}
    in_tokens = _bigrams(
        " ".join(
            [
                str(ingested_card.get("title") or ""),
                *(str(t) for t in (ingested_card.get("tags") or [])),
                str(in_hints.get("direction") or ""),
            ]
        )
    )
    score += 2.0 * len(ex_tokens & in_tokens)
    return score


def render_pack_comparison_markdown(result: dict[str, Any], existing_pack: Any | None) -> str:
    """Render side-by-side comparison between existing handcrafted pack and newly ingested drafts."""
    gid = result["game_id"]
    if existing_pack is None:
        return f"# 新旧知识库并排对比报告 · `{gid}`\n\n> 未提供现有知识库，无对比内容。\n"

    result_chapters = sorted({int(ch) for ch in (result.get("chapters") or [])})
    ex_nodes_by_ch: dict[int, list[Any]] = {}
    for nd in getattr(existing_pack, "story_nodes", []) or []:
        if int(nd.chapter) in result_chapters:
            ex_nodes_by_ch.setdefault(int(nd.chapter), []).append(nd)
    ex_cards_by_ch: dict[int, list[Any]] = {}
    for cd in getattr(existing_pack, "cards", []) or []:
        if int(cd.chapter) in result_chapters:
            ex_cards_by_ch.setdefault(int(cd.chapter), []).append(cd)

    overlap_chapters = sorted(set(ex_nodes_by_ch.keys()) | set(ex_cards_by_ch.keys()))
    if not overlap_chapters:
        return f"# 新旧知识库并排对比报告 · `{gid}`\n\n> 本批抽取章节在原正式知识库中暂无已有条目。\n"

    new_nodes_by_ch: dict[int, list[dict[str, Any]]] = {}
    for nd in result.get("story_nodes_draft") or []:
        new_nodes_by_ch.setdefault(int(nd["chapter"]), []).append(nd)
    new_cards_by_ch: dict[int, list[dict[str, Any]]] = {}
    for cd in result.get("cards_draft") or []:
        new_cards_by_ch.setdefault(int(cd["chapter"]), []).append(cd)

    lines: list[str] = [
        f"# 新旧知识库并排对比报告 · `{gid}`",
        "",
        f"- 生成时间: `{result['generated_at']}`",
        f"- 对比章节: `{overlap_chapters}`（正式库保持原样未修改）",
        "",
        "## 总览对比表",
        "",
        "| 章节 | 原手工节点 / 新三源节点 | 原手工卡片 / 新三源卡片 | 配对对比卡片 | 本次新增增量卡片 |",
        "| :---: | :---: | :---: | :---: | :---: |",
    ]

    chapter_details: list[str] = []
    for ch in overlap_chapters:
        ex_nodes = ex_nodes_by_ch.get(ch, [])
        new_nodes = new_nodes_by_ch.get(ch, [])
        ex_cards = ex_cards_by_ch.get(ch, [])
        new_cards = new_cards_by_ch.get(ch, [])

        # Pair StoryNodes greedily by shared objective_ids, shared zone_ids/groups, and title similarity
        node_cands: list[tuple[tuple[int, int, int, float], int, int]] = []
        for i, ex_n in enumerate(ex_nodes):
            ex_oids = {str(o) for o in (ex_n.objective_ids or [])}
            ex_pz = {str(z) for z in (ex_n.preferred_zone_ids or [])}
            ex_grps = set(ex_n.allowed_zone_groups or [])
            for j, nw_n in enumerate(new_nodes):
                nw_oids = {str(o) for o in (nw_n.get("objective_ids") or [])}
                shared_objs = len(ex_oids & nw_oids)
                if shared_objs == 0:
                    continue
                nw_pz = {str(z) for z in (nw_n.get("preferred_zone_ids") or [])}
                nw_grps = set(nw_n.get("allowed_zone_groups") or [])
                score_key = (
                    shared_objs,
                    len(ex_pz & nw_pz),
                    len(ex_grps & nw_grps),
                    _text_similarity(ex_n.title, str(nw_n.get("title") or "")),
                )
                node_cands.append((score_key, i, j))
        node_cands.sort(key=lambda item: item[0], reverse=True)
        matched_node_ex_idx: dict[int, int] = {}
        used_new_node_idx: set[int] = set()
        for _, i, j in node_cands:
            if i not in matched_node_ex_idx and j not in used_new_node_idx:
                matched_node_ex_idx[i] = j
                used_new_node_idx.add(j)

        node_pairs: list[tuple[Any, dict[str, Any] | None]] = [
            (ex_n, new_nodes[matched_node_ex_idx[i]] if i in matched_node_ex_idx else None)
            for i, ex_n in enumerate(ex_nodes)
        ]
        unmatched_new_nodes = [
            nw_n for j, nw_n in enumerate(new_nodes) if j not in used_new_node_idx
        ]

        # Pair KnowledgeCards greedily 1-to-1 with score >= 3.0
        candidates: list[tuple[float, int, int]] = []
        for i, ex_c in enumerate(ex_cards):
            for j, nw_c in enumerate(new_cards):
                sc = _match_card_similarity_score(ex_c, nw_c)
                if sc >= 3.0:
                    candidates.append((sc, i, j))
        candidates.sort(key=lambda x: -x[0])
        matched_ex_idx: dict[int, int] = {}
        used_nw_idx: set[int] = set()
        for sc, i, j in candidates:
            if i not in matched_ex_idx and j not in used_nw_idx:
                matched_ex_idx[i] = j
                used_nw_idx.add(j)

        new_only_cards = [nw_c for j, nw_c in enumerate(new_cards) if j not in used_nw_idx]
        lines.append(
            f"| 第 {ch} 章 | {len(ex_nodes)} / {len(new_nodes)} | {len(ex_cards)} / {len(new_cards)} | "
            f"{len(matched_ex_idx)} | **+{len(new_only_cards)}** |"
        )

        chapter_details.extend(["", f"---", "", f"## 第 {ch} 章详细对比"])

        if ex_nodes or new_nodes:
            chapter_details.append(f"\n### StoryNode 主线节点并排对比（原 {len(ex_nodes)} / 新 {len(new_nodes)}）")
            for ex_n, nw_n in node_pairs:
                if nw_n is not None:
                    nh = nw_n.get("hints") or {}
                    chapter_details.extend(
                        [
                            f"\n#### 目标 `{ex_n.objective_ids}` · 原 `{ex_n.node_id}` vs 新 `{nw_n['node_id']}`",
                            f"- **原标题 / 新标题**: `{ex_n.title}` **vs** `{nw_n['title']}`",
                            f"- **L1 方向**:\n  - 原手工: {ex_n.hints.direction}\n  - 新三源: {nh.get('direction')}",
                            f"- **L2 思路**:\n  - 原手工: {ex_n.hints.approach}\n  - 新三源: {nh.get('approach')}",
                            f"- **L3 步骤**:\n  - **原手工**:\n{ex_n.hints.walkthrough}\n  - **新三源**:\n{nh.get('walkthrough')}",
                            f"- **防漏提醒**: 原 `{ex_n.missables}` **vs** 新 `{nw_n.get('missables') or []}`",
                        ]
                    )
                else:
                    chapter_details.extend(
                        [
                            f"\n#### [仅原手工存在] `{ex_n.node_id}` · {ex_n.title} (`objective_ids={ex_n.objective_ids}`)",
                            f"- **L1**: {ex_n.hints.direction}",
                            f"- **L2**: {ex_n.hints.approach}",
                        ]
                    )
            for nw_n in unmatched_new_nodes:
                nh = nw_n.get("hints") or {}
                chapter_details.extend(
                    [
                        f"\n#### [仅新草稿覆盖] `{nw_n['node_id']}` · {nw_n['title']} (`objective_ids={nw_n.get('objective_ids')}`)",
                        f"- **L1**: {nh.get('direction')}",
                        f"- **L2**: {nh.get('approach')}",
                    ]
                )

        chapter_details.append(f"\n### KnowledgeCard 同区域卡片对比（原 {len(ex_cards)} / 新 {len(new_cards)}）")
        for i, ex_c in enumerate(ex_cards):
            if i in matched_ex_idx:
                nw_c = new_cards[matched_ex_idx[i]]
                nh = nw_c.get("hints") or {}
                chapter_details.extend(
                    [
                        f"\n#### 配对卡：原 `{ex_c.card_id}` ({ex_c.title}) vs 新 `{nw_c['card_id']}` ({nw_c['title']})",
                        f"- **L1**:\n  - 原手工: {ex_c.hints.direction}\n  - 新三源: {nh.get('direction')}",
                        f"- **L2**:\n  - 原手工: {ex_c.hints.approach}\n  - 新三源: {nh.get('approach')}",
                        f"- **L3**:\n  - **原手工**:\n{ex_c.hints.walkthrough}\n  - **新三源**:\n{nh.get('walkthrough')}",
                    ]
                )
            else:
                chapter_details.extend(
                    [
                        f"\n#### [仅原手工卡片] `{ex_c.card_id}` · [{ex_c.card_type}] {ex_c.title}",
                        f"- **L1**: {ex_c.hints.direction}",
                        f"- **L2**: {ex_c.hints.approach}",
                    ]
                )

        chapter_details.append(f"\n### 第 {ch} 章三源新增增量防漏卡片（原手工包未拆出 · 共 {len(new_only_cards)} 张）")
        if not new_only_cards:
            chapter_details.append("- （无额外增量卡片）")
        else:
            for nw_c in new_only_cards:
                nh = nw_c.get("hints") or {}
                chapter_details.append(
                    f"- **`{nw_c['card_id']}`** · `[{nw_c.get('card_type')}]` **{nw_c['title']}** "
                    f"(`zones={nw_c.get('zone_ids')}`"
                    + (f", `quests={nw_c.get('quest_ids')}`" if nw_c.get("quest_ids") else "")
                    + f") — **L1**: {nh.get('direction')}"
                )

    lines.extend(chapter_details)
    return "\n".join(lines)


def write_ingestion_outputs(
    result: dict[str, Any],
    out_dir: Path,
    *,
    existing_pack: Any | None = None,
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "story_nodes_draft": out_dir / "story_nodes_draft.json",
        "cards_draft": out_dir / "cards_draft.json",
        "conflicts_review": out_dir / "conflicts_review.json",
        "report": out_dir / "ingestion_report.md",
    }
    _atomic_write_text(
        paths["story_nodes_draft"],
        json.dumps(result["story_nodes_draft"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        paths["cards_draft"],
        json.dumps(result["cards_draft"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(
        paths["conflicts_review"],
        json.dumps(result["conflicts_review"], ensure_ascii=False, indent=2),
    )
    _atomic_write_text(paths["report"], render_ingestion_markdown(result))
    if existing_pack is not None:
        comp_path = out_dir / "comparison_existing_vs_ingested.md"
        _atomic_write_text(comp_path, render_pack_comparison_markdown(result, existing_pack))
        paths["comparison"] = comp_path
    return paths


def apply_ingested_drafts(
    ingested: dict[str, Any] | Path,
    knowledge_dir: Path,
    *,
    include_conflicts: bool = False,
) -> dict[str, int]:
    """Incrementally append verified drafts to story_graph.json and cards.json without overwriting existing entries."""
    if isinstance(ingested, Path):
        nodes_draft = json.loads((ingested / "story_nodes_draft.json").read_text(encoding="utf-8"))
        cards_draft = json.loads((ingested / "cards_draft.json").read_text(encoding="utf-8"))
    else:
        nodes_draft = list(ingested.get("story_nodes_draft") or [])
        cards_draft = list(ingested.get("cards_draft") or [])

    story_path = knowledge_dir / "story_graph.json"
    cards_path = knowledge_dir / "cards.json"

    existing_stories = json.loads(story_path.read_text(encoding="utf-8")) if story_path.exists() else []
    existing_node_ids = {str(n.get("node_id")) for n in existing_stories if isinstance(n, dict) and n.get("node_id")}
    existing_ch_objs = {
        (int(n["chapter"]), str(oid))
        for n in existing_stories
        if isinstance(n, dict) and n.get("chapter") is not None
        for oid in (n.get("objective_ids") or [])
    }

    added_nodes = 0
    for nd in nodes_draft:
        if not isinstance(nd, dict):
            continue
        if not include_conflicts and nd.get("verification_status") == "conflict":
            continue
        nid = str(nd.get("node_id") or "")
        ch = nd.get("chapter")
        oids = [str(x) for x in (nd.get("objective_ids") or [])]
        if not nid or nid in existing_node_ids:
            continue
        if ch is not None and any((int(ch), oid) in existing_ch_objs for oid in oids):
            continue
        clean_node = {
            k: v
            for k, v in nd.items()
            if k not in ("verification_status", "verification_note")
        }
        existing_stories.append(StoryNode.model_validate(clean_node).model_dump(mode="json", exclude_none=True))
        existing_node_ids.add(nid)
        if ch is not None:
            for oid in oids:
                existing_ch_objs.add((int(ch), oid))
        added_nodes += 1
    _atomic_write_text(story_path, json.dumps(existing_stories, ensure_ascii=False, indent=2) + "\n")

    existing_cards = json.loads(cards_path.read_text(encoding="utf-8")) if cards_path.exists() else []
    existing_card_ids = {str(c.get("card_id")) for c in existing_cards if isinstance(c, dict) and c.get("card_id")}

    added_cards = 0
    for cd in cards_draft:
        if not isinstance(cd, dict):
            continue
        if not include_conflicts and cd.get("verification_status") == "conflict":
            continue
        cid = str(cd.get("card_id") or "")
        if not cid or cid in existing_card_ids:
            continue
        clean_card = {
            k: v
            for k, v in cd.items()
            if k not in ("verification_status", "verification_note")
        }
        existing_cards.append(KnowledgeCard.model_validate(clean_card).model_dump(mode="json", exclude_none=True))
        existing_card_ids.add(cid)
        added_cards += 1
    _atomic_write_text(cards_path, json.dumps(existing_cards, ensure_ascii=False, indent=2) + "\n")

    return {"added_story_nodes": added_nodes, "added_cards": added_cards}


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Multi-source game guide extractor and ID alignment pipeline")
    parser.add_argument("--game", required=True, help="Target game_id under games/")
    parser.add_argument("--chapters", default=None, help="Comma-separated chapter numbers, e.g. 3,4,5")
    parser.add_argument("--sources", type=Path, default=None, help="Path to sources.json")
    parser.add_argument("--catalog-index", type=Path, default=None, help="Path to skeleton catalog_index.json")
    parser.add_argument("--games-dir", type=Path, default=None, help="Override games root directory")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for drafted nodes/cards")
    parser.add_argument("--cache-dir", type=Path, default=None, help="HTML fetch cache directory")
    parser.add_argument("--refresh-cache", action="store_true", help="Ignore existing HTML cache and re-fetch")
    parser.add_argument("--rebuild", action="store_true", help="Ignore per-chapter checkpoints and re-extract")
    parser.add_argument(
        "--rebuild-nodes",
        action="store_true",
        help="Re-extract StoryNodes with zone-scoped splitting and repair hints while preserving checkpoint cards",
    )
    parser.add_argument("--sleep-sec", type=float, default=0.5, help="Polite sleep between uncached HTTP fetches")
    parser.add_argument("--apply", action="store_true", help="Append verified drafts into story_graph.json and cards.json")
    args = parser.parse_args(argv)

    games_dir = args.games_dir or (repo_root / "games")
    sources_path = args.sources or (games_dir / args.game / "knowledge" / "sources.json")
    catalog_path = args.catalog_index or (repo_root / "data" / "runtime" / "skeleton" / args.game / "catalog_index.json")
    out_dir = args.out_dir or (repo_root / "data" / "runtime" / "ingested" / args.game)
    cache_dir = args.cache_dir or (repo_root / "data" / "runtime" / "guide_cache" / args.game)
    checkpoints_dir = out_dir / "checkpoints"

    if not sources_path.exists():
        print(f"[guide_ingestor] 未找到来源清单: {sources_path}", flush=True)
        return 1
    if not catalog_path.exists():
        print(f"[guide_ingestor] 未找到骨架索引: {catalog_path}（请先执行离线骨架导出）", flush=True)
        return 1

    manifest = SourceManifest.model_validate_json(sources_path.read_text(encoding="utf-8"))
    catalog_index = json.loads(catalog_path.read_text(encoding="utf-8"))
    selected_chapters: list[int] | None = None
    if args.chapters:
        selected_chapters = [int(x.strip()) for x in args.chapters.split(",") if x.strip()]

    llm_cfg = load_llm_config()
    if not llm_cfg.api_key:
        print("[guide_ingestor] 未检测到 DEEPSEEK_API_KEY，请在 .env 中配置后再运行抽取。", flush=True)
        return 1
    llm_cfg.timeout_sec = 240.0
    llm_cfg.max_tokens = 16384
    llm_cfg.reasoning_effort = "low"
    llm_cfg.temperature = 0.0
    llm_client = OpenAICompatibleLlmClient(llm_cfg)

    engine = FileKnowledgeEngine(games_dir=games_dir)
    existing_pack = engine.load_pack(args.game)

    result = asyncio.run(
        ingest_chapters(
            manifest=manifest,
            catalog_index=catalog_index,
            llm_client=llm_client,
            chapters=selected_chapters,
            existing_pack=existing_pack,
            cache_dir=cache_dir,
            refresh_cache=args.refresh_cache,
            checkpoints_dir=checkpoints_dir,
            rebuild=args.rebuild,
            rebuild_nodes_only=args.rebuild_nodes,
            fetch_sleep_sec=max(0.0, float(args.sleep_sec)),
        )
    )
    paths = write_ingestion_outputs(result, out_dir, existing_pack=existing_pack)
    s = result["summary"]
    print(
        f"[guide_ingestor] game={args.game} chapters={result['chapters']} | "
        f"nodes={s['story_nodes_draft']} cards={s['cards_draft']} conflicts={s['conflicts']}",
        flush=True,
    )
    for k, p in paths.items():
        print(f"[guide_ingestor] {k}={p}", flush=True)

    if args.apply:
        applied = apply_ingested_drafts(result, games_dir / args.game / "knowledge")
        print(
            f"[guide_ingestor] apply complete: +{applied['added_story_nodes']} story_nodes, "
            f"+{applied['added_cards']} cards",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
