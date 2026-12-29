"""Offline regression checks for the desktop release boundaries."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from core import llm_client, voice, voice_tts, wiki
from core.desktop_api import PROVIDER_PRESETS
from core.hotkeys import HotkeyBindings, parse_hotkey
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from tools import desktop_release


class ReleaseGuards(unittest.TestCase):
    def test_mit_license_in_desktop_assets(self):
        root = Path(__file__).resolve().parents[1]
        license_text = (root / "LICENSE").read_text("utf8")
        self.assertTrue(license_text.startswith("MIT License"))
        self.assertIn("Copyright (c) 2026 dimitrixue and Seamless Gaming Guide Contributors", license_text)
        assets = (root / "packaging/desktop-assets.txt").read_text("utf8").splitlines()
        self.assertEqual(assets.count("LICENSE"), 1)

    def test_provider_presets(self):
        self.assertCountEqual(
            [p["id"] for p in PROVIDER_PRESETS],
            ["deepseek", "openai", "gemini", "siliconflow", "zhipu", "ollama"],
        )
        models = {p["id"]: p["model"] for p in PROVIDER_PRESETS}
        self.assertEqual(models["gemini"], "gemini-3.8-flash")
        self.assertNotIn("gemini-2.5-flash", models.values())

    def test_compat_fallback_is_selective_and_does_not_mutate_input(self):
        payload = {"max_tokens": 7, "temperature": 0.2, "reasoning_effort": "low"}
        fallback = llm_client._apply_400_compat_fallback
        self.assertEqual(fallback(payload, "Unknown max_tokens; unsupported temperature"),
                         {"max_completion_tokens": 7, "reasoning_effort": "low"})
        self.assertEqual(fallback(payload, "Invalid temperature and reasoning_effort"), {"max_tokens": 7})
        self.assertEqual(fallback(payload, ""), {"max_tokens": 7, "temperature": 0.2})
        self.assertEqual(payload, {"max_tokens": 7, "temperature": 0.2, "reasoning_effort": "low"})
        self.assertIsNone(fallback({"max_tokens": 8}, "Invalid model"))

    def test_legacy_f3_collision(self):
        migrated = HotkeyBindings.model_validate({"voice_assistant": "f3", "fade_hint": "Ctrl+F3"})
        self.assertEqual(migrated.voice_assistant, "f3")
        self.assertEqual(len(set(map(parse_hotkey, migrated.model_dump().values()))), 5)
        self.assertEqual(HotkeyBindings().toggle_always_on, "F3")

    def test_deny_unknown_chapter_unless_public(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            kb = folder / "knowledge"
            kb.mkdir()
            rows = [{"name": "河岸村庄", "summary": "未声明", "category": "village"},
                    {"name": "河岸村庄", "summary": "未来", "category": "village", "chapter": 3}]
            (kb / "pois.json").write_text(json.dumps(rows), "utf8")
            args = (folder, "河岸村庄", "approach", 1)
            self.assertFalse(wiki.lookup(*args))
            self.assertFalse(wiki._rich_reference_facts(*args))
            self.assertTrue(wiki.lookup(*args, spoiler_free=False))
            (kb / "config.json").write_text('{"public_poi_categories":["village"]}', "utf8")
            wiki.clear_caches()
            self.assertEqual(wiki.lookup(*args), ["河岸村庄 · 未声明"])
            self.assertNotIn("未来", str(wiki._rich_reference_facts(*args)))

    def test_hint_ceiling_applies_to_cards_and_nodes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            kb = folder / "knowledge"
            kb.mkdir()
            row = {"title": "河岸任务", "chapter": 1, "hints": {"approach": "L2", "walkthrough": "L3"}}
            for name in ("cards", "story_graph"):
                (kb / (name + ".json")).write_text(json.dumps([row]), "utf8")
            for search in (wiki.lookup, wiki._rich_reference_facts):
                self.assertFalse(search(folder, "河岸任务", "direction", 1))
                self.assertNotIn("L3", str(search(folder, "河岸任务", "approach", 1)))
                self.assertIn("L3", str(search(folder, "河岸任务", "walkthrough", 1)))

    def test_release_verifier_rejects_orphans_and_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            template = folder / ".env.example"
            template.write_text("API_KEY=", "utf8")
            mapping = {Path(".env.example"): template}
            desktop_release.verify(folder, mapping)
            template.write_text("# fixture-secret", "utf8")
            with self.assertRaisesRegex(ValueError, "Configured credential"):
                desktop_release.verify(folder, mapping, {b"fixture-secret"})
            template.write_text("API_KEY=fixture", "utf8")
            with self.assertRaisesRegex(ValueError, "Credential"):
                desktop_release.verify(folder, mapping)
            (folder / "stale.txt").touch()
            with self.assertRaisesRegex(ValueError, "orphan"):
                desktop_release.verify(folder, mapping)

    def test_concurrent_install_remove_and_damaged_theme(self):
        from concurrent.futures import ThreadPoolExecutor
        from core.plugin_packs import pack_tier1_zip, install_tier1_zip, remove_tier1_plugin
        from core.adapter_base import _scan_manifest_root

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "community"
            pack = root / "sample.zip"
            pack_tier1_zip(Path("games/slime_rancher2"), pack)
            data = pack.read_bytes()

            def cycle(i):
                if i % 3:
                    return install_tier1_zip(data, plugins_dir=folder, builtin_games_dir=root / "empty")
                return remove_tier1_plugin("slime_rancher2", plugins_dir=folder)

            self.assertFalse(cycle(0))
            with ThreadPoolExecutor(max_workers=4) as workers:
                list(workers.map(cycle, range(12)))
            cycle(1)
            self.assertEqual(len(list(folder.iterdir())), 1)
            found = {}
            _scan_manifest_root(folder, source_kind="community", discovered=found)
            self.assertEqual(len(found), 1)
            (folder / "slime_rancher2/ui_theme.json").write_text("{", encoding="utf8")
            isolated = {}
            _scan_manifest_root(folder, source_kind="community", discovered=isolated)
            self.assertFalse(isolated)

    def test_deepseek_domain(self):
        for host, expected in [("api.deepseek.com", True), ("deepseek.com.invalid", False),
                               ("api.other.invalid", False), ("localhost", False)]:
            self.assertEqual(voice_tts.can_auto_deepseek(
                LlmConfig(base_url="https://" + host, api_key="fixture")), expected)


class LlmCompatibility(AioHTTPTestCase):
    async def get_application(self):
        self.requests = []
        self.errors = []

        async def respond(request):
            data = await request.json()
            self.requests.append(data)
            if self.errors:
                status, detail = self.errors.pop(0)
                return web.json_response({"error": {"message": detail}}, status=status)
            if data.get("stream"):
                return web.Response(text='data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
                                    content_type="text/event-stream")
            return web.json_response({"choices": [{"message": {"content": "ok"}}]})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", respond)
        return app

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.config = LlmConfig(base_url=str(self.client.make_url("/v1")), model="fixture")
        self.llm = OpenAICompatibleLlmClient(self.config)
        self.addAsyncCleanup(self.llm.aclose)

    async def test_connection_retries_token_limit_once(self):
        self.errors = [(400, "Use max_completion_tokens instead of max_tokens")]
        ok, _, message = await llm_client.test_connection(self.config)
        self.assertTrue(ok, message)
        first, second = self.requests
        self.assertEqual(first.pop("max_tokens"), 8)
        self.assertEqual(second.pop("max_completion_tokens"), 16)
        self.assertEqual(first, second)

    async def test_probe_stops_after_retry_and_preserves_status_messages(self):
        for status, reason in [(400, "检查服务与模型"), (401, "密钥无效"), (403, "无权限"),
                               (404, "检查地址和模型"), (429, "限流或额度不足")]:
            with self.subTest(status=status):
                self.requests.clear()
                self.errors = [(400, "max_tokens not supported"), (status, "private detail")]
                ok, _, message = await llm_client.test_connection(self.config)
                self.assertFalse(ok)
                self.assertEqual(message, f"HTTP {status} · {reason}")
                self.assertEqual(len(self.requests), 2)

    async def test_chat_retries_token_limit_then_temperature(self):
        self.errors = [(400, "Use max_completion_tokens"), (400, "Temperature: only the default is allowed")]
        result = await self.llm.chat([{"role": "user", "content": "Hi"}], max_tokens=321)
        self.assertIsInstance(result, llm_client.LlmResponse)
        self.assertEqual(result.content, "ok")
        first, second, third = self.requests
        self.assertEqual(first.pop("max_tokens"), 321)
        self.assertEqual(second, {**first, "max_completion_tokens": 321})
        self.assertEqual(second.pop("temperature"), self.config.temperature)
        self.assertEqual(third, second)
        self.assertEqual(third["reasoning_effort"], "low")

    async def test_stream_keeps_fast_first_attempt_and_retries_rejected_options(self):
        self.errors = [(400, "Unknown thinking"), (400, "Unsupported max_tokens and temperature")]
        self.assertEqual([part async for part in self.llm.chat_stream([])], ["ok"])
        first, second, third = self.requests
        self.assertEqual(first["thinking"], {"type": "disabled"})
        self.assertNotIn("thinking", second)
        self.assertEqual(third, {"model": "fixture", "messages": [], "stream": True,
                                 "max_completion_tokens": 160})

    async def test_chat_never_exceeds_three_attempts(self):
        self.errors = [(400, "Invalid max_tokens"), (400, "Deprecated temperature"),
                       (400, "Unsupported reasoning_effort")]
        with self.assertRaisesRegex(llm_client.LlmClientError, "HTTP 400"):
            await self.llm.chat([])
        self.assertEqual(len(self.requests), 3)


class SpeechGuards(unittest.IsolatedAsyncioTestCase):
    async def test_auto_deepseek_before_edge(self):
        client = OpenAICompatibleLlmClient(LlmConfig(api_key="fixture", base_url="https://api.deepseek.com"))
        self.addAsyncCleanup(client.aclose)

        async def fast(*args):
            yield b"fast"

        with patch.object(client, "_cloud_pcm", fast), patch.object(
            voice_tts, "synthesize_edge", side_effect=AssertionError("unexpected fallback")
        ):
            self.assertEqual([c async for c in client.synthesize("测试", "auto")], [b"fast"])

    async def test_decoder_failure_before_audio_skips_cache(self):
        client = OpenAICompatibleLlmClient(LlmConfig(api_key="fixture", base_url="https://chat.invalid"))
        self.addAsyncCleanup(client.aclose)

        async def corrupted(*args):
            yield voice_tts._decode_encoded_audio_to_pcm24k(b"invalid audio")

        async def local(*args):
            yield b"abcd"

        with tempfile.TemporaryDirectory() as tmp, patch.object(voice, "CACHE_DIR", Path(tmp)), \
                patch.object(voice_tts, "synthesize_edge", corrupted), \
                patch.object(voice_tts, "synthesize_local", local), \
                patch.object(client, "_cloud_pcm", side_effect=AssertionError("unexpected speech endpoint")):
            pipe = voice.SpeechPipeline(None, client, "auto", {"tts_cache_hit": False})
            queue = asyncio.Queue()
            await pipe._produce(voice.BRIDGE, queue, True)
            self.assertEqual(queue.get_nowait(), b"abcd")
            self.assertFalse(list(Path(tmp).glob("*.pcm")))
            with patch.object(voice_tts, "synthesize_edge", local):
                await pipe._produce(voice.BRIDGE, asyncio.Queue(), True)
            self.assertEqual(len(list(Path(tmp).glob("*.pcm"))), 1)

    async def test_connection_failure_does_not_echo_provider_text(self):
        async def broken(*args):
            raise voice_tts.TtsProviderError("sensitive-test-content")
            yield

        with patch.object(voice_tts, "synthesize_edge", broken):
            ok, _, message = await voice_tts.test_tts_connection(voice_tts.TtsConfig(provider="edge"))
        self.assertFalse(ok)
        self.assertNotIn("sensitive-test-content", message)
