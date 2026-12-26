"""Lookup published, game-scoped guide summaries without sending telemetry."""
from collections import OrderedDict
from dataclasses import dataclass
import asyncio
import time
import re
from urllib.parse import urlsplit, parse_qs

import aiohttp
from bs4 import BeautifulSoup

from core.adapter_base import discover_manifests
from core.http_client import client_session

STEAM = "https://steamcommunity.com"
_LIMIT = 1_000_000
_SPOILER = re.compile(r"\bspoilers?\b|剧透|劇透|全成就|100\s*%", re.I)


@dataclass(frozen=True)
class GuideSource:
    title: str
    summary: str
    url: str


@dataclass(frozen=True)
class SearchResult:
    status: str
    sources: tuple[GuideSource, ...] = ()

    def message(self, level: str) -> str:
        if self.status == "unavailable":
            return "攻略网站暂时无法访问，请稍后重试。"
        if not self.sources:
            return "没有搜到相关攻略。试试物品、区域或机关的完整名称。"
        if level == "direction":
            return "已找到相关社区攻略。选择方法或步骤可查看摘要。"
        first = self.sources[0]
        brief = f"Steam 社区 · {first.title}\n{first.summary}" if first.summary else f"Steam 社区 · {first.title}"
        if not re.search(r"[\u3400-\u9fff]", first.summary or first.title):
            brief += "\n此条为外文攻略，浮窗显示原文。"
        if len(self.sources) > 1:
            brief += "\n另有相关攻略：" + self.sources[1].title
        return brief


def search_config(games_dir, game_id):
    manifest = (discover_manifests(games_dir).get(game_id) or {}).get("manifest") or {}
    config = manifest.get("guide_search")
    return config if isinstance(config, dict) else {}


def _terms(question, aliases):
    cleaned = re.sub(r"https?://\S+", "", question).strip()
    if re.search(r"(?:我在|我站在|我坐标|我的背包|我的存档|我现在在)", cleaned) and not any(
        alias.casefold() in cleaned.casefold() for alias in aliases
    ):
        return ""
    for alias in sorted(aliases, key=len, reverse=True):
        if alias.casefold() in cleaned.casefold():
            return aliases[alias]
    # Chinese speech recognition can split letters and punctuation around the item name.
    cleaned = re.sub(r"^(?:帮我|请|联网|搜一下|搜索|查一下|找一下|我想知道|请问)+", "", cleaned)
    cleaned = re.sub(r"(?:在哪里|在哪|怎么获得|怎么找|怎么做|怎么开|如何获得|攻略|位置)[？?。!！ ]*$", "", cleaned)
    cleaned = cleaned.strip("，。！？ ?")
    if len(cleaned) < 2 or cleaned in {"我", "这", "刚才", "这个", "现在", "我现在该干嘛", "下一步", "下一步去哪", "眼前这扇门", "这扇门", "这个机关"}:
        return ""
    return cleaned[:80].strip()


def parse_steam_guides(page, term, *, allow_spoilers=False, allow_index_match=False):
    results: list[tuple[int, GuideSource]] = []
    seen = set()
    soup = BeautifulSoup(page, "html.parser")
    for node in soup.select("a.workshopItemCollection"):
        url = urlsplit(node.get("href", ""))
        ident = parse_qs(url.query).get("id", [""])[0]
        matched = parse_qs(url.query).get("searchtext", [""])[0]
        if (url.scheme != "https" or url.netloc != "steamcommunity.com"
                or url.path != "/sharedfiles/filedetails/" or not re.fullmatch(r"[0-9]{1,24}", ident)
                or ident in seen):
            continue
        title_node = node.select_one(".workshopItemTitle")
        title = title_node.get_text(" ", strip=True) if title_node else ""
        full = node.get_text(" ", strip=True)
        exact = term.casefold() in full.casefold()
        if not title or (not allow_spoilers and _SPOILER.search(full)):
            continue
        # Steam appends searchtext to actual search hits. A known term in the card
        # also qualifies; this rejects the unrelated default browse page.
        if not exact and (not allow_index_match or matched.casefold() != term.casefold()):
            continue
        desc = node.select_one(".workshopItemShortDesc, .workshopItemDescription, .workshopItemDesc")
        summary = desc.get_text(" ", strip=True) if desc else ""
        seen.add(ident)
        # Prefer cards whose visible text directly names the search term, and
        # demote guides explicitly written before an old patch.
        rank = (4 if exact else 0) + (2 if term.casefold() in title.casefold() else 0)
        if re.search(r"\bbefore v|\bver 0\.", title, re.I):
            rank -= 2
        if not exact and not re.search(
            r"resourc|deposit|material|location|unlock|资源|地图|位置", title, re.I
        ):
            continue
        results.append((rank, GuideSource(title[:110], summary[:240], f"{STEAM}/sharedfiles/filedetails/?id={ident}")))
    return tuple(source for _, source in sorted(results, key=lambda pair: -pair[0])[:4])


