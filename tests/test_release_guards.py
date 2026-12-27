"""Offline regression checks for the desktop release boundaries."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import voice, voice_tts, wiki
from core.hotkeys import HotkeyBindings, parse_hotkey
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from tools import desktop_release


class ReleaseGuards(unittest.TestCase):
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
