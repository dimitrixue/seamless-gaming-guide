"""Read-only desktop encyclopedia. Never replaces a live telemetry frame."""

import asyncio
import json
import re
from functools import lru_cache

from core.companion_config import CompanionConfig
from core.guide_agent import GuideAnswer
from core.models import HudHint


_FOLLOWUP_SPLIT_RE = re.compile(r"(?:\r?\n|\s)*<<<\s*NEXT\s*>>>\s*", re.IGNORECASE)
_FOLLOWUP_PREFIX_RE = re.compile(
    r"^(?:[\d一二三四五]+[\.、\)]\s*|[-•·*]\s*|(?:追问|顺延追问|推荐追问|下一问|联想问题|Q)\s*[:：]\s*)"
)
_NORM_STRIP_RE = re.compile(r"[\s？?。！!，,、:：;；\"'“”‘’《》【】\[\]()（）·…—\-]+")
_CARD_TYPE_TEMPLATES = {
    "encounter": "{title}怎么打更稳？",
    "hazard": "{title}怎么避坑？",
    "mechanic": "{title}具体怎么解？",
    "treasure": "{title}在哪拿不容易漏？",
    "collectible": "{title}怎么找最全？",
}
_GENERIC_FOLLOWUPS = (
    "当前阶段还有哪些容易漏的要点？",
    "接下来优先准备什么装备或资源？",
    "这一带探索有什么省心路线？",
)


def _normalize_question(text: str) -> str:
    return _NORM_STRIP_RE.sub("", str(text or "")).lower()


def _clean_followup(raw: str) -> str:
    lines = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    if not lines:
        return ""
    text = lines[0]
    text = _FOLLOWUP_PREFIX_RE.sub("", text).strip()
    text = text.strip("「」『』“”\"'()（）[]【】 ")
    text = _FOLLOWUP_PREFIX_RE.sub("", text).strip()
    if not text:
        return ""
    if text.endswith(("?", "。", "!", "！")):
        text = text[:-1] + "？"
    elif not text.endswith("？"):
        text = text + "？"
    if len(text) < 5 or len(text) > 28:
        return ""
    return text


def parse_answer_and_followup(raw: str) -> tuple[str, str]:
    text = str(raw or "").strip()
    if not text:
        return "", ""
    parts = _FOLLOWUP_SPLIT_RE.split(text, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), _clean_followup(parts[1])
    return text, ""


@lru_cache(maxsize=32)
def library(folder):
    def read(name, default):
        path = folder / name
        return (
            json.loads(path.read_text(encoding="utf8")) if path.is_file() else default
        )

    manifest = read("manifest.json", {})
    sample = read("fixtures/demo_replay.json", {})
    sample["wiki_tips"] = read("fixtures/wiki_tips.json", [])
    sample["desktop_questions"] = list(
        ((manifest.get("desktop") or {}).get("questions")) or []
    )
    cards = read("knowledge/cards.json", [])
    nodes = read("knowledge/story_graph.json", [])
    pois = read("knowledge/pois.json", [])
    chapters = {
        r["chapter"] for r in cards + nodes if isinstance(r.get("chapter"), int)
    }
    stage = (sample.get("region") or {}).get("chapter")
    if isinstance(stage, int):
        chapters.add(stage)
    return cards, pois, sorted(chapters) or [1], sample


def fallback_followup(
    folder,
    chapter: int,
    spoiler_free: bool = True,
    exclude_questions: list[str] | None = None,
    current_question: str = "",
) -> str:
    cards, _, _, sample = library(folder)
    excluded = [str(q).strip() for q in (exclude_questions or []) if str(q).strip()]
    excluded_norm = {_normalize_question(q) for q in excluded}
    if current_question:
        excluded_norm.add(_normalize_question(current_question))
    excluded_norm.discard("")

    pool: list[str] = []
    seen_pool: set[str] = set()

    def add_candidate(raw: str) -> None:
        cleaned = _clean_followup(raw)
        if not cleaned:
            return
        norm = _normalize_question(cleaned)
        if not norm or norm in seen_pool:
            return
        seen_pool.add(norm)
        pool.append(cleaned)

    for q in sample.get("desktop_questions") or []:
        add_candidate(q)

    for row in cards:
        if spoiler_free and isinstance(chapter, int):
            rc = row.get("chapter")
            if not isinstance(rc, int) or rc > chapter:
                continue
        title = str(row.get("title") or "").strip()
        if 2 <= len(title) <= 14:
            tpl = _CARD_TYPE_TEMPLATES.get(
                str(row.get("card_type") or ""), "{title}有什么技巧？"
            )
            add_candidate(tpl.format(title=title))

    for tip in sample.get("wiki_tips") or []:
        terms = [str(t).strip() for t in (tip.get("terms") or []) if str(t).strip()]
        if terms and 2 <= len(terms[0]) <= 12:
            add_candidate(f"{terms[0]}怎么处理最顺手？")

    for generic in _GENERIC_FOLLOWUPS:
        add_candidate(generic)

    for cand in pool:
        if _normalize_question(cand) not in excluded_norm:
            return cand

    # If the entire pool was exhausted in a very long session, avoid duplicating visible chips.
    visible_norm = {_normalize_question(q) for q in excluded[:3]}
    for cand in pool:
        if _normalize_question(cand) not in visible_norm:
            return cand
    return pool[0] if pool else _GENERIC_FOLLOWUPS[0]


