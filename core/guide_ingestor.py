from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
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

_SYSTEM_PROMPT = """你是一个单机剧情/策略游戏的“多源攻略融合与三源交叉核对引擎”。
你的任务是根据给定的：
1) 本章游戏内部骨架字典（objective_id 与官方中文目标、zone_id 与中文地名、poi_id 与坐标点位、官方中文道具/武器/悬赏名称）
2) 多家独立中文主攻略文本（`PRIMARY:<站点组>`）
3) 英文 Wiki 攻略文本（`VERIFY:<站点组>`，交叉核对源）

严格按 JSON 格式抽取结构化攻略草稿，要求如下：
- **官方中文词表强约束**：所有地名、关键道具、珍宝、武器、悬赏任务与敌人名称必须优先采用输入字典（`zones`、`reference_items`、`reference_quests`）中的官方中文名称，主动纠正单一攻略站的错别字、错译或旧称呼。
- **三源 2:1 多数投票与交叉核对**：
  - 优先融合两家中文主源的路线细节、防漏收集与英文核对源的谜题步数/触发条件/Boss弱点；
  - 若 >=2 个独立来源实质一致，verification_status 设为 `"verified"` 并采信多数共识（无需报冲突）；
  - 若仅有单源提及且其他源未提及，设为 `"primary_only"`；
  - 仅在各方存在无法收敛为多数共识的实质性数值/谜题解法/路线顺序分歧时，设为 `"conflict"` 并在 `conflicts` 数组写明各自表述与裁决建议。
- **严谨 ID 对齐**：只能填写输入字典中实际存在的 objective_id、zone_id、poi_id！每个 objective 只选该子目标实际经过的 1-4 个核心 zone_id，不要把整章所有区域全塞进每个子目标。
- **渐进式紧凑防剧透文案**：
  - `direction`：1 句话（<=60字），只讲当前方向与立刻要做的事；
  - `approach`：1-2 句话（<=120字），讲核心战术/机制解法；
  - `walkthrough`：3-5 条编号步骤（以 `1. ` / `2. ` / `3. ` 换行），具体可执行；
  - `missables`：<=2 条易漏提醒，优先写武器、关键道具、可错过珍宝或支线。
- **高价值卡片 `cards`**：额外提取 2-4 张本章关键谜题、难点战斗/Boss 或区域防漏战术卡（`card_type` 仅限 `puzzle` / `tactic` / `boss` / `treasure`）。卡片的 `hints.walkthrough` 必须是 **2-4 条编号可执行步骤**（严禁直接复制 `approach` 一句话）。"""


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


def _build_extraction_prompt(
    game_id: str,
    chapter: int,
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
) -> str:
    objectives = chapter_index.get("skeleton_objectives") or []
    zones = chapter_index.get("zones") or []
    pois = chapter_index.get("pois") or []
    priority_kinds = {"weapon", "key_item", "puzzle", "treasure", "attachment", "small_key"}
    items = [
        f"{it.get('name')} ({it.get('kind')})"
        for it in (catalog_index.get("items") or [])
        if str(it.get("kind") or "").lower() in priority_kinds and it.get("name")
    ][:60]
    quests = [
        {k: v for k, v in q.items() if v}
        for q in (catalog_index.get("quests") or [])[:30]
    ]

    primary_text = _join_docs_text_by_group(primary_docs, "PRIMARY", 16000) or "(无可用中文主源文本)"
    verify_text = _join_docs_text_by_group(verify_docs, "VERIFY", 12000) or "(无可用英文核对源文本)"

    context_obj = {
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
            for p in pois[:40]
        ],
        "reference_items": items,
        "reference_quests": quests,
    }

    return (
        "请基于以下游戏本章内部字典与多源攻略原文，为本章所有目标融合抽取结构化攻略与战术卡片。\n\n"
        f"### 本章内部字典\n```json\n{json.dumps(context_obj, ensure_ascii=False, indent=1)}\n```\n\n"
        f"### 中文主攻略原文（按来源均分）\n{primary_text}\n\n"
        f"### 英文核对攻略原文\n{verify_text}\n\n"
        "### 输出 JSON 格式要求\n"
        "只输出一个 JSON 对象，包含 `story_nodes`、`cards`、`conflicts` 三个数组：\n"
        '- `story_nodes`: 每个元素必须包含 `objective_id`（对应上方 objectives 中的 ID）、`title`、'
        '`preferred_zone_ids`（只选该子目标经过的 1-4 个 zone_id）、`recommended_poi_ids`（<=4 个）、'
        '`hints` (`{"direction": ..., "approach": ..., "walkthrough": ...}`)、`missables`（<=2 条）、'
        '`verification_status` (`"verified"` / `"primary_only"` / `"conflict"`)、`verification_note`。\n'
        '- `cards`: 2-4 张关键谜题/高危战斗/Boss/防漏卡片，含 `card_id`（小写英文下划线，如 `"quarry_puzzle"`）、'
        '`card_type`（`puzzle`/`tactic`/`boss`/`treasure`）、`title`、`zone_ids`、`tags`、'
        '`hints`（其中 `walkthrough` 必须是 2-4 条编号步骤，严禁复制 `approach`）、`verification_status`。\n'
        '- `conflicts`: 若三源比对后仍有无法达成 2:1 多数共识的实质分歧，逐条列出 `{target, primary_claim, verify_claim, resolution_note}`；已由多数共识裁决或无分歧则为空数组 `[]`。\n'
    )


