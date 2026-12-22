import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from core.guide_search import GuideSource, SearchResult, _terms, parse_steam_guides
from core.guide_agent import LlmGuideAgent
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.server import create_app


class GuideSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_cache_expiry_and_spoiler_isolation(self):
        from aiohttp import web
        from core.guide_search import GuideSearchClient, search_game_guides
        import asyncio
        calls = []
        async def page(request):
            calls.append(request.query["searchText"])
            return web.Response(text=(
                '<a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=5">'
                '<div class="workshopItemTitle">Sample spoilers</div></a>'))
        app = web.Application()
        app.router.add_get("/app/1/guides/", page)
        lookup = GuideSearchClient()
        async with TestServer(app) as server:
            with patch("core.guide_search.STEAM", str(server.make_url("")).rstrip("/")), patch(
                "core.guide_search.search_config", return_value={"steam_app_id": 1}
            ):
                async def ask(game, level="approach"):
                    return await search_game_guides(None, game, "Sample", explicit=True, level=level, client=lookup)
                try:
                    detailed, safe = await asyncio.gather(ask("a", "walkthrough"), ask("a"))
                    self.assertEqual(detailed.status, "ok")
                    self.assertEqual(safe.status, "empty")
                    self.assertEqual(len(calls), 1)
                    session = lookup.session
                    await ask("b")
                    self.assertEqual(len(calls), 2)
                    self.assertIs(session, lookup.session)
                    key = ("a", "sample")
                    lookup.pages[key] = (0, lookup.pages[key][1])
                    await ask("a")
                    self.assertEqual(len(calls), 3)
                finally:
                    await lookup.close()
                self.assertTrue(session.closed)

    def test_filters_default_spoilers_and_prefers_current_guides(self):
        page = """
        <a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=1&searchtext=Silky+Sand">
          <div class="workshopItemTitle">Deposits (Before v0.4.0)</div></a>
        <a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=2&searchtext=Silky+Sand">
          <div class="workshopItemTitle">Silky Sand locations</div><div class="workshopItemShortDesc">Coastal resources.</div></a>
        <a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=3">
          <div class="workshopItemTitle">Unrelated default guide</div></a>
        <a class="workshopItemCollection" href="https://steamcommunity.com/sharedfiles/filedetails/?id=4&searchtext=Silky+Sand">
          <div class="workshopItemTitle">Silky Sand spoilers</div></a>
        """
        hits = parse_steam_guides(page, "Silky Sand", allow_index_match=True)
        strict_hits = parse_steam_guides(page, "Silky Sand")
        self.assertEqual([h.url.rsplit("=", 1)[1] for h in strict_hits], ["2"])
        self.assertFalse(parse_steam_guides(page, "Made up resource"))
        self.assertEqual([h.url.rsplit("=", 1)[1] for h in hits], ["2", "1"])
        self.assertEqual(hits[0].summary, "Coastal resources.")
        self.assertEqual(_terms("我是刚存过档，丝滑沙在哪里", {"丝滑沙": "Silky Sand"}), "Silky Sand")
        self.assertEqual(_terms("我在什么位置", {}), "")

    async def test_explicit_search_works_without_frame_or_model(self):
        source = GuideSource("测试攻略", "测试摘要", "https://steamcommunity.com/sharedfiles/filedetails/?id=2")
        lookup = AsyncMock(return_value=SearchResult("ok", (source,)))
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        app = create_app(guide_agent=agent)
        async with TestClient(TestServer(app)) as client:
            with patch("core.guide_search.search_game_guides", lookup):
                res = await client.post("/api/v1/guide/ask", json={
                    "game_id": "slime_rancher2", "question": "丝滑沙在哪", "screen_mode": "never",
                    "web_search": True, "hint_level": "approach",
                })
                self.assertEqual(res.status, 200)
                hint = (await res.json())["hud_hint"]
                self.assertIn("测试摘要", hint["body"])
                self.assertEqual(hint["source_ref"], source.url)
                self.assertTrue(lookup.call_args.kwargs["explicit"])
                self.assertEqual(lookup.call_args.args[-1], "丝滑沙在哪")

    async def test_default_navigation_waits_for_game_without_searching(self):
        async with TestClient(TestServer(create_app())) as client:
            res = await client.post("/api/v1/guide/progressive", json={"game_id":"slime_rancher2"})
            result = await res.json()
            self.assertEqual(result["llm_metrics"]["source"], "navigation_status")
            self.assertEqual(result["tiers"]["direction"]["hud_hint"]["title"], "等待游戏数据")


    async def test_web_voice_lookup_without_live_telemetry(self):
        from core.interfaces import GuideRequest
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        url = "https://steamcommunity.com/sharedfiles/filedetails/?id=2"
        lookup = AsyncMock(return_value=SearchResult("ok", (GuideSource("Guide title", "Guide summary.", url),)))
        with patch("core.guide_search.search_game_guides", lookup):
            request = GuideRequest("slime_rancher2", "联网查一下丝滑沙", voice=True)
            events = [event async for event in agent.ask_voice_stream(request, None)]
        self.assertIn("已显示在浮窗", events[0]["text_delta"])
        self.assertEqual(events[-1]["complete"]["source_ref"], url)
        self.assertIn("Guide summary.", events[-1]["complete"]["display_text"])

    async def test_f8_with_no_model_explains_requirement_without_capture(self):
        from core.interfaces import GuideRequest
        agent = LlmGuideAgent(FileKnowledgeEngine(), OpenAICompatibleLlmClient(LlmConfig()), None)
        result = await agent.ask(GuideRequest("slime_rancher2", "分析当前游戏画面", screen_mode="always"), None)
        self.assertIn("看图需要配置", result.hud_hint.body)
        self.assertFalse(result.used_screen)
