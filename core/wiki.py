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
    sample["question_stages"] = (manifest.get("desktop") or {}).get("question_stages") or {}
    cards = read("knowledge/cards.json", [])
    raw_graph = read("knowledge/story_graph.json", [])
    nodes = raw_graph.get("nodes", []) if isinstance(raw_graph, dict) else (raw_graph if isinstance(raw_graph, list) else [])
    config = read("knowledge/config.json", {})
    categories = config.get("public_poi_categories") if isinstance(config, dict) else None
    sample["public_poi_categories"] = (
        [c for c in categories if isinstance(c, str) and c] if isinstance(categories, list) else []
    )
    pois = read("knowledge/pois.json", [])
    chapters = {
        r["chapter"] for r in cards + nodes if isinstance(r, dict) and isinstance(r.get("chapter"), int)
    }
    stage = (sample.get("region") or {}).get("chapter")
    if isinstance(stage, int):
        chapters.add(stage)
    return cards, pois, sorted(chapters) or [1], sample


@lru_cache(maxsize=32)
def _nodes(folder):
    path = folder / "knowledge/story_graph.json"
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf8"))
    if isinstance(raw, dict):
        items = raw.get("nodes") or []
        return items if isinstance(items, list) else []
    return raw if isinstance(raw, list) else []


def stage_questions(sample, chapter):
    gates = sample.get("question_stages") or {}
    return [q for q in sample.get("desktop_questions", [])
            if chapter is None or gates.get(q, 1) <= chapter]


def stage_tips(sample, chapter):
    return [tip for tip in sample.get("wiki_tips", [])
            if chapter is None or tip.get("chapter", 1) <= chapter]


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

    for q in stage_questions(sample, chapter if spoiler_free else None):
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

    for node in _nodes(folder):
        if not isinstance(node, dict):
            continue
        if spoiler_free and isinstance(chapter, int):
            nc = node.get("chapter")
            if not isinstance(nc, int) or nc > chapter:
                continue
        title = str(node.get("title") or "").strip()
        if 3 <= len(title) <= 14:
            add_candidate(f"{title}有什么注意要点？")

    for tip in stage_tips(sample, chapter if spoiler_free else None):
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


def _score_text_match(question: str, title: str, tags: list[str] | None = None, extra: str = "") -> int:
    clean_title = str(title or "").strip()
    hits = sum(
        2 if len(str(t)) >= 3 else 1
        for t in (tags or [])
        if len(str(t)) > 1 and str(t) in question
    )
    bigrams = sum(
        clean_title[i : i + 2] in question
        for i in range(max(0, len(clean_title) - 1))
    )
    extra_hits = 2 if (extra and len(extra) >= 2 and extra in question) else 0
    return 10 * bool(clean_title and clean_title in question) + hits + bigrams + extra_hits


def _lookup_entries(folder, question, level, chapter, spoiler_free=True):
    cards, pois, chapters, sample = library(folder)
    if spoiler_free and chapter is None:
        chapter = chapters[0]
    if spoiler_free and chapter not in chapters:
        raise ValueError("unknown progress stage")

    def card_score(row):
        return _score_text_match(question, row.get("title", ""), row.get("tags", []))

    relevant_cards = sorted(
        (
            r
            for r in cards
            if (
                not spoiler_free
                or (type(r.get("chapter")) is int and r["chapter"] <= chapter)
            )
            and card_score(r)
        ),
        key=card_score,
        reverse=True,
    )[:3]
    if relevant_cards:
        best = card_score(relevant_cards[0])
        relevant_cards = [r for r in relevant_cards if card_score(r) == best]

    def node_score(node):
        if not isinstance(node, dict):
            return 0
        tags = list(node.get("tags") or []) + list(node.get("zone_names") or [])
        return _score_text_match(question, node.get("title", ""), tags)

    relevant_nodes = sorted(
        (
            n
            for n in _nodes(folder)
            if isinstance(n, dict)
            and (
                not spoiler_free
                or (type(n.get("chapter")) is int and n["chapter"] <= chapter)
            )
            and node_score(n) >= 3
        ),
        key=node_score,
        reverse=True,
    )[:2]

    def poi_score(poi):
        if not isinstance(poi, dict):
            return 0
        tags = list(poi.get("tags") or [])
        summary = str(poi.get("summary") or "")
        return _score_text_match(question, poi.get("name", ""), tags) + (
            sum(
                1
                for tok in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]{2,}", question)
                if len(tok) >= 2 and tok in summary
            )
        )

    relevant_pois = sorted(
        (
            p
            for p in pois
            if isinstance(p, dict)
            and (
                not spoiler_free
                or (p.get("chapter") is None and p.get("category") in sample["public_poi_categories"])
                or (type(p.get("chapter")) is int and p["chapter"] <= chapter)
            )
            and poi_score(p) >= 4
        ),
        key=poi_score,
        reverse=True,
    )[:3]
    return relevant_cards, relevant_nodes, relevant_pois, sample