async def extract_chapter_draft(
    game_id: str,
    chapter: int,
    chapter_index: dict[str, Any],
    catalog_index: dict[str, Any],
    primary_docs: list[FetchedDocument],
    verify_docs: list[FetchedDocument],
    llm_client: OpenAICompatibleLlmClient,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run dual-source LLM extraction for a single chapter."""
    prompt = _build_extraction_prompt(
        game_id=game_id,
        chapter=chapter,
        chapter_index=chapter_index,
        catalog_index=catalog_index,
        primary_docs=primary_docs,
        verify_docs=verify_docs,
    )
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    last_exc: Exception | None = None
    attempts = [
        {"reasoning_effort": "low", "max_tokens": 16384},
        {"reasoning_effort": "none", "max_tokens": 8192},
    ]
    for attempt_idx, params in enumerate(attempts):
        resp = await llm_client.chat(
            messages,
            response_format={"type": "json_object"},
            reasoning_effort=params["reasoning_effort"],
            max_tokens=params["max_tokens"],
            temperature=0.0,
        )
        try:
            parsed = _extract_json_object(resp.content)
            break
        except Exception as exc:
            last_exc = exc
            if attempt_idx == 0:
                continue
            raise ValueError(f"Ch{chapter} JSON extraction failed: {last_exc}") from exc
    metrics = {
        "model": resp.model,
        "latency_ms": resp.latency_ms,
        "prompt_tokens": resp.prompt_tokens,
        "completion_tokens": resp.completion_tokens,
        "total_tokens": resp.total_tokens,
    }
    return parsed, metrics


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
    valid_zones: set[str] = {str(k) for k in (catalog_index.get("zones_by_id") or {}).keys()}
    valid_pois: set[str] = {
        str(p.get("poi_id"))
        for ch_data in (catalog_index.get("chapters") or {}).values()
        if isinstance(ch_data, dict)
        for p in (ch_data.get("pois") or [])
        if isinstance(p, dict) and p.get("poi_id")
    }
    divisor = catalog_index.get("zone_group_divisor")
    if existing_pack is not None:
        valid_zones.update(str(k) for k in existing_pack.config.zone_names.keys())
        valid_pois.update(p.poi_id for p in existing_pack.pois)
        if divisor is None:
            divisor = existing_pack.config.zone_group_divisor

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
    seen_obj_ids: set[str] = set()
    conflicts_review: list[dict[str, Any]] = []

    raw_nodes = raw_draft.get("story_nodes") if isinstance(raw_draft.get("story_nodes"), list) else []
    for raw_node in raw_nodes:
        if not isinstance(raw_node, dict):
            continue
        oid_raw = raw_node.get("objective_id")
        if oid_raw is None:
            continue
        oid_str = str(oid_raw).strip()
        if oid_str not in chapter_objs or oid_str in seen_obj_ids:
            continue
        seen_obj_ids.add(oid_str)

        skel_obj = chapter_objs[oid_str]
        raw_pref_zones = [str(z).strip() for z in (raw_node.get("preferred_zone_ids") or []) if str(z).strip()]
        filtered_zones = [z for z in raw_pref_zones if z in valid_zones]
        if not filtered_zones:
            filtered_zones = [
                str(z)
                for z in (skel_obj.get("preferred_zone_ids") or [])
                if str(z) in valid_zones
            ][:4]
        allowed_groups = _derive_zone_groups(filtered_zones, divisor)

        raw_pois = [str(p).strip() for p in (raw_node.get("recommended_poi_ids") or []) if str(p).strip()]
        filtered_pois = [p for p in raw_pois if p in valid_pois][:4]

        hints_raw = raw_node.get("hints") if isinstance(raw_node.get("hints"), dict) else {}
        direction_txt = str(hints_raw.get("direction") or "").strip() or f"推进当前目标：{skel_obj.get('title')}"
        approach_txt = str(hints_raw.get("approach") or "").strip() or direction_txt
        walkthrough_txt = str(hints_raw.get("walkthrough") or "").strip() or f"1. {approach_txt}"

        missables_raw = raw_node.get("missables") if isinstance(raw_node.get("missables"), list) else []
        missables = [str(m).strip() for m in missables_raw if str(m).strip()][:2]

        ver_status = str(raw_node.get("verification_status") or "primary_only").strip().lower()
        if ver_status not in ("verified", "primary_only", "conflict"):
            ver_status = "primary_only"
        ver_note = str(raw_node.get("verification_note") or "").strip() or None

        title_raw = str(raw_node.get("title") or "").strip()
        title = title_raw if title_raw else f"第 {chapter} 章 · {skel_obj.get('title')}"

        node_dict: dict[str, Any] = {
            "node_id": f"{game_id}_ch{chapter}_{oid_str}",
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

    aligned_cards: list[dict[str, Any]] = []
    seen_card_ids: set[str] = set()
    raw_cards = raw_draft.get("cards") if isinstance(raw_draft.get("cards"), list) else []
    for raw_card in raw_cards:
        if not isinstance(raw_card, dict):
            continue
        card_id = _sanitize_card_slug(str(raw_card.get("card_id") or raw_card.get("title") or ""), game_id, chapter)
        if card_id in seen_card_ids:
            suffix = 2
            while f"{card_id}_{suffix}" in seen_card_ids:
                suffix += 1
            card_id = f"{card_id}_{suffix}"
        seen_card_ids.add(card_id)

        card_type = str(raw_card.get("card_type") or "tactic").strip().lower()
        if card_type not in ("puzzle", "tactic", "boss", "treasure"):
            card_type = "tactic"

        raw_cz = [str(z).strip() for z in (raw_card.get("zone_ids") or []) if str(z).strip()]
        filtered_cz = [z for z in raw_cz if z in valid_zones]
        if not filtered_cz:
            filtered_cz = list(chapter_fallback_zones)

        hints_raw = raw_card.get("hints") if isinstance(raw_card.get("hints"), dict) else {}
        c_title = str(raw_card.get("title") or "").strip() or card_id
        c_dir = str(hints_raw.get("direction") or "").strip() or c_title
        c_app = str(hints_raw.get("approach") or "").strip() or c_dir
        c_walk = str(hints_raw.get("walkthrough") or "").strip() or f"1. {c_app}"
        c_tags = [str(t).strip() for t in (raw_card.get("tags") or []) if str(t).strip()]

        ver_status = str(raw_card.get("verification_status") or "primary_only").strip().lower()
        if ver_status not in ("verified", "primary_only", "conflict"):
            ver_status = "primary_only"

        card_dict: dict[str, Any] = {
            "card_id": card_id,
            "card_type": card_type,
            "chapter": int(chapter),
            "title": c_title,
            "zone_ids": filtered_cz,
            "tags": c_tags,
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
        aligned_cards.append(dumped_card)

        if ver_status == "conflict":
            conflicts_review.append(
                {
                    "chapter": int(chapter),
                    "target": dumped_card["card_id"],
                    "primary_claim": dumped_card["title"],
                    "verify_claim": "卡片被标注为 conflict，请复核中英文描述差异",
                    "resolution_note": "请人工对比来源链接确认后再合入",
                    "source_refs": source_refs,
                }
            )

    raw_conflicts = raw_draft.get("conflicts") if isinstance(raw_draft.get("conflicts"), list) else []
    for c in raw_conflicts:
        if not isinstance(c, dict):
            continue
        conflicts_review.append(
            {
                "chapter": int(chapter),
                "target": str(c.get("target") or f"ch{chapter}"),
                "primary_claim": str(c.get("primary_claim") or ""),
                "verify_claim": str(c.get("verify_claim") or ""),
                "resolution_note": str(c.get("resolution_note") or ""),
                "source_refs": source_refs,
            }
        )

    return {
        "chapter": int(chapter),
        "expected_objectives": len(chapter_objs),
        "story_nodes": aligned_nodes,
        "cards": aligned_cards,
        "conflicts": conflicts_review,
        "source_refs": source_refs,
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
) -> dict[str, Any]:
    """Fetch sources, extract bilingual-verified drafts, align IDs, and summarize."""
    selected = set(chapters) if chapters else None
    all_nodes: list[dict[str, Any]] = []
    all_cards: list[dict[str, Any]] = []
    all_conflicts: list[dict[str, Any]] = []
    chapter_reports: list[dict[str, Any]] = []

    chapters_map = catalog_index.get("chapters") if isinstance(catalog_index.get("chapters"), dict) else {}

    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20.0),
        headers={"User-Agent": _DEFAULT_USER_AGENT},
    ) as http_session:
        for ch_spec in manifest.chapters:
            if selected is not None and ch_spec.chapter not in selected:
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
                primary_docs.append(
                    await fetch_source_document(
                        src,
                        cache_dir=cache_dir,
                        refresh_cache=refresh_cache,
                        session=http_session,
                    )
                )

            verify_docs: list[FetchedDocument] = []
            for src in ch_spec.verify_sources:
                verify_docs.append(
                    await fetch_source_document(
                        src,
                        cache_dir=cache_dir,
                        refresh_cache=refresh_cache,
                        session=http_session,
                    )
                )

            raw_draft, llm_metrics = await extract_chapter_draft(
                game_id=manifest.game_id,
                chapter=ch_spec.chapter,
                chapter_index=ch_index,
                catalog_index=catalog_index,
                primary_docs=primary_docs,
                verify_docs=verify_docs,
                llm_client=llm_client,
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

            all_nodes.extend(aligned["story_nodes"])
            all_cards.extend(aligned["cards"])
            all_conflicts.extend(aligned["conflicts"])

            status_counts = {"verified": 0, "primary_only": 0, "conflict": 0}
            for item in [*aligned["story_nodes"], *aligned["cards"]]:
                st = str(item.get("verification_status") or "primary_only")
                status_counts[st] = status_counts.get(st, 0) + 1

            group_counts: dict[str, dict[str, int]] = {}
            for d in [*primary_docs, *verify_docs]:
                grp = (d.source_group or "").strip() or "default"
                bucket = group_counts.setdefault(grp, {"ok": 0, "total": 0})
                bucket["total"] += 1
                if d.ok:
                    bucket["ok"] += 1

            chapter_reports.append(
                {
                    "chapter": ch_spec.chapter,
                    "expected_objectives": aligned["expected_objectives"],
                    "story_nodes_count": len(aligned["story_nodes"]),
                    "cards_count": len(aligned["cards"]),
                    "conflicts_count": len(aligned["conflicts"]),
                    "status_counts": status_counts,
                    "primary_ok": sum(1 for d in primary_docs if d.ok),
                    "primary_total": len(primary_docs),
                    "verify_ok": sum(1 for d in verify_docs if d.ok),
                    "verify_total": len(verify_docs),
                    "group_counts": group_counts,
                    "source_refs": aligned["source_refs"],
                    "llm_metrics": llm_metrics,
                }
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
    """Render a Chinese Markdown review report of dual-source extracted drafts."""
    gid = result["game_id"]
    s = result["summary"]
    lines: list[str] = [
        f"# 双源攻略抽取与自动对齐审核报告 · `{gid}`",
        "",
        f"- 生成时间: `{result['generated_at']}`",
        f"- 处理章节: `{result['chapters']}` | 剧情节点草稿: **{s['story_nodes_draft']}** | 战术/谜题卡片: **{s['cards_draft']}** | 冲突待核对: **{s['conflicts']}**",
        "",
        "## 分章核对汇总",
        "",
        "| 章节 | 目录目标数 | 对齐节点数 | 卡片数 | 各站点源抓取成功 | 核验状态 (verified / primary / conflict) | 耗时 / Tokens |",
        "| :---: | :---: | :---: | :---: | :--- | :---: | :---: |",
    ]
    for cr in result.get("chapter_reports") or []:
        sc = cr.get("status_counts") or {}
        lm = cr.get("llm_metrics") or {}
        gc = cr.get("group_counts") or {}
        if gc:
            src_summary = " · ".join(f"{k}:{v.get('ok', 0)}/{v.get('total', 0)}" for k, v in gc.items())
        else:
            src_summary = f"主:{cr['primary_ok']}/{cr['primary_total']} · 核:{cr['verify_ok']}/{cr['verify_total']}"
        lines.append(
            f"| 第 {cr['chapter']} 章 | {cr['expected_objectives']} | {cr['story_nodes_count']} | "
            f"{cr['cards_count']} | {src_summary} | "
            f"{sc.get('verified', 0)} / {sc.get('primary_only', 0)} / {sc.get('conflict', 0)} | "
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
        lines.extend(
            [
                f"\n### `{card['card_id']}` · [{card.get('card_type')}] {card['title']} (`{card.get('verification_status')}`)",
                f"- `zone_ids`: `{card.get('zone_ids')}` | `tags`: `{card.get('tags')}`",
                f"- **L1**: {hints.get('direction')}",
                f"- **L2**: {hints.get('approach')}",
                f"- **L3**:\n{hints.get('walkthrough')}",
                f"- **来源 (`source_ref`)**: `{card.get('source_ref')}`",
            ]
        )

    return "\n".join(lines)


def write_ingestion_outputs(result: dict[str, Any], out_dir: Path) -> dict[str, Path]:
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
    parser = argparse.ArgumentParser(description="Dual-source game guide extractor and ID alignment pipeline")
    parser.add_argument("--game", required=True, help="Target game_id under games/")
    parser.add_argument("--chapters", default=None, help="Comma-separated chapter numbers, e.g. 3,4,5")
    parser.add_argument("--sources", type=Path, default=None, help="Path to sources.json")
    parser.add_argument("--catalog-index", type=Path, default=None, help="Path to skeleton catalog_index.json")
    parser.add_argument("--games-dir", type=Path, default=None, help="Override games root directory")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory for drafted nodes/cards")
    parser.add_argument("--cache-dir", type=Path, default=None, help="HTML fetch cache directory")
    parser.add_argument("--refresh-cache", action="store_true", help="Ignore existing HTML cache and re-fetch")
    parser.add_argument("--apply", action="store_true", help="Append verified drafts into story_graph.json and cards.json")
    args = parser.parse_args(argv)

    games_dir = args.games_dir or (repo_root / "games")
    sources_path = args.sources or (games_dir / args.game / "knowledge" / "sources.json")
    catalog_path = args.catalog_index or (repo_root / "data" / "runtime" / "skeleton" / args.game / "catalog_index.json")
    out_dir = args.out_dir or (repo_root / "data" / "runtime" / "ingested" / args.game)
    cache_dir = args.cache_dir or (repo_root / "data" / "runtime" / "guide_cache" / args.game)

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
    llm_cfg.timeout_sec = 180.0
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
        )
    )
    paths = write_ingestion_outputs(result, out_dir)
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