def lookup(folder, question, level, chapter, spoiler_free=True):
    cards, _, chapters, sample = library(folder)
    if spoiler_free and chapter is not None and chapter not in chapters:
        raise ValueError("unknown progress stage")

    def score(row):
        title = row.get("title", "")
        hits = sum(t in question for t in row.get("tags", []) if len(t) > 1)
        return (
            10 * bool(title and title in question)
            + hits
            + sum(title[i : i + 2] in question for i in range(len(title) - 1))
        )

    relevant = sorted(
        (
            r
            for r in cards
            if (
                not spoiler_free
                or (isinstance(r.get("chapter"), int) and r["chapter"] <= chapter)
            )
            and score(r)
        ),
        key=score,
        reverse=True,
    )[:3]
    # Avoid unrelated matches on a shared location or item name.
    if relevant:
        best = score(relevant[0])
        relevant = [r for r in relevant if score(r) == best]
    facts = [
        r["title"] + " · " + r["hints"][level]
        for r in relevant
        if (r.get("hints") or {}).get(level)
    ]
    if not facts and (
        not spoiler_free or (sample.get("region") or {}).get("chapter") == chapter
    ):
        hints = sample.get("extensions", {}).get("replay_hints", {})
        for tip in sample.get("wiki_tips", []):
            if any(term in question for term in tip["terms"]):
                return [tip[level]] if tip.get(level) else []
        if hints.get("title") and score(hints) and hints.get(level):
            facts = [hints["title"] + " · " + hints[level]]
    return [f for f in facts if f]


async def ask_wiki(
    agent,
    request,
    folder,
    chapter,
    local_only=False,
    spoiler_free=True,
    exclude_questions=None,
):
    facts = await asyncio.to_thread(
        lookup, folder, request.question, request.hint_level, chapter, spoiler_free
    )
    exclude_list = [str(q).strip() for q in (exclude_questions or []) if str(q).strip()]
    excluded_norm = {_normalize_question(q) for q in exclude_list}
    excluded_norm.add(_normalize_question(request.question))
    excluded_norm.discard("")

    local = True
    elapsed = 0
    answer = "\n".join(facts[:3])
    reason = "offline"
    ai_followup = ""
    followup_instruction = (
        "回答正文结束后，另起一行单独输出 <<<NEXT>>>，紧接 1 条顺着刚才话题自然延展的短追问"
        "（16字以内、以问号结尾、严守防剧透规则、不要与已问或已有联想问题重复，不要加引号或序号）。"
    )
    if request.hint_level == "direction":
        facts = facts[:1]
        answer = "\n".join(facts)
    if (
        not local_only
        and (facts or not spoiler_free)
        and agent.llm_client.is_configured
    ):
        spoiler_rule = (
            f"已开启防剧透：仅基于当前存档进度（第 {chapter} 阶段及之前）回答，绝不剧透后续剧情、未到区域或后期Boss。"
            if spoiler_free
            else "已关闭防剧透：可基于整款游戏的完整内容直接、透彻地解答。"
        )
        spoiler_rule += {
            "direction": "仅提示方向，保留解法。",
            "approach": "解释思路，避免逐步揭底。",
            "walkthrough": "分步给出做法。",
        }[request.hint_level]
        if facts:
            prompt = (
                f"这是{request.game_id}的随行游戏百科。{spoiler_rule}"
                "结合参考事实自然、清晰地解答玩家问题，给出直接有用的思路与要点；"
                "不要在回答中出现“按资料来/资料里提到”等机械话术，不要加角色名前缀或“别急/别慌”模板开场。"
                "正文简体中文纯文本，160字以内。"
                + followup_instruction
                + CompanionConfig.load().prompt()
            )
            user_content = json.dumps(
                {
                    "问题": request.question,
                    "参考事实": facts,
                    "已有或已问问题": exclude_list[:12],
                },
                ensure_ascii=False,
            )
        else:
            prompt = (
                f"你是{request.game_id}的随行游戏百科助手。{spoiler_rule}"
                "请结合对该游戏的准确常识自然作答，不确定的具体数值不要编造；"
                "直接顺着问题清晰回答，不要加名字前缀或“别急/别慌”模板开场。"
                "正文简体中文纯文本，160字以内。"
                + followup_instruction
                + CompanionConfig.load().prompt()
            )
            user_content = json.dumps(
                {
                    "问题": request.question,
                    "游戏": request.game_id,
                    "防剧透": spoiler_free,
                    "存档阶段": chapter,
                    "已有或已问问题": exclude_list[:12],
                },
                ensure_ascii=False,
            )
        try:
            result = await agent.llm_client.chat(
                [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": user_content},
                ],
                fast=True,
            )
            parsed_answer, parsed_followup = parse_answer_and_followup(result.content)
            if parsed_answer:
                answer = parsed_answer
                elapsed = result.latency_ms
                local = False
            if (
                parsed_followup
                and _normalize_question(parsed_followup) not in excluded_norm
            ):
                ai_followup = parsed_followup
        except Exception:
            reason = "service_unavailable"
    if not answer:
        answer = "当前资料还没有覆盖这个问题。请换个关键词，或试试下方的推荐问题。"
    if ai_followup:
        follow_up = ai_followup
        follow_up_source = "ai"
    else:
        follow_up = await asyncio.to_thread(
            fallback_followup,
            folder,
            chapter,
            spoiler_free,
            exclude_list,
            request.question,
        )
        follow_up_source = "local"
    return GuideAnswer(
        game_id=request.game_id,
        session_id="wiki",
        hint_level=request.hint_level,
        hud_hint=HudHint(
            game_id=request.game_id,
            hint_level=request.hint_level,
            title="随行百科",
            body=answer,
        ),
        fallback_used=local,
        fallback_reason=reason if local else None,
        llm_metrics={"latency_ms": elapsed, "source": "local" if local else "ai"},
        context_summary={
            "chapter": chapter,
            "spoiler_free": spoiler_free,
            "matched": len(facts),
            "follow_up_question": follow_up,
            "follow_up_source": follow_up_source,
        },
    )