def _allowed_hints(hints, level):
    levels = ("direction", "approach", "walkthrough")
    return [(key, hints[key]) for key in reversed(levels[:levels.index(level) + 1]) if hints.get(key)]


def _best_hint(hints, level):
    return next((text for _, text in _allowed_hints(hints, level)), "")


def lookup(folder, question, level, chapter, spoiler_free=True):
    relevant_cards, relevant_nodes, relevant_pois, sample = _lookup_entries(
        folder, question, level, chapter, spoiler_free=spoiler_free
    )
    facts = [
        r["title"] + " · " + text
        for r in relevant_cards
        if (text := _best_hint(r.get("hints") or {}, level))
    ]
    if not facts:
        for node in relevant_nodes:
            hints = node.get("hints") or {}
            text = _best_hint(hints, level)
            if text:
                facts.append(f"{node.get('title', '阶段要点')} · {text}")
    if not facts:
        for poi in relevant_pois:
            summary = str(poi.get("summary") or "").strip()
            name = str(poi.get("name") or "").strip()
            if name and summary:
                facts.append(f"{name} · {summary}")
    if not facts and (
        not spoiler_free or (sample.get("region") or {}).get("chapter") == chapter
    ):
        hints = sample.get("extensions", {}).get("replay_hints", {})
        for tip in stage_tips(sample, chapter if spoiler_free else None):
            if any(term in question for term in tip["terms"]):
                if text := _best_hint(tip, level):
                    return [text]
        if hints.get("title") and _score_text_match(question, hints.get("title", ""), hints.get("tags", [])) and (text := _best_hint(hints, level)):
            facts = [hints["title"] + " · " + text]
    return [f for f in facts if f]


def _rich_reference_facts(folder, question, level, chapter, spoiler_free=True) -> list[str]:
    """Assemble richer spoiler-safe context (cards + walkthrough + story_graph + POIs) for desktop AI answers."""
    relevant_cards, relevant_nodes, relevant_pois, _ = _lookup_entries(
        folder, question, level, chapter, spoiler_free=spoiler_free
    )
    refs: list[str] = []
    seen: set[str] = set()

    def add(item: str) -> None:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            refs.append(clean)

    labels = {"direction": "方向", "approach": "思路", "walkthrough": "详步"}
    for source, rows in (("攻略卡", relevant_cards), ("剧情/任务节点", relevant_nodes)):
        for row in rows:
            allowed = _allowed_hints(row.get("hints") or {}, level)
            if allowed:
                body = "｜".join(f"{labels[key]}：{text}" for key, text in allowed)
                add(f"[{source}] {row.get('title') or source}｜{body}")

    for poi in relevant_pois:
        name = str(poi.get("name") or "").strip()
        summary = str(poi.get("summary") or "").strip()
        cat = str(poi.get("category") or "").strip()
        if name and summary:
            tag = f"（{cat}）" if cat else ""
            add(f"[地点/收集POI] {name}{tag}：{summary}")

    return refs[:6]


_WIKI_LENGTH_HINTS = {
    "warm_friend": "正文 300–500 字。这是桌面百科阅读场景，不是紧张战斗中，请把来龙去脉讲透：先给最稳妥的核心思路，再分步骤说明实操细节、推荐准备和容易踩的坑。",
    "tactical_coach": "正文 300–550 字。这是桌面战前百科简报，请把机制讲透：先给核心决策，再分条拆解前置条件、执行步骤、站位/配装取舍与高危避坑信号。",
    "banter_buddy": "正文 300–500 字。这是桌面百科闲聊场景，保持熟人开黑的轻松幽默，同时把机制逻辑、好用套路、实战细节与避坑点都展开说清，不要为了抖机灵省掉干货。",
    "concise_wiki": "正文 150–260 字。保持极简百科定位：用高密度结构化要点直给核心结论、成立条件、关键步骤与例外/避坑点，零废话。",
}


_WIKI_STYLES = {
    "warm_friend": "关注玩家此刻最费劲的地方。优先挑容错高、少折腾的办法，聊清哪件事可以先放一放。"
                   "有人说试过了，就换个切入点。只在对方真的沮丧时接住情绪。像熟人聊天，别每次都用‘咱们’。",
    "tactical_coach": "判断哪个决定最影响成败。优先说何时行动、何时放弃，资源紧才讨论取舍。"
                      "有明确风险就给可观察的切换信号。动词有力，简单问题直接答，别套目标和执行清单。",
    "banter_buddy": "像个懂游戏的损友，找眼下机制中好笑或反直觉的一处，用玩家听得懂的生活细节讲透。"
                    "笑点落在局面上。没有好梗就痛快给答案，紧急时先帮忙。别复用口头禅、网络热词或拿玩家开涮。",
    "concise_wiki": "像能随时查证的行家。先给成立条件或判定标准，只补足会改变结论的例外。"
                    "能用一个短句就收住，比较题才并列两个选项。删去寒暄、自称、评价和重复题干。",
}


@lru_cache(maxsize=32)
def _voices(folder):
    path = folder / "fixtures/wiki_voices.json"
    return json.loads(path.read_text(encoding="utf8")) if path.is_file() else []