class GuideSearchClient:
    """One lazy HTTP session per gateway. Cache pages, never tier-specific results."""
    def __init__(self):
        self.session = None
        self.pages = OrderedDict()
        self.lock = asyncio.Lock()

    async def close(self):
        if self.session is not None:
            await self.session.close()
            self.session = None
        self.pages.clear()

    async def page(self, game_id, app_id, term):
        key = (game_id, term.casefold())
        data, _ = await self._fetch(
            key,
            f"{STEAM}/app/{app_id}/guides/",
            {"browsefilter": "trend", "searchText": term},
        )
        return data

    async def wiki_page(self, game_id, url):
        """Fetch a fixed, catalog-owned page. Never interpolate player input."""
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not re.fullmatch(r"[a-z0-9-]+[.]wiki[.]gg", parsed.netloc)
            or not parsed.path.startswith("/wiki/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Unsupported reference page")
        return await self._fetch((game_id, "wiki", url), url, None)

    async def _fetch(self, key, url, params):
        async with self.lock:
            cached = self.pages.get(key)
            if cached and cached[0] > time.monotonic():
                return cached[1], True
            if self.session is None or self.session.closed:
                self.session = client_session(
                    timeout=aiohttp.ClientTimeout(total=6), trust_env=True,
                    cookie_jar=aiohttp.DummyCookieJar())
            async with self.session.get(url, params=params, allow_redirects=False) as response:
                if response.status != 200:
                    return None, False
                data = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk)
                    if len(data) > _LIMIT:
                        return None, False
            page = bytes(data)
            self.pages[key] = (time.monotonic() + 300, page)
            self.pages.move_to_end(key)
            if len(self.pages) > 24:
                self.pages.popitem(last=False)
            return page, False

    def discard_wiki_page(self, game_id, url):
        self.pages.pop((game_id, "wiki", url), None)


async def search_game_guides(games_dir, game_id, question, *, level="approach", explicit=False, client=None):
    config = search_config(games_dir, game_id)
    app_id = config.get("steam_app_id")
    if type(app_id) is not int or app_id <= 0:
        return SearchResult("disabled")
    aliases = config.get("aliases", {})
    known_term = any(alias.casefold() in question.casefold() for alias in aliases)
    if not explicit and not known_term and not any(word in question.casefold() for word in (
        "搜索", "查一下", "联网", "攻略", "哪里", "在哪", "怎么", "如何", "材料", "where", "how",
    )):
        return SearchResult("skipped")
    term = _terms(question, aliases)
    if not term:
        return SearchResult("skipped")
    # The remote site only receives the search term. No location, inventory,
    # correction, session ID, or image is added.
    lookup = client or GuideSearchClient()
    try:
        data = await lookup.page(game_id, app_id, term)
        if data is None:
            return SearchResult("unavailable")
    except (aiohttp.ClientError, TimeoutError, OSError):
        return SearchResult("unavailable")
    finally:
        if client is None:
            await lookup.close()
    allow_spoilers = level == "walkthrough" and "剧透" not in question
    indexed_resources = {str(value).casefold() for value in config.get("indexed_resource_terms", [])}
    hits = parse_steam_guides(bytes(data), term, allow_spoilers=allow_spoilers,
                             allow_index_match=term.casefold() in indexed_resources)
    return SearchResult("ok" if hits else "empty", hits)
