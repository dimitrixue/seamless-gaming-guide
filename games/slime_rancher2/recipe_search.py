"""Query the public recipe table and compare it to local telemetry, never sending a frame."""
import asyncio
import re

import aiohttp
from bs4 import BeautifulSoup

from core.freshness import is_frame_fresh
from core.guide_agent import GuideAnswer
from core.models import HudHint
from games.slime_rancher2.guide import catalog_entry, item_key, search


def parse_recipe(page, heading, names):
    soup = BeautifulSoup(page, "html.parser")
    for table in soup.select("table.wikitable"):
        title = table.find_previous(["h2", "h3"])
        if not title or title.get_text(strip=True) != heading:
            continue
        values = {}
        for row in table.select("tr"):
            cells = row.find_all("td")
            if not cells:
                continue
            if len(cells) != 2:
                return None
            name, count = (cell.get_text(" ", strip=True) for cell in cells)
            if name in values or not re.fullmatch(r"[1-9][0-9]{0,5}", count):
                return None
            values[name] = int(count)
        if set(values) == set(names):
            return values
    return None


def inventory_note(frame, entry, amounts):
    if (not frame or not is_frame_fresh(frame, 3) or (frame.meta and
            (frame.meta.error or (frame.meta.source_age_sec or 0) > 3))):
        return ""
    slots = (frame.extensions or {}).get("vacpack_slots")
    parts = []
    if slots is not None:
        items = search(entry["name"], "recipe", "approach", slots, entry["id"])[0]["materials"]
        parts.append("随身（不含精炼厂）  " + "  ·  ".join(
            f"{item['name']} {item['in_vacpack']}/{amounts[material['wiki_name']]}"
            for item, material in zip(items, entry["materials"]) if item['kind'] == 'resource'))
    if frame.economy and frame.capabilities.economy:
        balance = (frame.economy.currencies or {}).get("newbucks")
        if balance is not None:
            gap = amounts['Newbucks'] - int(balance)
            parts.append("新币已足够" if gap <= 0 else f"还差 {gap} 新币")
    return "\n".join(parts)


async def lookup(request, session_id, frame, client):
    entry = catalog_entry("jetpack")
    q = item_key(request.question)
    def answer(body, spoken, status, source=None, title="初级喷气背包 · 制作", *, level=None):
        level = level or request.hint_level
        return GuideAnswer(game_id=request.game_id, session_id=session_id, hint_level=level,
                           hud_hint=HudHint(game_id=request.game_id, hint_level=level,
                                            title=title, body=body, source_ref=source, ttl_sec=24),
                           llm_metrics={"source": "guide_search" if source else "local_advisory", "search_status": status},
                           context_summary={"spoken_text": spoken}, fallback_used=status == "offline")

    aliases = [item_key(name) for name in (entry["name"], *entry["aliases"])]
    if not any(alias in q for alias in aliases):
        if request.voice and re.fullmatch(r"[嗯啊呃]*(?:背包|被包)需要(?:哪些|那些|什么)(?:材料|原料)", q):
            text = "我没听清装备的全名。请按住语音键再说一次。"
            return answer(text, text, "clarify", title="确认装备")
        return None
    explicit = request.web_search or any(w in q for w in ("联网", "搜一下", "搜索", "查一下"))
    wants_list = any(w in q for w in ("材料", "原料", "配方", "要什么", "花费", "多少钱", "多少个", "缺什么"))
    wants_recipe = any(w in q for w in ("制作", "怎么做", "合成", "想做"))
    if any(w in q for w in ("怎么飞", "如何飞", "怎么用", "怎么操作", "续航")) and not wants_list:
        return None
    if not (explicit or wants_list or (request.voice and (wants_recipe or q in aliases))):
        return None
    if any(w in q for w in ("只给方向", "只给提示", "不要剧透", "别剧透")) or (
        request.hint_level == "direction" and not wants_list
    ):
        text = entry["hints"]["direction"]
        return answer(text, text, "direction", title="喷气背包 · 提示", level="direction")
    if any(w in q for w in ("二级", "二阶", "二代", "2级", "背包2", "背包ii", "jetpackii", "jetpack2", "背包升级", "升级喷气背包", "驱动器")):
        text = "升级和初次制作的配方不同。请在温室地下制造机选中喷气背包二级，核对升级材料。"
        return answer(text, text, "upgrade", title="喷气背包 · 升级")
    url = entry["sources"][0]["url"]
    local = {m["wiki_name"]: m["required"] for m in entry["materials"]}
    amounts = None
    offline = any(w in q for w in ("离线", "不要联网", "不联网", "只查本地"))
    if not offline:
        try:
            page, cached = await asyncio.wait_for(client.wiki_page(request.game_id, url), timeout=2.5)
            if page:
                amounts = parse_recipe(page, entry["english_name"], local)
                if not amounts:
                    client.discard_wiki_page(request.game_id, url)
        except (TimeoutError, aiohttp.ClientError, OSError, ValueError):
            pass
    if amounts:
        status = "cached" if cached else "live"
        label = "Wiki 缓存 · 5 分钟内" if cached else "Wiki 在线核对"
        source = url
    else:
        amounts, source = local, None
        status = "local" if offline else "offline"
        label = "本地参考 · 以制造机为准" if offline else "联网未核实 · 本地参考，以制造机为准"
    plort, ore, price = (amounts[k] for k in ("Phosphor Plort", "Radiant Ore", "Newbucks"))
    line = f"荧光史莱姆结晶 ×{plort}  ·  辐光矿 ×{ore}  ·  {price} 新币"
    action = "先把结晶和矿石存入精炼厂，再到温室地下的制造机制作。"
    extra = inventory_note(frame, entry, amounts) if frame and frame.game_id == request.game_id else ""
    tip = ""
    if extra and frame.region and frame.region.zone_id == "ember-valley":
        tip = "在灰烬山谷，装好资源采集器后，沿岩壁找发光的辐光矿。"
    body = "\n".join(filter(None, (label, line, extra, tip, action)))
    spoken = ("按本地参考配方，" if not source else "") + f"初级喷气背包需要{plort}个荧光史莱姆结晶、{ore}块辐光矿和{price}新币。"
    return answer(body, spoken + (tip or action), status, source)