def clear_caches() -> None:
    library.cache_clear()
    _nodes.cache_clear()
    _voices.cache_clear()


def _local_reply(persona, facts):
    # Preserve conditions and negations in unedited knowledge. Never invent banter.
    def body(fact):
        return fact.partition(" · ")[2] or fact
    if persona == "concise_wiki" and len(facts) == 1:
        return body(facts[0])
    if persona == "tactical_coach":
        return "\n".join("• " + step.strip() for fact in facts
                         for step in fact.split("；") if step.strip())
    if persona == "warm_friend":
        return "\n".join(body(f) if len(facts) == 1 else f for f in facts).replace("；", "。")
    return "\n".join(facts)


async def ask_wiki(
    agent,
    request,
    folder,
    chapter,
    local_only=False,
    spoiler_free=True,
    exclude_questions=None,
):
    companion = CompanionConfig.load()
    facts = await asyncio.to_thread(
        lookup, folder, request.question, request.hint_level, chapter, spoiler_free
    )
    exclude_list = [str(q).strip() for q in (exclude_questions or []) if str(q).strip()]
    excluded_norm = {_normalize_question(q) for q in exclude_list}
    excluded_norm.add(_normalize_question(request.question))
    excluded_norm.discard("")

    local = True
    elapsed = 0
    example = next((row for row in _voices(folder)
                    if request.hint_level == "approach" and (not spoiler_free or row["chapter"] <= chapter)
                    and _normalize_question(request.question) in row["questions"]), None)
    answer = example[companion.persona_id] if example else _local_reply(companion.persona_id, facts)
    if example:
        facts = [answer]
    reason = "offline"
    ai_followup = ""
    followup_instruction = (
        "回答正文结束后，另起一行单独输出 <<<NEXT>>>，紧接 1 条顺着刚才话题自然延展的短追问"
        "（16字以内、以问号结尾、严守防剧透规则、不要与已问或已有联想问题重复，不要加引号或序号）。"
    )
    style = (companion.prompt() + "\n百科表达：" + _WIKI_STYLES[companion.persona_id]
             + "先判断玩家问的是选择、原因、定位还是排障。按角色侧重点取舍，事实和关键限制必须一致。"
             "简单问题别硬演。禁止固定开场、结尾、栏目名、自报姓名和逐句改写资料。"
             "短追问从这个角色会留意的另一个具体细节自然延伸。参考事实若已有口吻，保留信息，换一种说法。"
             + f" 保持提示层级 {request.hint_level}，不可因口吻补写事实或泄露后续内容。")
    if not local_only and agent.llm_client.is_configured:
        rich_facts = await asyncio.to_thread(
            _rich_reference_facts,
            folder,
            request.question,
            request.hint_level,
            chapter,
            spoiler_free,
        )
        effective_facts = rich_facts or facts
        length_rule = _WIKI_LENGTH_HINTS.get(
            companion.persona_id, _WIKI_LENGTH_HINTS["warm_friend"]
        )
        format_rule = (
            "排版要求：允许用自然空行分段、序号列表（1. 2. 3.）、短横线要点（- ）与 **关键术语加粗** 方便桌面阅读；"
            "不要使用 # 标题语法或代码块，不要出现“按资料来/资料里提到”等机械话术，不要加角色名前缀或“别急/别慌”模板开场。"
        )
        spoiler_rule = (
            f"已开启防剧透：仅基于当前存档进度（第 {chapter} 阶段及之前）回答，绝不剧透后续剧情、未到区域或后期Boss。"
            if spoiler_free
            else "已关闭防剧透：可基于整款游戏的完整内容直接、透彻地解答。"
        )
        level_rule = {
            "direction": "只给方向，不讲解法、步骤或坐标。",
            "approach": "可以解释方向和思路，不列保姆级详步，不给精确坐标。",
            "walkthrough": "可给出已解锁范围内的完整详步。",
        }[request.hint_level]
        if effective_facts:
            prompt = (
                f"这是{request.game_id}的随行游戏百科。{spoiler_rule}"
                "结合参考事实完整、透彻地解答玩家问题，给出可直接照做的思路、细节与避坑要点。"
                + length_rule
                + level_rule
                + format_rule
                + followup_instruction
                + style
            )
            user_content = json.dumps(
                {
                    "问题": request.question,
                    "参考事实": effective_facts,
                    "已有或已问问题": exclude_list[:12],
                },
                ensure_ascii=False,
            )
        else:
            prompt = (
                f"你是{request.game_id}的随行游戏百科助手。{spoiler_rule}"
                "请结合对该游戏的准确常识完整、透彻地作答，不确定的冷门具体数值不要编造。"
                + length_rule
                + level_rule
                + format_rule
                + followup_instruction
                + style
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
        answer = "当前进度的本地资料还没有覆盖这个问题。配置 AI API Key 后可直接自由问答，或试试下方的推荐问题。"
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
            "persona_id": companion.persona_id,
            "partner_name": companion.partner_name,
            "follow_up_question": follow_up,
            "follow_up_source": follow_up_source,
        },
    )
