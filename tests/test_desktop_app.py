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
            patch("core.voice_tts.REPO_ROOT", self.root),
            patch("core.adapter_base.USER_PLUGINS_DIR", self.root / "plugins"),
            patch("core.plugin_packs.USER_PLUGINS_DIR", self.root / "plugins"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)
        return create_app(discovery_dir=None)

    async def tearDownAsync(self):
        self._tmp.cleanup()
        await super().tearDownAsync()

    async def test_body_limits_preserve_http_413(self):
        from io import BytesIO

        async def stream(size):
            block = b" " * 65536
            while size:
                yield block[:size]
                size -= min(size, len(block))

        headers = {"Content-Type": "application/json"}
        mib = 1024 ** 2
        for path in ("/api/v1/desktop/hud-state", "/api/v1/guide/ask"):
            for data in (BytesIO(b" " * (2 * mib + 1)), stream(2 * mib + 1)):
                response = await self.client.post(path, data=data, headers=headers)
                self.assertEqual(response.status, 413, path)
                await response.read()
        path = "/api/v1/desktop/plugins/import"
        for size, code in [(2 * mib + 1, 400), (36 * mib, 400), (36 * mib + 1, 413)]:
            response = await self.client.post(path, data=stream(size), headers=headers)
            self.assertEqual(response.status, code)
            await response.read()

    async def test_preview_exclusion_and_hud_preemption(self):
        import asyncio
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def slow(*args, **kwargs):
            try:
                entered.set()
                await asyncio.sleep(10)
                yield b"pcm"
            finally:
                cancelled.set()

        path = "/api/v1/desktop/speak"
        with patch.object(llm.OpenAICompatibleLlmClient, "synthesize", slow):
            first = asyncio.ensure_future(self.client.post(path, json={"text": "试听"}))
            await asyncio.wait_for(entered.wait(), 3)
            second = await self.client.post(path, json={"text": "重复"})
            self.assertEqual(second.status, 409)
            await self.client.post("/api/v1/desktop/hud-state", json={"voice_stage": "opening"})
            self.assertEqual((await asyncio.wait_for(first, 2)).status, 409)
            self.assertTrue(cancelled.is_set())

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

    async def test_desktop_tts_config_isolation_and_four_persona_speak(self):
        import json
        from core.voice_tts import load_tts_config

        boot = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        self.assertIn("tts", boot)
        self.assertEqual(boot["tts"]["active_engine"], "edge")
        self.assertGreaterEqual(len(boot["tts"]["presets"]), 5)
        self.assertEqual(
            [o["id"] for o in boot["tts"]["voice_options"]],
            ["auto", "warm_friend", "tactical_coach", "banter_buddy", "concise_wiki", "local"],
        )

        # Save custom OpenAI-compatible TTS + custom persona voice IDs & verify isolation across endpoints
        oai = await self.client.post(
            "/api/v1/desktop/tts",
            json={
                "provider": "openai_compat",
                "openai_endpoint": "https://one.oai.invalid/v1/audio/speech",
                "openai_model": "FunAudioLLM/CosyVoice2-0.5B",
                "openai_api_key": "oai-secret-99999",
                "voice_warm_friend": "my-warm-voice",
                "voice_banter_buddy": "my-banter-voice",
            },
        )
        self.assertEqual(oai.status, 200)
        oai_data = await oai.json()
        self.assertEqual(oai_data["tts"]["active_engine"], "openai_compat")
        self.assertNotIn("oai-secret-99999", json.dumps(oai_data))
        self.assertEqual(load_tts_config().voice_warm_friend, "my-warm-voice")
        self.assertEqual(load_tts_config().voice_banter_buddy, "my-banter-voice")
        oai_changed = await self.client.post(
            "/api/v1/desktop/tts",
            json={
                "provider": "openai_compat",
                "openai_endpoint": "https://two.oai.invalid/v1/audio/speech",
                "openai_model": "tts-1",
                "openai_api_key": "__KEEP__",
            },
        )
        self.assertEqual(oai_changed.status, 400)

        # Save Doubao credentials and verify masking + persistence
        resp = await self.client.post(
            "/api/v1/desktop/tts",
            json={
                "provider": "auto",
                "doubao_endpoint": "https://one.tts.invalid/api/v3/tts/unidirectional",
                "doubao_resource_id": "seed-tts-2.0",
                "doubao_app_id": "app-999",
                "doubao_access_token": "secret-token-123456",
            },
        )
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["tts"]["doubao_configured"])
        self.assertEqual(data["tts"]["active_engine"], "doubao")
        self.assertNotIn("secret-token-123456", json.dumps(data))
        self.assertEqual(load_tts_config().doubao_app_id, "app-999")

        # Changing endpoint with __KEEP__ must NOT reuse saved token across endpoints
        changed = await self.client.post(
            "/api/v1/desktop/tts",
            json={
                "provider": "auto",
                "doubao_endpoint": "https://two.tts.invalid/api/v3/tts/unidirectional",
                "doubao_resource_id": "seed-tts-2.0",
                "doubao_app_id": "app-999",
                "doubao_access_token": "__KEEP__",
            },
        )
        self.assertEqual(changed.status, 400)

        # /api/v1/desktop/speak forwards persona_id and wraps 24kHz PCM as audio/wav
        seen = []

        async def fake_synth(text, voice_id, *, persona_id=None):
            seen.append((text, voice_id, persona_id))
            yield b"\x00\x01" * 1200

        with patch.object(llm.OpenAICompatibleLlmClient, "synthesize", side_effect=fake_synth):
            sresp = await self.client.post(
                "/api/v1/desktop/speak",
                json={"text": "你好，我是乐乐。", "voice_id": "auto", "persona_id": "banter_buddy"},
            )
            self.assertEqual(sresp.status, 200)
            self.assertEqual(sresp.content_type, "audio/wav")
            wav_bytes = await sresp.read()
            self.assertTrue(wav_bytes.startswith(b"RIFF"))
        self.assertEqual(seen, [("你好，我是乐乐。", "auto", "banter_buddy")])

        # /api/v1/desktop/tts/test delegates to test_tts_connection
        with patch(
            "core.desktop_api.test_tts_connection",
            return_value=(True, 180, "豆包 2.0 连接成功（豆包 灿灿 2.0）"),
        ) as probe:
            tresp = await self.client.post(
                "/api/v1/desktop/tts/test",
                json={"persona_id": "warm_friend"},
            )
            self.assertEqual(tresp.status, 200)
            tdata = await tresp.json()
            self.assertTrue(tdata["ok"])
            self.assertIn("豆包", tdata["message"])
            probe.assert_called_once()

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

    async def test_live_counters_require_fresh_complete_evidence(self):
        from games.re4_remake.adapter import Re4RemakeAdapter

        raw = {"stage_id": 40200, "collectibles": {
            "blue_coins_destroyed": 0, "blue_coins_total": 32,
            "castellans_destroyed": 1, "castellans_total": 16,
        }}
        data = Re4RemakeAdapter().transform(raw).model_dump(mode="json")

        async def progress():
            self.assertEqual((await self.client.post("/api/v1/telemetry", json=data)).status, 200)
            status = await (await self.client.get("/api/v1/desktop/status")).json()
            return next(g["progress"] for g in status["games"] if g["game_id"] == data["game_id"])

        live = await progress()
        self.assertEqual((live["collected"], live["eligible"]), (1, 48))
        self.assertEqual([g["done"] for g in live["counters"]], [0, 1])
        data["extensions"]["collectibles"]["castellans_destroyed"] = 17
        partial = await progress()
        self.assertIsNone(partial["collected"])
        self.assertEqual(len(partial["counters"]), 1)
        data["meta"]["source_age_sec"] = 6
        self.assertEqual((await progress())["counters"], [])
        data["meta"]["source_age_sec"] = 0
        data["source"]["adapter"] = "demo_replay"
        self.assertEqual((await progress())["counters"], [])

    async def test_wiki_voice_control_is_local_and_no_audio_sent(self):
        import threading
        from core.desktop_api import _WikiHold
        url = "/api/v1/desktop/dictation?game=re4_remake&key=mouse"
        self.assertEqual((await self.client.get(url)).status, 403)
        self.assertEqual((await self.client.get(url, headers={"Origin": "https://elsewhere.invalid"})).status, 403)
        origin = str(self.server.make_url("/").origin())

        def fake_record(hold, partial, owner):
            partial("ready")
            return "草药在哪里" if hold.wait(3) else ""

        with patch.object(_WikiHold, "is_set", threading.Event.is_set), patch("core.voice_audio.record", fake_record):
            async with self.client.ws_connect(url, origin=origin) as ws:
                await ws.send_str("hold")
                await ws.send_str("hold")
                await ws.send_str("release")
                result = await ws.receive_json()
                if result.get("listening"):
                    result = await ws.receive_json()
                self.assertEqual(result, {"text": "草药在哪里"})
        await self.client.post("/api/v1/desktop/hud-state", json={"voice_stage": "opening"})
        self.assertEqual((await self.client.post("/api/v1/desktop/speak", json={"text": "试听"})).status, 409)
        with patch("core.voice_audio.record") as record:
            async with self.client.ws_connect(url, origin=origin) as ws:
                self.assertIn("error", await ws.receive_json())
            record.assert_not_called()

    async def test_offline_wiki_ceiling_and_four_personas(self):
        from core.companion_config import PERSONAS
        replies = set()
        for pid, meta in PERSONAS.items():
            CompanionConfig(persona_id=pid, partner_name=meta[1]).save()
            req = {"source": "desktop_wiki", "game_id": "re4_remake", "chapter": 16,
                   "question": "村庄广场围攻", "local_only": True, "hint_level": "approach"}
            reply = await (await self.client.post("/api/v1/guide/ask", json=req)).json()
            self.assertEqual(reply["context_summary"]["chapter"], 1)
            self.assertEqual(reply["context_summary"]["persona_id"], pid)
            self.assertIn("屋顶", reply["hud_hint"]["body"])
            replies.add(reply["hud_hint"]["body"])
        self.assertEqual(len(replies), 4)
        boot = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        game = next(g for g in boot["games"] if g["game_id"] == "bannerlord2")
        self.assertNotIn("攻城", str(game["question_pool"]))

    async def test_wiki_persona_variants_are_scoped_and_distinct(self):
        from core.wiki import _voices, _normalize_question
        from core.companion_config import PERSONAS
        for gid in discover_manifests():
            folder = Path("games") / gid
            rows = _voices(folder)
            self.assertTrue(rows)
            for row in rows:
                self.assertEqual(len({row[pid] for pid in PERSONAS}), 4)
                self.assertTrue(all(_normalize_question(q) == q for q in row["questions"]))
                self.assertTrue(all(0 < len(row[pid]) <= 160 for pid in PERSONAS))
                self.assertIn(row["chapter"], library(folder)[2])
        req = GuideRequest("bannerlord2", "对面库赛特弓骑太多怎么摆阵？", hint_level="approach")
        folder = Path("games/bannerlord2")
        for stage in (1, 2):
            reply = await ask_wiki(None, req, folder, stage, local_only=True)
            self.assertEqual("追着指挥" in reply.hud_hint.body, stage == 2)
        req.hint_level = "direction"
        reply = await ask_wiki(None, req, folder, 2, local_only=True)
        self.assertNotIn("追着指挥", reply.hud_hint.body)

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
        for p in data["personas"]:
            self.assertEqual(p["avatar_url"], f"/app/assets/personas/{p['id']}.png")
            av = await self.client.get(p["avatar_url"])
            self.assertEqual(av.status, 200)
            self.assertEqual(av.content_type, "image/png")
            self.assertGreater(len(await av.read()), 1024)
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
        self.assertGreaterEqual(len(gta["question_pool"]), 8)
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

    async def test_p1_workshop_import_remove_and_agent_setup(self):
        import base64
        import json
        import zipfile
        from core.plugin_packs import pack_tier1_zip
        from core.voice_tts import TtsConfig, save_tts_config

        # Build a valid synthetic Tier-1 zero-code community plugin pack
        src_dir = self.root / "src_pack" / "test_indie_pack"
        (src_dir / "knowledge").mkdir(parents=True)
        (src_dir / "fixtures").mkdir(parents=True)
        (src_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "game_id": "test_indie_pack",
                    "display_name": "测试独立冒险 (Test Indie)",
                    "engine": "Unity",
                    "adapter_type": "screen_only_pack",
                    "transport": "screen_only",
                    "coord_system": {"handedness": "left", "up_axis": "y", "unit": "meter"},
                    "capabilities": {"screen_capture": True},
                    "desktop": {
                        "title": "测试独立冒险",
                        "description": "社区纯画面零 Mod 指南包",
                        "questions": [
                            "开局先收集什么资源？",
                            "第一晚怎么安全度过？",
                            "营火怎么点亮？",
                        ],
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (src_dir / "ui_theme.json").write_text(
            json.dumps(
                {
                    "theme_id": "test_indie_theme",
                    "display_name": "测试独立主题",
                    "palette": {
                        "background": "#101418",
                        "surface": "#182028",
                        "border": "#334155",
                        "text_primary": "#F8FAFC",
                        "text_muted": "#94A3B8",
                        "accent": "#38BDF8",
                        "warning": "#F59E0B",
                        "danger": "#EF4444",
                        "safe": "#22C55E",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (src_dir / "knowledge" / "cards.json").write_text(
            json.dumps(
                [
                    {
                        "card_id": "indie_ch1_start",
                        "chapter": 1,
                        "title": "开局资源优先级",
                        "tags": ["开局", "资源", "木头"],
                        "hints": {
                            "direction": "优先找营地北边的浮木堆和浆果丛。",
                            "approach": "先攒够 6 根浮木和 4 个火石，天黑前在营地搭起基础篝火。",
                            "walkthrough": "1. 出生点向北走 30 米捡浮木；2. 溪边敲灰石拿火石；3. 回营地按 E 点燃篝火。",
                        },
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (src_dir / "fixtures" / "demo_replay.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "game_id": "test_indie_pack",
                    "timestamp": "2026-12-27T00:00:00Z",
                    "source": {"adapter": "demo_replay", "transport": "screen_only"},
                    "capabilities": {"screen_capture": True},
                    "session": {"mode": "exploration"},
                    "region": {"zone_id": "camp", "zone_name": "初始营地", "chapter": 1},
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        (src_dir / "README.md").write_text("COMMUNITY_REFERENCE\nAPI_KEY=fixture-secret", encoding="utf8")
        zip_path = self.root / "test_indie_pack.ylr.zip"
        rep, _ = pack_tier1_zip(src_dir, zip_path)
        self.assertTrue(rep.ok, rep.errors)

        # 1. Real Workshop import via HTTP
        imp = await self.client.post(
            "/api/v1/desktop/plugins/import",
            json={"data_base64": base64.b64encode(zip_path.read_bytes()).decode("ascii")},
        )
        self.assertEqual(imp.status, 200)
        imp_data = await imp.json()
        self.assertTrue(imp_data["ok"])
        self.assertEqual(imp_data["plugin"]["game_id"], "test_indie_pack")
        self.assertEqual(imp_data["plugin"]["tier"], "tier1_data_only")

        # 2. Discovered in bootstrap as community screen_only pack
        boot = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        by_id = {g["game_id"]: g for g in boot["games"]}
        self.assertIn("test_indie_pack", by_id)
        self.assertEqual(by_id["test_indie_pack"]["source_kind"], "community")
        self.assertEqual(by_id["test_indie_pack"]["telemetry_health"]["state"], "screen_only")
        self.assertEqual(by_id["test_indie_pack"]["cards_count"], 1)

        setup = await (await self.client.get("/api/v1/desktop/agent-setup?game_id=test_indie_pack")).json()
        self.assertEqual(setup["skill_id"], "setup-yinluren")
        self.assertIn("COMMUNITY_REFERENCE", setup["untrusted_readme"])
        self.assertNotIn("COMMUNITY_REFERENCE", setup["prompt_text"])
        self.assertNotIn("fixture-secret", str(setup))
        self.assertNotIn(str(Path.cwd()), setup["prompt_text"])

        broken = self.root / "wrong_count.zip"
        with zipfile.ZipFile(zip_path) as src, zipfile.ZipFile(broken, "w") as dst:
            for name in src.namelist():
                raw = src.read(name)
                if name == "pack_meta.json":
                    raw = json.dumps({**json.loads(raw), "file_count": "invalid"}).encode()
                dst.writestr(name, raw)
        failed = await self.client.post("/api/v1/desktop/plugins/import",
            json={"data_base64": base64.b64encode(broken.read_bytes()).decode("ascii")})
        self.assertEqual(failed.status, 400)
        self.assertTrue((self.root / "plugins/test_indie_pack/manifest.json").is_file())

        # 3. Works immediately in offline Desktop Wiki
        wiki_resp = await self.client.post(
            "/api/v1/guide/ask",
            json={
                "game_id": "test_indie_pack",
                "question": "开局先收集什么资源？",
                "source": "desktop_wiki",
                "spoiler_free": True,
                "chapter": 1,
            },
        )
        self.assertEqual(wiki_resp.status, 200)
        wiki_data = await wiki_resp.json()
        self.assertIn("浮木", wiki_data["hud_hint"]["body"])

        # 4. Security rejections: built-in overwrite & injected .py code
        builtin_zip = self.root / "slime_override.ylr.zip"
        pack_tier1_zip(Path("games/slime_rancher2"), builtin_zip)
        bad_builtin = await self.client.post(
            "/api/v1/desktop/plugins/import",
            json={"data_base64": base64.b64encode(builtin_zip.read_bytes()).decode("ascii")},
        )
        self.assertEqual(bad_builtin.status, 400)
        self.assertIn("内置", (await bad_builtin.json())["error"])

        tampered_zip = self.root / "tampered_indie.ylr.zip"
        with zipfile.ZipFile(zip_path, "r") as src, zipfile.ZipFile(tampered_zip, "w") as dst:
            for info in src.infolist():
                dst.writestr(info, src.read(info.filename))
            dst.writestr("test_indie_pack/adapter.py", "raise SystemExit(1)")
        bad_code = await self.client.post(
            "/api/v1/desktop/plugins/import",
            json={"data_base64": base64.b64encode(tampered_zip.read_bytes()).decode("ascii")},
        )
        self.assertEqual(bad_code.status, 400)

        # 5. Built-in plugin cannot be removed; community plugin removes cleanly
        rm_builtin = await self.client.post(
            "/api/v1/desktop/plugins/remove",
            json={"game_id": "re4_remake"},
        )
        self.assertEqual(rm_builtin.status, 404)

        selected = await self.client.post("/api/v1/desktop/hud-state", json={"active_game_id": "test_indie_pack"})
        self.assertEqual(selected.status, 200)
        rm_comm = await self.client.post(
            "/api/v1/desktop/plugins/remove",
            json={"game_id": "test_indie_pack"},
        )
        self.assertEqual(rm_comm.status, 200)
        boot_after = await (await self.client.get("/api/v1/desktop/bootstrap")).json()
        self.assertNotIn("test_indie_pack", {g["game_id"] for g in boot_after["games"]})
        self.assertIn(boot_after["hud"]["active_game_id"], {g["game_id"] for g in boot_after["games"]})

        # 6. Agent Setup prompt endpoint: resolves game/core Skill and NEVER leaks secrets
        llm.save_llm_config(
            llm.LlmConfig(api_key="sk-top-secret-do-not-leak-8888", base_url="https://one.invalid")
        )
        save_tts_config(
            TtsConfig(
                provider="auto",
                doubao_app_id="app-123",
                doubao_access_token="doubao-secret-9999",
            )
        )
        ag_game = await self.client.get("/api/v1/desktop/agent-setup?game_id=re4_remake")
        self.assertEqual(ag_game.status, 200)
        ag_game_data = await ag_game.json()
        self.assertEqual(ag_game_data["skill_id"], "setup-re4-remake")
        self.assertIn("REFramework", ag_game_data["prompt_text"])
        self.assertNotIn("sk-top-secret-do-not-leak-8888", ag_game_data["prompt_text"])
        self.assertNotIn("doubao-secret-9999", ag_game_data["prompt_text"])

        ag_core = await self.client.get("/api/v1/desktop/agent-setup")
        self.assertEqual(ag_core.status, 200)
        ag_core_data = await ag_core.json()
        self.assertEqual(ag_core_data["skill_id"], "setup-yinluren")
        self.assertNotIn("sk-top-secret-do-not-leak-8888", ag_core_data["prompt_text"])

        ag_404 = await self.client.get("/api/v1/desktop/agent-setup?game_id=unknown_game_xyz")
        self.assertEqual(ag_404.status, 404)

    async def test_p1_mod_fallback_state_when_running_without_telemetry(self):
        with patch("core.desktop_api.running_games", return_value={"re4_remake"}):
            st = await (await self.client.get("/api/v1/desktop/status")).json()
        by_id = {g["game_id"]: g for g in st["games"]}
        re4 = by_id["re4_remake"]
        self.assertTrue(re4["running"])
        self.assertFalse(re4["connected"])
        self.assertEqual(re4["telemetry_health"]["state"], "mod_fallback")
        self.assertTrue(re4["telemetry_health"]["fallback_hint"])
        self.assertEqual(by_id["gta5"]["telemetry_health"]["state"], "standby")


class DesktopLifecycleTests(unittest.TestCase):
    def test_shutdown_precedes_gateway_cleanup_and_lock_release(self):
        from contextlib import contextmanager
        from unittest.mock import Mock
        from core import desktop_app as shell

        order = []

        @contextmanager
        def gateway():
            yield True
            order.append("gateway")

        worker = Mock()
        worker.poll.return_value = None
        worker.wait.side_effect = lambda **_: order.append("wait")
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(shell, "RUNTIME", Path(tmp)),
              patch.object(shell, "gateway", gateway),
              patch.object(shell, "_spawn_hud_worker", return_value=worker),
              patch.object(shell, "_get_json", return_value={"games": [1], "hud": {"hud_connected": True}}),
              patch.object(shell, "_post_json", side_effect=lambda *a, **k: order.append(a[1]["action"]))):
            self.assertEqual(shell.main(["--smoke-test"]), 0)
            self.assertEqual(order, ["shutdown", "wait", "gateway"])
            lock = shell._acquire_single_instance_lock()
            self.assertIsNotNone(lock)
            shell._release_lock(lock)
            worker.terminate.assert_not_called()

    def test_live_launcher_uses_existing_poller_and_rejects_conflicts(self):
        from games.re4_remake.tools import launch_live_guide as launcher

        with (patch.object(launcher, "_gateway_health", return_value={"poll_games": ["re4_remake"]}),
              patch.object(launcher.subprocess, "Popen") as spawn,
              patch.object(launcher.subprocess, "run") as run,
              patch.object(launcher.time, "sleep"),
              patch("sys.argv", ["launcher", "--no-hud"]) as args):
            run.return_value.returncode = 0
            self.assertEqual(launcher.main(), 0)
            args.extend(["--source", "custom.json"])
            self.assertEqual(launcher.main(), 1)
            run.assert_called_once()
            spawn.assert_not_called()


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
        # F2 cleanly dismisses the HUD even when always_on is enabled (no standby bounce-back)
        self.c._handle_hotkey_action("fade_hint")
        QTest.qWait(480)
        self.assertFalse(self.c.hud.isVisible())
        # F3 toggles always_on OFF then ON and emits sync signal
        seen_always = []
        self.c.always_on_changed.connect(seen_always.append)
        self.c._handle_hotkey_action("toggle_always_on")
        self.assertFalse(self.c.always_on)
        self.assertFalse(self.c._force_hidden)
        self.assertFalse(self.c.hud.isVisible())
        self.c._handle_hotkey_action("toggle_always_on")
        self.assertTrue(self.c.always_on)
        self.assertTrue(self.c.hud.isVisible() and self.c.hud.standby)
        self.assertEqual(seen_always, [False, True])
        # F2 also dismisses the standby box cleanly
        self.c._handle_hotkey_action("fade_hint")
        QTest.qWait(480)
        self.assertFalse(self.c.hud.isVisible())
        self.c.set_always_on(False)
        self.assertFalse(self.c.hud.isVisible())

    def test_reload_removed_selection_and_auto_switch(self):
        self.c.select_game("re4_remake")
        self.c._handle_hotkey_action("fade_hint")
        self.c._on_telemetry(next(f for f in frames() if f["game_id"] != "re4_remake"))
        self.assertFalse(self.c._force_hidden)
        self.c._active_game_id = "removed_pack"
        self.c._live_frames["removed_pack"] = (0, {})
        self.c._last_altg_hint = "removed"
        self.c.reload_catalog("removed_pack")
        self.assertIn(self.c._active_game_id, self.c._games_catalog)
        self.assertNotIn("removed_pack", self.c._live_frames)
        self.assertIsNone(self.c._last_altg_hint)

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
