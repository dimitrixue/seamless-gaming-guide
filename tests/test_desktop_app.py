import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import AioHTTPTestCase, TestClient
from core.http_client import http_connector

from core import llm_client as llm
from core.adapter_base import discover_manifests
from core.companion_config import CompanionConfig, recent_feedback
from core.guide_agent import FileKnowledgeEngine, GuideRequest, LlmGuideAgent
from core.process_watch import running_games
from core.server import create_app
from core.voice import VoiceSettings
from core.wiki import (
    ask_wiki,
    fallback_followup,
    library,
    lookup,
    parse_answer_and_followup,
)

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication
from core.hud_overlay import HudAppController, Win32HotkeyManager
from core.launcher import URL
from examples.demo_four_games_switch import frames


class DesktopApiTests(AioHTTPTestCase):
    async def get_client(self, server):
        return TestClient(server, connector=http_connector())

    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / ".env").write_text(
            "DEEPSEEK_API_KEY=\nDEEPSEEK_BASE_URL=https://example.invalid\n",
            encoding="utf-8",
        )
        self._patches = [
            patch("core.companion_config.CONFIG", self.root / "companion.json"),
            patch("core.companion_config.RUNTIME", self.root),
            patch("core.voice.SETTINGS", self.root / "voice.json"),
            patch.object(llm, "REPO_ROOT", self.root),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        return create_app(discovery_dir=None)

    async def tearDownAsync(self):
        self._tmp.cleanup()
        await super().tearDownAsync()

    async def test_settings_never_reuse_credentials_across_endpoints(self):
        llm.save_llm_config(
            llm.LlmConfig(api_key="fixture-only", base_url="https://one.invalid")
        )
        url = "/api/v1/desktop/llm"
        with patch(
            "core.desktop_api.test_connection", return_value=(True, 4, "ok")
        ) as probe:
            changed = {"base_url": "https://two.invalid", "api_key": "__KEEP__"}
            for route in (url, url + "/test"):
                self.assertEqual(
                    (await self.client.post(route, json=changed)).status, 400
                )
            probe.assert_not_called()
            self.assertEqual(
                (await self.client.post(url + "/test", json={"model": "m"})).status, 200
            )
            self.assertEqual(probe.call_args.args[0].api_key, "fixture-only")
            local = {"base_url": "http://localhost:11434/v1", "api_key": "__KEEP__"}
            self.assertEqual((await self.client.post(url, json=local)).status, 200)
            self.assertIsNone(llm.load_llm_config().api_key)
            self.assertNotIn("fixture-only", (self.root / ".env").read_text())

    async def test_desktop_boundary_and_bad_requests(self):
        prefix = "/api/v1/desktop/"
        for path in ("feedback", "speak", "llm/test", "command"):
            self.assertEqual(
                (await self.client.post(prefix + path, json=[])).status, 400
            )
        resp = await self.client.post(
            prefix + "companion",
            json={"partner_name": "其他"},
            headers={"Origin": "https://unrelated.invalid"},
        )
        self.assertEqual(resp.status, 403)
        self.assertEqual(CompanionConfig.load().partner_name, "小引")
        self.assertEqual(
            (await self.client.post(prefix + "command", data="{}")).status, 415
        )
        self.assertEqual(
            (
                await self.client.post(
                    prefix + "command",
                    json={
                        "action": "open_external",
                        "url": "https://unrelated.invalid",
                    },
                )
            ).status,
            400,
        )

    async def test_live_monitor_and_spoiler_ceiling(self):
        data = next(f for f in frames() if f["game_id"] == "re4_remake")
        data["source"]["adapter"] = "test_live"
        data["vitals"]["health"] = 0
        data["region"]["chapter"] = 1
        data["region"]["zone_name"] = "监控区"
        data["pose"]["position"]["x"] = 12.5
        self.assertEqual(
            (await self.client.post("/api/v1/telemetry", json=data)).status, 200
        )
        status = await (await self.client.get("/api/v1/desktop/status")).json()
        game = next(g for g in status["games"] if g["game_id"] == data["game_id"])
        self.assertEqual(game["progress"]["zone_name"], "监控区")
        self.assertEqual(game["telemetry_summary"]["hp"], 0)
        self.assertEqual(game["telemetry_summary"]["position"]["x"], 12.5)
        req = {
            "source": "desktop_wiki",
            "game_id": data["game_id"],
            "chapter": 5,
            "question": "猎人小屋",
            "local_only": True,
        }
        result = await (await self.client.post("/api/v1/guide/ask", json=req)).json()
        self.assertEqual(result["context_summary"]["chapter"], 1)

    async def test_local_probe_then_reload_without_restart(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        captured = []

        async def reply(req):
            captured.append(
                (req.headers.get("Authorization"), (await req.json())["model"])
            )
            return web.json_response({"choices": [{"message": {"content": "ok"}}]})

        service = web.Application()
        service.router.add_post("/v1/chat/completions", reply)
        with (self.root / ".env").open("a", encoding="utf8") as out:
            out.write("OTHER=keep\n")
        async with TestServer(service) as server:
            cfg = {
                "base_url": str(server.make_url("/v1")),
                "model": "local-demo",
                "reasoning_effort": "off",
            }
            url = "/api/v1/desktop/llm"
            test = await self.client.post(url + "/test", json=cfg)
            self.assertTrue((await test.json())["ok"])
            self.assertFalse(llm.load_llm_config().api_key)
            self.assertEqual(llm.load_llm_config().base_url, "https://example.invalid")
            saved = await self.client.post(url, json=cfg)
            self.assertTrue((await saved.json())["llm"]["is_configured"])
            self.assertIn("OTHER=keep", (self.root / ".env").read_text())
            self.assertIsNone(llm.load_llm_config().reasoning_effort)
            answer = await self.client.post(
                "/api/v1/guide/ask",
                json={
                    "game_id": "re4_remake",
                    "question": "猎人小屋",
                    "source": "desktop_wiki",
                    "chapter": 1,
                },
            )
            self.assertEqual((await answer.json())["hud_hint"]["body"], "ok")
            self.assertEqual(captured, [(None, "local-demo")] * 2)

    async def test_worker_ack_and_replay_status(self):
        prefix = "/api/v1/desktop/"
        cmd = {"action": "set_capture", "value": True}
        self.assertEqual(
            (await self.client.post(prefix + "command", json=cmd)).status, 503
        )
        await self.client.post(prefix + "hud-state", json={"include_in_capture": False})
        response = await self.client.post(prefix + "command", json=cmd)
        self.assertFalse((await response.json())["hud"]["include_in_capture"])
        await self.client.post(prefix + "hud-state", json={"include_in_capture": True})
        frame = next(frames())
        await self.client.post("/api/v1/telemetry", json=frame)
        status = await (await self.client.get(prefix + "status")).json()
        self.assertTrue(status["hud"]["include_in_capture"])
        game = next(g for g in status["games"] if g["game_id"] == frame["game_id"])
        self.assertFalse(game["connected"])
        self.assertEqual(game["hz"], 0)

    async def test_app_shell_and_bootstrap(self):
        resp = await self.client.get("/app")
        self.assertEqual(resp.status, 200)
        html = await resp.text()
        self.assertIn("引路人", html)
        self.assertIn("/app/styles.css", html)

        boot = await self.client.get("/api/v1/desktop/bootstrap")
        self.assertEqual(boot.status, 200)
        data = await boot.json()
        self.assertEqual(len(data["games"]), 4)
        self.assertEqual(len(data["personas"]), 4)
        self.assertEqual(len(data["community"]), 6)
        self.assertTrue(data["has_mascot"])
        for g in data["games"]:
            self.assertTrue(g["cover_url"])

    async def test_companion_voice_feedback_and_wiki_offline(self):
        resp = await self.client.post(
            "/api/v1/desktop/companion",
            json={
                "onboarding_completed": True,
                "partner_name": "战友",
                "persona_id": "tactical_coach",
                "custom_persona_prompt": "用一句话鼓励我",
                "spoiler_mode": "strict",
            },
        )
        self.assertEqual(resp.status, 200)
        cfg = CompanionConfig.load()
        self.assertTrue(cfg.onboarding_completed)
        self.assertEqual(cfg.partner_name, "战友")
        self.assertEqual(cfg.persona_id, "tactical_coach")

        # Verify persona actually injects into guide_agent prompts (text & voice)
        agent = LlmGuideAgent(
            FileKnowledgeEngine(), llm.OpenAICompatibleLlmClient(llm.LlmConfig()), None
        )
        for voice_mode in (True, False):
            req = GuideRequest("re4_remake", "去哪", voice=voice_mode)
            msgs = agent._prompt_messages(
                req, "test", None, {}, None, None, "never", None
            )
            self.assertIn("战友", msgs[0]["content"])
            self.assertIn("用一句话鼓励我", msgs[0]["content"])

        vresp = await self.client.post(
            "/api/v1/desktop/voice",
            json={"voice_id": "local", "duck_percent": 25, "reminders": True},
        )
        self.assertEqual(vresp.status, 200)
        self.assertEqual(VoiceSettings.load().voice_id, "local")
        self.assertEqual(VoiceSettings.load().duck_percent, 25)

        fb = await self.client.post(
            "/api/v1/desktop/feedback",
            json={
                "category": "功能建议",
                "game_id": "re4_remake",
                "content": "测试反馈",
            },
        )
        self.assertEqual(fb.status, 200)
        self.assertEqual(recent_feedback()[0]["content"], "测试反馈")

        # Offline spoiler-gated desktop wiki query + FIFO follow-up refill
        initial_chips = [
            "村庄广场电锯人怎么打最稳？",
            "第一章有哪些容易漏掉的珍宝？",
            "猎人小屋的钥匙怎么用？",
        ]
        wresp = await self.client.post(
            "/api/v1/guide/ask",
            json={
                "game_id": "re4_remake",
                "question": "猎人小屋的钥匙怎么用？",
                "hint_level": "approach",
                "source": "desktop_wiki",
                "chapter": 1,
                "local_only": True,
                "exclude_questions": initial_chips,
            },
        )
        self.assertEqual(wresp.status, 200)
        wdata = await wresp.json()
        self.assertEqual(wdata["llm_metrics"]["source"], "local")
        self.assertTrue(wdata["hud_hint"]["body"])
        fu = wdata["context_summary"].get("follow_up_question", "")
        self.assertTrue(fu.endswith("？"))
        self.assertNotIn(fu, initial_chips)
        self.assertEqual(wdata["context_summary"].get("follow_up_source"), "local")

        # Verify AI delimiter parsing and deduplication fallback
        ans, next_q = parse_answer_and_followup(
            "先把窗户封好，拿到霰弹枪后再绕屋顶。\n<<<NEXT>>>\n  1. 「电锯人掉了什么奖励?」 "
        )
        self.assertEqual(ans, "先把窗户封好，拿到霰弹枪后再绕屋顶。")
        self.assertEqual(next_q, "电锯人掉了什么奖励？")
        # Spoiler-gated fallback pool respects dedup and never returns empty
        fb_q = fallback_followup(
            Path("games/re4_remake"),
            chapter=1,
            spoiler_free=True,
            exclude_questions=initial_chips + [fu],
            current_question=fu,
        )
        self.assertTrue(fb_q.endswith("？"))
        self.assertNotIn(fb_q, initial_chips + [fu])
        # Verify all 4 games yield valid non-empty initial & fallback follow-ups
        for gid in ("re4_remake", "gta5", "slime_rancher2", "bannerlord2"):
            q_next = fallback_followup(
                Path("games") / gid, chapter=1, spoiler_free=True
            )
            self.assertTrue(q_next.endswith("？"))

        # Verify AI single-call <<<NEXT>>> extraction and duplicate-suppression fallback
        class _FakeClient:
            is_configured = True

            def __init__(self, reply_text: str):
                self._reply_text = reply_text

            async def chat(self, _messages, fast=True):
                return llm.LlmResponse(
                    content=self._reply_text, model="mock", latency_ms=42
                )

        class _FakeAgent:
            def __init__(self, reply_text: str):
                self.llm_client = _FakeClient(reply_text)

        req_ai = GuideRequest(
            "re4_remake", "村庄广场电锯人怎么打最稳？", hint_level="approach"
        )
        res_ai = await ask_wiki(
            _FakeAgent(
                "先拿二楼霰弹枪再封窗周旋。\n<<<NEXT>>>\n电锯人打完会掉什么宝物？"
            ),
            req_ai,
            Path("games/re4_remake"),
            chapter=1,
            spoiler_free=True,
            exclude_questions=initial_chips,
        )
        self.assertEqual(res_ai.hud_hint.body, "先拿二楼霰弹枪再封窗周旋。")
        self.assertEqual(
            res_ai.context_summary["follow_up_question"], "电锯人打完会掉什么宝物？"
        )
        self.assertEqual(res_ai.context_summary["follow_up_source"], "ai")

        # If AI suggests a duplicate already in the queue, fall back to a fresh local question
        res_dup = await ask_wiki(
            _FakeAgent(
                "先拿二楼霰弹枪再封窗周旋。\n<<<NEXT>>>\n猎人小屋的钥匙怎么用？"
            ),
            req_ai,
            Path("games/re4_remake"),
            chapter=1,
            spoiler_free=True,
            exclude_questions=initial_chips,
        )
        self.assertEqual(res_dup.context_summary["follow_up_source"], "local")
        self.assertNotIn(res_dup.context_summary["follow_up_question"], initial_chips)

        # Even when local cards don't match & spoiler_free=True, configured AI still answers safely
        req_miss = GuideRequest(
            "slime_rancher2", "这片区域有哪些容易错过的隐藏收集品？", hint_level="approach"
        )
        res_miss = await ask_wiki(
            _FakeAgent(
                "多抬头看悬崖边和洞穴夹层，顺着喷泉跳台常能摸到藏宝球。\n<<<NEXT>>>\n喷气背包能量不够怎么省着用？"
            ),
            req_miss,
            Path("games/slime_rancher2"),
            chapter=1,
            spoiler_free=True,
            exclude_questions=[],
        )
        self.assertEqual(res_miss.llm_metrics["source"], "ai")
        self.assertIn("藏宝球", res_miss.hud_hint.body)
        self.assertEqual(
            res_miss.context_summary["follow_up_question"],
            "喷气背包能量不够怎么省着用？",
        )

        # HUD command + self-check
        cmd = await self.client.post(
            "/api/v1/desktop/command",
            json={"action": "select_game", "game_id": "gta5", "preview": True},
        )
        self.assertEqual(cmd.status, 200)
        self.assertEqual((await cmd.json())["hud"]["active_game_id"], "gta5")

        chk = await self.client.post("/api/v1/desktop/self-check", json={})
        self.assertEqual(chk.status, 200)
        self.assertTrue((await chk.json())["ok"])

    async def test_p0_03_gta5_collection_progress_states_and_isolation(self):
        from core.models import TelemetryFrame

        async def push_gta(chapter, ids, status, *, adapter_name="live_gta5"):
            frame = {
                "schema_version": "1.0",
                "game_id": "gta5",
                "timestamp": "2026-12-26T12:00:00Z",
                "source": {"adapter": adapter_name, "transport": "http_push", "engine": "RAGE"},
                "session": {"mode": "freeroam"},
                "region": {"zone_id": "DAVIS", "zone_name": "戴维斯", "chapter": chapter},
                "capabilities": {"region": True},
                "extensions": {
                    "collected_item_ids": ids,
                    "collection_status": status,
                },
            }
            resp = await self.client.post("/api/v1/telemetry", json=frame)
            self.assertEqual(resp.status, 200)

        async def get_gta_from(endpoint):
            data = await (await self.client.get(endpoint)).json()
            return next(g for g in data["games"] if g["game_id"] == "gta5"), data

        # Offline / no live frame yet
        g_off, _ = await get_gta_from("/api/v1/desktop/bootstrap")
        self.assertEqual(g_off["progress"]["collection"]["state"], "offline")
        self.assertNotIn("done", g_off["progress"]["collection"])

        # Replay frame must NOT report live collection progress
        await push_gta(1, ["letter_scrap_08"], "complete", adapter_name="demo_replay")
        g_rep, _ = await get_gta_from("/api/v1/desktop/status")
        self.assertEqual(g_rep["progress"]["collection"]["state"], "replay")
        self.assertTrue(g_rep["is_replay"])
        self.assertNotIn("done", g_rep["progress"]["collection"])

        # Stage 1 complete: dup letter_scrap_08, stunt_jump_01, future spaceship_part_01 (ch3), invalid ID -> 2/150
        await push_gta(1, ["letter_scrap_08", "letter_scrap_08", "stunt_jump_01", "spaceship_part_01", "bad_id"], "complete")
        for ep in ("/api/v1/desktop/bootstrap", "/api/v1/desktop/status"):
            g, _ = await get_gta_from(ep)
            coll = g["progress"]["collection"]
            self.assertEqual(coll["state"], "complete")
            self.assertEqual((coll["done"], coll["total"]), (2, 150))
            self.assertEqual((g["progress"]["collected"], g["progress"]["eligible"]), (2, 150))

        # Stage 6 complete with empty list -> 0/240 (real zero)
        await push_gta(6, [], "complete")
        g6, _ = await get_gta_from("/api/v1/desktop/status")
        self.assertEqual((g6["progress"]["collection"]["done"], g6["progress"]["collection"]["total"]), (0, 240))

        # Partial: unknown:under_bridge -> hides total, marks under_bridge done=None
        await push_gta(1, ["letter_scrap_08"], "unknown:under_bridge")
        gp, _ = await get_gta_from("/api/v1/desktop/status")
        cp = gp["progress"]["collection"]
        self.assertEqual(cp["state"], "partial")
        self.assertNotIn("done", cp)
        self.assertNotIn("total", cp)
        by_lbl = {grp["label"]: grp for grp in cp["groups"]}
        self.assertIsNone(by_lbl["穿桥"]["done"])
        self.assertEqual(by_lbl["信件"]["done"], 1)

        # Partial: unknown:packages,stunt_jump -> packages & stunt_jump done=None, under_bridge verified
        await push_gta(1, ["under_bridge_01"], "unknown:packages,stunt_jump")
        gp2, _ = await get_gta_from("/api/v1/desktop/status")
        cp2 = gp2["progress"]["collection"]
        self.assertEqual(cp2["state"], "partial")
        self.assertNotIn("total", cp2)
        by_lbl2 = {grp["label"]: grp for grp in cp2["groups"]}
        self.assertIsNone(by_lbl2["信件"]["done"])
        self.assertIsNone(by_lbl2["跳跃"]["done"])
        self.assertEqual(by_lbl2["穿桥"]["done"], 1)

        # Unknown failure group / waiting / missing chapter / non-list IDs -> state=unknown, no total
        for bad_ch, bad_ids, bad_status in (
            (1, ["letter_scrap_08"], "unknown:mystery_group"),
            (1, ["letter_scrap_08"], "waiting"),
            (None, ["letter_scrap_08"], "complete"),
            (1, None, "complete"),
        ):
            await push_gta(bad_ch, bad_ids, bad_status)
            gb, _ = await get_gta_from("/api/v1/desktop/status")
            self.assertEqual(gb["progress"]["collection"]["state"], "unknown")
            self.assertNotIn("done", gb["progress"]["collection"])

        # Other 3 games must NOT expose collection contract dict
        _, all_data = await get_gta_from("/api/v1/desktop/bootstrap")
        for other in all_data["games"]:
            if other["game_id"] != "gta5":
                self.assertNotIn("collection", other["progress"])

    async def test_p1_04_05_06_loader_flag_shortcuts_heartbeat_and_html_guards(self):
        from core.desktop_api import _extract_wiki_shortcuts

        # P1-05 shortcut sanitizer
        self.assertEqual(_extract_wiki_shortcuts({}), [])
        self.assertEqual(
            _extract_wiki_shortcuts({"wiki_shortcuts": [
                {"label": "好", "question": "问题1？"},
                {"label": "", "question": "丢弃"},
                "not_a_dict",
                {"label": "二", "question": "问题2？"},
                {"label": "三", "question": "问题3？"},
                {"label": "四", "question": "超过上限"},
            ]}),
            [
                {"label": "好", "question": "问题1？"},
                {"label": "二", "question": "问题2？"},
                {"label": "三", "question": "问题3？"},
            ],
        )

        # Bootstrap checks: has_loader_checks, wiki_shortcuts, disconnected HUD never reports ready
        boot = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        by_id = {g["game_id"]: g for g in boot["games"]}
        self.assertTrue(by_id["gta5"]["has_loader_checks"])
        self.assertEqual([s["label"] for s in by_id["gta5"]["wiki_shortcuts"]], ["收集导航", "股票时机", "消星技巧"])
        for other_id in ("re4_remake", "slime_rancher2", "bannerlord2"):
            self.assertFalse(by_id[other_id]["has_loader_checks"])
            self.assertEqual(by_id[other_id]["wiki_shortcuts"], [])
        self.assertFalse(boot["hud"]["hud_connected"])
        self.assertEqual(boot["hud"]["voice_state"], "offline")
        self.assertIsNone(boot["hud"]["voice_stage"])
        self.assertEqual(boot["hud"]["hotkey_status"], {})

        # Heartbeat whitelist + invalid voice_stage normalization
        resp = await self.client.post("/api/v1/desktop/hud-state", json={
            "active_game_id": "gta5",
            "voice_stage": "playing",
            "voice_state": "playing",
            "hotkey_status": {"toggle_collectibles": "raw_input", "progressive_guide": None},
            "hotkey_aliases": {"toggle_collectibles": "Alt+H"},
            "evil_injected": "drop_me",
        })
        self.assertEqual(resp.status, 200)
        st = await (await self.client.get("/api/v1/desktop/status")).json()
        self.assertTrue(st["hud"]["hud_connected"])
        self.assertEqual(st["hud"]["voice_stage"], "playing")
        self.assertEqual(st["hud"]["hotkey_status"]["toggle_collectibles"], "raw_input")
        self.assertEqual(st["hud"]["hotkey_aliases"]["toggle_collectibles"], "Alt+H")
        self.assertNotIn("evil_injected", st["hud"])

        await self.client.post("/api/v1/desktop/hud-state", json={"voice_stage": "bogus"})
        st2 = await (await self.client.get("/api/v1/desktop/status")).json()
        self.assertIsNone(st2["hud"]["voice_stage"])

        # P1-04 HTML structural guard: #mon-summary must live OUTSIDE #selfcheck-list
        html_text = await (await self.client.get("/app")).text()
        self.assertLess(html_text.index('id="mon-summary"'), html_text.index('id="selfcheck-list"'))
        self.assertNotIn("F1 语音陪玩", html_text)
        self.assertNotIn("F2 收起提示", html_text)
        # Ultimate fusion structural guards (B + C)
        for marker in ('id="home-live-status"', 'id="hud-preview-section"', 'id="btn-wiki-rotate"', 'id="diary-chapter-track"'):
            self.assertIn(marker, html_text)
        js_text = await (await self.client.get("/app/app.js")).text()
        for fn in ("function formatWeapon(", "function rotateWikiChips(", "function renderHudPreview(", "function renderLiveStatusStrip(", "function renderHotkeySpans("):
            self.assertIn(fn, js_text)
        # Guard against nested html`` templates that double-escape alias <kbd> tags.
        self.assertNotIn("${aliasSpec ? html`", js_text)
        self.assertIn('<kbd class="hk-alias">${aliasSpec}</kbd>', js_text)

    async def test_ultimate_fusion_hud_status_theme_preview_and_question_pool(self):
        from core.hud_overlay import ThemeSpec
        from core.hud_status import build_css_theme, normalize_chips, safe_css_color

        self.assertTrue(ThemeSpec({"overlay": {"flat_panel": True}}).snapshot_for_picker()["flat_panel"])
        self.assertFalse(ThemeSpec({}).snapshot_for_picker()["flat_panel"])

        self.assertIsNone(safe_css_color("javascript:alert(1)"))
        self.assertEqual(safe_css_color("#5EB85C"), "#5EB85C")
        chips = normalize_chips(
            [{"text": "2 星", "tone": "danger", "pulse": True, "meter": {"value": 2, "max": 5, "filled": "★", "empty": "☆"}}],
            dynamic_keys={"wanted", "michael"},
        )
        self.assertEqual(len(chips), 1)
        self.assertEqual(chips[0]["meter"]["value"], 2)
        css_theme = build_css_theme({"accent": "#5EB85C", "dynamic_accents": {"wanted": "#EF5350", "michael": "#5BA4E5"}}, {"accent_key": "wanted", "signal_key": "michael"})
        self.assertEqual(css_theme["accent"], "#EF5350")
        self.assertEqual(css_theme["signal"], "#5BA4E5")

        boot = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        by_id = {g["game_id"]: g for g in boot["games"]}
        gta = by_id["gta5"]
        self.assertEqual(len(gta["question_pool"]), 8)
        self.assertTrue(gta["theme_preview"]["flat_panel"])
        self.assertEqual(gta["theme_preview"]["left_rail_px"], 4)
        self.assertEqual(gta["theme_preview"]["top_accent_bar_px"], 0)
        self.assertEqual(gta["theme_preview"]["corner_radius_px"], 0)
        self.assertEqual(gta["theme_preview"]["selection_bg"], "#FFFFFF")
        self.assertEqual(gta["theme_preview"]["selection_fg"], "#101010")
        self.assertIsNone(gta["live_status"])
        # Other games stay untouched and non-flat
        for other_gid in ("re4_remake", "slime_rancher2", "bannerlord2"):
            tp = by_id[other_gid]["theme_preview"]
            self.assertFalse(tp["flat_panel"])
            self.assertEqual(tp["left_rail_px"], 0)
            self.assertIsNone(by_id[other_gid]["live_status"])


class HudAlwaysOnAndBridgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        for stub in (
            patch.object(Win32HotkeyManager, "reload", return_value={}),
            patch.object(HudAppController, "_setup_tray"),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.c = HudAppController(self.app, URL, auto_switch=True, always_on=True)
        self.addCleanup(self.c.shutdown)

    def test_select_game_and_always_on_standby(self):
        catalog = discover_manifests()
        self.assertEqual(len(catalog), 4)
        for gid, info in catalog.items():
            self.c.select_game(gid, preview=True)
            self.assertEqual(self.c.hud._theme.theme_id, info["ui_theme"]["theme_id"])
            self.assertTrue(self.c.hud.isVisible() and self.c.hud.standby)
        self.c._handle_hotkey_action("progressive_guide")
        self.assertFalse(self.c.hud.standby)
        self.c._handle_hotkey_action("fade_hint")
        QTest.qWait(480)
        self.assertTrue(self.c.hud.isVisible() and self.c.hud.standby)
        self.c.set_always_on(False)
        self.assertFalse(self.c.hud.isVisible())

    def test_capture_and_voice_switches(self):
        with patch("core.hud_overlay._set_win32_clickthrough") as affinity:
            for enabled in (True, False):
                self.c.set_capture(enabled)
                for panel in (self.c.hud, self.c.collectibles_hud):
                    self.assertEqual(panel.include_in_capture, enabled)
                    affinity.assert_any_call(int(panel.winId()), enabled)
        self.c.set_voice_enabled(False)
        self.assertIn("voice_assistant", self.c.hotkey_mgr.disabled_actions)
        self.c.set_voice_enabled(True)
        self.assertNotIn("voice_assistant", self.c.hotkey_mgr.disabled_actions)

    def test_process_watch_and_wiki_lookup(self):
        catalog = discover_manifests()
        found = running_games(catalog, names={"re4.exe"})
        self.assertEqual(found, {"re4_remake"})
        cards, pois, chapters, _ = library(Path("games/re4_remake"))
        self.assertGreater(len(cards), 100)
        self.assertIn(1, chapters)
        hits = lookup(Path("games/re4_remake"), "猎人小屋的钥匙怎么用？", "approach", 1)
        self.assertTrue(hits)
        data = next(frames())
        data["source"]["adapter"] = "test_live"
        self.c._on_telemetry(data)
        self.assertFalse(self.c._manual_preview)


if __name__ == "__main__":
    unittest.main()
