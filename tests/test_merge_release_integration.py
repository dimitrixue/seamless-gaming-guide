"""Exercise the merged public release and proactive persona-cache boundaries."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core import voice
from core.llm_client import tts_used_fallback
from tools import desktop_release as release


ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "build/test-tmp"
TMP.mkdir(parents=True, exist_ok=True)


class MergedReleaseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.stage = self.root / "build/unique-stage/application"
        self.stage.mkdir(parents=True)
        (self.stage / (release.NAME + ".exe")).write_bytes(b"freezer fixture")
        (self.root / "packaging").mkdir()
        (self.root / "packaging/desktop-assets.txt").write_text(".env.example\n", "utf8")
        (self.root / ".env.example").write_text("API_KEY=\n", "utf8")
        self.plugin = self.root / "games/gta5/mod"
        self.plugin.mkdir(parents=True)
        for name in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"):
            (self.plugin / name).write_text("reviewed source fixture", "utf8")
        self.models = self.root / "verified-models"
        self.models.mkdir()
        locks = {}
        for name in release.MODELS:
            data = ("fixture model " + name).encode()
            (self.models / name).write_bytes(data)
            locks[name] = hashlib.sha256(data).hexdigest()
        self.real_model_locks = release.MODELS.copy()
        self.enterContext(patch.object(release, "MODELS", locks))
        self.lock = self.root / 'packaging/voice-model.sha256.json'
        self.lock.write_text(json.dumps({'sha256': locks}), 'utf8')
        with (self.root / 'packaging/desktop-assets.txt').open('a') as manifest:
            manifest.write('packaging/voice-model.sha256.json\n')
        self.complete_stage()

    def complete_stage(self):
        for relative, source in release.plugin_sources(self.root).items():
            target = self.stage / '_internal' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())

    def sources(self):
        return release.sources(self.root, stage=self.stage, voice_model_dir=self.models)

    def build(self):
        release.build(self.root, stage=self.stage, voice_model_dir=self.models)

    def test_unique_stage_source_kit_and_model_directory_publish_without_orphans(self):
        (self.plugin / "unknown.dll").write_bytes(b"unreviewed")
        (self.plugin / "build-manifest.json").write_text("{}", "utf8")
        output = self.root / "dist" / (release.NAME + "-release")
        (output / "plugins/gta5/bin").mkdir(parents=True)
        (output / "plugins/gta5/bin/GTAVTelemetryServer.dll").write_bytes(b"old")
        private = self.root / "dist" / release.NAME / ".env"
        private.parent.mkdir()
        private.write_text("API_KEY=fixture-private-credential\n", "utf8")
        self.build()
        mapping = self.sources()
        release.verify(output, mapping)
        self.assertFalse(list(output.rglob("*.dll")))
        self.assertFalse(list(output.rglob("build-manifest.json")))
        self.assertEqual((output / "plugins/gta5/GTAVTelemetryServer.cs").read_bytes(),
                         (self.plugin / "GTAVTelemetryServer.cs").read_bytes())
        self.assertEqual((output / "data/runtime/voice/tokens.txt").read_bytes(),
                         (self.models / "tokens.txt").read_bytes())
        self.assertIn("fixture-private-credential", private.read_text("utf8"))

    def test_dll_requires_matching_source_and_artifact_before_publication(self):
        binary = self.plugin / "bin"
        binary.mkdir()
        dll = binary / "GTAVTelemetryServer.dll"
        dll.write_bytes(b"reviewed fixture binary")
        manifest = {"source_sha256": release.digest(self.plugin / "GTAVTelemetryServer.cs").hex(),
                    "artifact_sha256": release.digest(dll).hex()}
        manifest.update(schema_version='1.0', artifact='GTAVTelemetryServer.dll', framework='.NET Framework 4', reference_sha256='a'*64, reference_version='3.6.0.0')
        (binary / "build-manifest.json").write_text(json.dumps(manifest), "utf8")
        self.complete_stage()
        self.assertIn(Path("plugins/gta5/bin/GTAVTelemetryServer.dll"), self.sources())
        for target in (dll, self.plugin / "GTAVTelemetryServer.cs"):
            original = target.read_bytes()
            target.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                self.sources()
            target.write_bytes(original)

    def test_frozen_plugin_copies_must_match_the_public_kit(self):
        frozen = self.stage / "_internal/plugins/gta5"
        frozen.mkdir(parents=True, exist_ok=True)
        source = frozen / "GTAVTelemetryServer.cs"
        source.write_bytes((self.plugin / source.name).read_bytes())
        self.assertIn(source.relative_to(self.stage), self.sources())
        for target in (frozen / "bin/unknown.dll", frozen / "bin/GTAVTelemetryServer.dll",
                       self.stage / "_internal/games/gta5/mod/old.dll", source):
            with self.subTest(path=target):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"stale")
                with self.assertRaisesRegex(ValueError, "Unverified frozen plugin"):
                    self.sources()
                target.unlink()

    def test_failed_validation_preserves_previous_release(self):
        output = self.root / "dist" / (release.NAME + "-release")
        output.mkdir(parents=True)
        sentinel = output / "previous.txt"
        sentinel.write_bytes(b"last known good")
        (self.root / ".env.example").write_text("API_KEY=forbidden\n", "utf8")
        with self.assertRaisesRegex(ValueError, "Credential"):
            self.build()
        self.assertEqual(list(output.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"last known good")

    def test_frozen_routes_must_match_reviewed_public_assets(self):
        relative = Path("games/gta5/knowledge/curated_evasion_routes.json")
        public = self.root / relative
        public.parent.mkdir(parents=True, exist_ok=True)
        public.write_text('{"routes": ["reviewed"]}', "utf8")
        with (self.root / "packaging/desktop-assets.txt").open("a", encoding="utf8") as manifest:
            manifest.write(relative.as_posix() + "\n")
        frozen = self.stage / "_internal" / relative
        frozen.parent.mkdir(parents=True, exist_ok=True)
        frozen.write_bytes(public.read_bytes())
        self.assertIn(frozen.relative_to(self.stage), self.sources())
        frozen.write_text('{"routes": ["stale"]}', "utf8")
        with self.assertRaisesRegex(ValueError, "Unverified frozen asset"):
            self.sources()

    def test_frozen_unlisted_game_data_and_runtime_overrides_are_rejected(self):
        for relative in ("games/gta5/knowledge/unreviewed.json",
                         "data/runtime/curated_evasion_routes.json",
                         "data/runtime/long_stretch_escape_route.json"):
            with self.subTest(path=relative):
                frozen = self.stage / "_internal" / relative
                frozen.parent.mkdir(parents=True, exist_ok=True)
                frozen.write_text('{"routes": ["private override"]}', "utf8")
                with self.assertRaisesRegex(ValueError, "Unverified frozen asset"):
                    self.sources()
                frozen.unlink()

    def test_failed_publish_restores_previous_release(self):
        output = self.root / "dist" / (release.NAME + "-release")
        output.mkdir(parents=True)
        sentinel = output / "previous.txt"
        sentinel.write_bytes(b"last known good")
        rename = Path.rename

        def failing_rename(path, target):
            if path.name == "fresh":
                raise OSError("injected publish failure")
            return rename(path, target)

        with patch.object(Path, "rename", failing_rename), self.assertRaisesRegex(OSError, "injected"):
            self.build()
        self.assertEqual(sentinel.read_bytes(), b"last known good")

    def test_invalid_model_and_unreviewed_stage_file_are_rejected(self):
        (self.stage / "private.json").write_bytes(b"private")
        with self.assertRaisesRegex(ValueError, "Unexpected freezer output"):
            self.sources()
        (self.stage / "private.json").unlink()
        (self.models / "tokens.txt").write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "Missing or changed ASR"):
            self.sources()

    def test_model_locks_and_all_formal_routes_are_in_public_asset_manifest(self):
        locks = json.loads((ROOT / "packaging/voice-model.sha256.json").read_text("utf8"))
        self.assertEqual(locks["sha256"], self.real_model_locks)
        assets = (ROOT / "packaging/desktop-assets.txt").read_text("utf8").splitlines()
        self.assertEqual(len(assets), len(set(assets)))
        for name in ("curated_evasion_routes", "highest_hideout_alta_tunnel",
                     "highest_hideout_carson_metro", "verified_gaode_evasion_routes"):
            self.assertIn(f"games/gta5/knowledge/{name}.json", assets)
        self.assertTrue(all((ROOT / name).is_file() for name in assets))


class ProactivePersonaCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_persona_change_during_cache_read_cannot_poison_previous_voice(self):
        from core import voice_tts
        from core.companion_config import CompanionConfig
        from core.llm_client import LlmConfig, OpenAICompatibleLlmClient

        client = OpenAICompatibleLlmClient(LlmConfig(base_url="https://chat.invalid"))
        self.addAsyncCleanup(client.aclose)
        active = CompanionConfig(persona_id="warm_friend")
        self.enterContext(patch.object(CompanionConfig, "load", return_value=active))
        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=TMP))
        self.enterContext(patch.object(voice, "CACHE_DIR", Path(tmp)))

        async def edge(text, profile):
            yield profile.id.encode().ljust(32)

        self.enterContext(patch.object(voice_tts, "synthesize_edge", edge))

        async def play(persona, hit):
            active.persona_id = persona
            pipe = voice.SpeechPipeline(None, client, "auto", {"tts_cache_hit": False}, cache_all=True)
            chunks = asyncio.Queue()
            await pipe._produce("语音导航。", chunks, True)
            self.assertEqual(chunks.get_nowait(), persona.encode().ljust(32))
            self.assertEqual(pipe.metrics["tts_cache_hit"], hit)

        def switch_during_read(path):
            active.persona_id = "tactical_coach"

        with patch.object(voice, "_read_pcm", switch_during_read):
            await play("warm_friend", False)
        for persona in voice_tts.PERSONA_VOICE_PROFILES:
            await play(persona, persona == "warm_friend")
            await play(persona, True)

    async def test_proactive_cache_is_persona_scoped_and_fallback_is_not_cached(self):
        class Client:
            calls = []
            fallback = False

            def tts_cache_namespace(self, persona):
                return "edge-" + persona

            async def synthesize(self, text, persona):
                self.calls.append(persona)
                tts_used_fallback.set(self.fallback)
                yield b"abcd"

        client = Client()
        with tempfile.TemporaryDirectory(dir=TMP) as tmp, patch.object(voice, "CACHE_DIR", Path(tmp)):
            for persona in ("warm_friend", "tactical_coach", "warm_friend"):
                pipe = voice.SpeechPipeline(None, client, persona, {"tts_cache_hit": False}, cache_all=True)
                await pipe._produce("正式路线主动播报。", asyncio.Queue(), True)
                self.assertFalse(pipe.failed)
            self.assertEqual(client.calls, ["warm_friend", "tactical_coach"])
            self.assertTrue(pipe.metrics["tts_cache_hit"])
            client.fallback = True
            for _ in range(2):
                pipe = voice.SpeechPipeline(None, client, "concise_wiki", {"tts_cache_hit": False}, cache_all=True)
                await pipe._produce("正式路线主动播报。", asyncio.Queue(), True)
                self.assertFalse(pipe.failed)
                self.assertFalse(pipe.metrics["tts_cache_hit"])
            self.assertEqual(client.calls[-2:], ["concise_wiki", "concise_wiki"])
            self.assertEqual(len(list(Path(tmp).glob("*.pcm"))), 2)
