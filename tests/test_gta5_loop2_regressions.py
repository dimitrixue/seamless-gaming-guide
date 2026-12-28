"""Exact Loop 2 counterexamples against production routes and isolated package trees."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import json
import os
from pathlib import Path
import pickle
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import WSMsgType, web
from aiohttp.test_utils import AioHTTPTestCase

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from core.guide_agent import LlmGuideAgent
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.models import MetaInfo, validate_telemetry_dict
from core.screen_capture import ScreenCaptureService
from core.server import create_app
from core.state_hub import StateHub
from core.voice_tts import TtsConfig
from games.gta5 import curated_evasion as curated_evasion_module
from games.gta5.adapter import Gta5Adapter
from games.gta5.curated_evasion import DEFAULT_CURATED_ROUTES_PATH, CuratedEvasionRouter, _within_stage
from tests.test_gta5_curated_evasion import _mk_raw

ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "build/test-tmp"
TMP.mkdir(parents=True, exist_ok=True)
SID = "abababababababababababababababab"


class TestLoop2Navigation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.enterContext(patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", self.folder / "absent.json"))
        self.enterContext(patch("games.gta5.adapter.DEFAULT_CURATED_ROUTES_PATH", DEFAULT_CURATED_ROUTES_PATH))
        self.adapter = Gta5Adapter(waypoint_dir=self.folder)
        self.routes = self.adapter.curated_evasion.load_routes()

    def feed(self, raw, t):
        with patch("games.gta5.adapter.time.monotonic", return_value=t):
            frame = self.adapter.transform(raw)
            self.adapter.observe_frame(frame)
        return frame

    @staticmethod
    def copy(frame):
        ext = frame.extensions
        nav = ext.get("hud_objective_nav") or {}
        return " ".join(str(value or "") for value in (
            nav.get("label"), nav.get("sub"), ext.get("guidance_title"),
            *(ext.get(key) for key in ("guidance_direction", "guidance_approach", "guidance_walkthrough", "guidance_reminder")),
            (ext.get("proactive_voice_prompt") or {}).get("text")))

    def test_all_thirteen_negative_queries_full_snapshot_matrix(self):
        texts = ["不要去阿尔塔街施工隧道", "卡森大街地铁隧道在哪里", "三星通缉有什么惩罚", "消星需要多久",
                 "别帮我消星", "帮我找一下武器店", "掩体怎么用", "最近的藏身点在哪",
                 "别给我导航去阿尔塔街施工隧道", "我不需要消星", "我没有被通缉", "别再帮我消星", "消星要几分钟"]
        for wanted in (0, 3):
            for active in (False, True):
                for voice in (False, True):
                    for text in texts:
                        with self.subTest(wanted=wanted, active=active, voice=voice, text=text):
                            adapter = Gta5Adapter(waypoint_dir=self.folder)
                            frame = adapter.transform(_mk_raw(SID, -600., -1000., 35., wanted=wanted))
                            if active:
                                with patch("games.gta5.adapter.request_mission_evasion_waypoint", return_value="initial"):
                                    adapter.answer_question("导航去小首尔多层停车场", frame)
                                seoul = next(r for r in self.routes if r.route_id == "parking_garage_little_seoul")
                                st = seoul.stages[0]
                                frame.pose.position.x, frame.pose.position.y, frame.pose.position.z = st.x, st.y, st.z
                            before = copy.deepcopy(vars(adapter.curated_evasion))
                            with patch.object(adapter, "observe_frame", side_effect=AssertionError("Questions cannot ingest telemetry")), patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                                (adapter.answer_voice_question if voice else adapter.answer_question)(text, frame)
                            self.assertEqual(write.call_count, 0)
                            self.assertEqual(vars(adapter.curated_evasion), before)

    def test_alias_without_command_does_not_authorize_and_positive_requests_still_work(self):
        for text in ("阿尔塔街施工隧道", "卡森大街地铁隧道", "小首尔多层停车场"):
            frame = self.adapter.transform(_mk_raw(SID, 300., -500., 32.))
            with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                self.adapter.answer_question(text, frame)
            self.assertFalse(write.called)
        for wanted in (0, 3):
            for text in ("帮我消星", "我被通缉了", "带我去阿尔塔街施工隧道"):
                adapter = Gta5Adapter(waypoint_dir=self.folder)
                frame = adapter.transform(_mk_raw(SID, 300., -500., 32., wanted=wanted))
                with patch("games.gta5.adapter.request_mission_evasion_waypoint", return_value="one") as write:
                    adapter.answer_voice_question(text, frame)
                self.assertEqual(write.call_count, 1)

    def test_bad_override_types_overflow_and_ranges_fall_back_with_gates(self):
        original = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        invalid = [(field, value) for field in ("require_interior_ids", "trigger_interior_ids")
                   for value in (["36610"], [True], "36610", None, [36610, "bad"])]
        invalid += [("x", 10**400), ("y", 1e100), ("z", float("inf")), ("radius_m", 1001), ("max_dz", -1), ("max_dz", 1e100)]
        for index, (field, value) in enumerate(invalid):
            with self.subTest(field=field, value=str(value)[:30]):
                doc = copy.deepcopy(original)
                doc["routes"] = doc["routes"][:1]
                doc["schema_version"] = "bad-loop2"
                doc["routes"][0]["stages"][-1][field] = value
                path = self.folder / f"bad-{index}.json"
                path.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertLogs("games.gta5.curated_evasion", level="WARNING") as logs:
                    routes = CuratedEvasionRouter(default_path=DEFAULT_CURATED_ROUTES_PATH, custom_path=path).load_routes()
                self.assertEqual(len(routes), 9)
                st = routes[0].stages[-1]
                self.assertEqual(st.require_interior_ids, (36610,))
                self.assertFalse(_within_stage(st, st.x, st.y, st.z, None))
                self.assertIn(str(path), " ".join(logs.output))
                self.assertIn("bad-loop2", " ".join(logs.output))
        # Omitting the optional fields remains compatible with legacy packs.
        legacy = copy.deepcopy(original)
        legacy["routes"] = legacy["routes"][:1]
        for st in legacy["routes"][0]["stages"]:
            st.pop("require_interior_ids", None)
            st.pop("trigger_interior_ids", None)
        path = self.folder / "legacy.json"
        path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(len(CuratedEvasionRouter(default_path=path).load_routes()), 1)

    def test_audit_counts_actual_loaded_pack_instead_of_expected_constants(self):
        from games.gta5.tools.audit_knowledge import audit_pack
        source = DEFAULT_CURATED_ROUTES_PATH.parent
        for name in ("config", "story_graph", "cards", "pois", "enemies", "story_knowledge"):
            (self.folder / f"{name}.json").write_bytes((source / f"{name}.json").read_bytes())
        doc = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        doc["routes"] = doc["routes"][:1]
        (self.folder / "curated_evasion_routes.json").write_text(json.dumps(doc), encoding="utf-8")
        with patch("games.gta5.tools.audit_knowledge.FileKnowledgeEngine"):
            report = audit_pack(self.folder)
        self.assertEqual((report["curated_routes"], report["curated_stages"]), (1, 7))
        self.assertIn("curated_evasion_routes", report["hint_issues"])

    def test_missing_z_revokes_arrival_and_restarts_four_seconds(self):
        st = self.routes[0].stages[-1]
        raw = _mk_raw(SID, st.x, st.y, st.z)
        raw["interior_id"] = 36610
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.adapter.transform(raw))
        self.feed(raw, 100.)
        self.assertTrue(self.adapter.curated_evasion.arrived_final)
        lost = copy.deepcopy(raw)
        del lost["location"]["z"]
        frame = self.feed(lost, 102.)
        self.assertFalse(self.adapter.curated_evasion.arrived_final)
        self.assertIsNone(self.adapter.curated_evasion._arrived_exposed_since_mono)
        self.assertIsNone(frame.extensions.get("hud_objective_nav"))
        self.assertNotIn("proactive_voice_prompt", frame.extensions)
        for t in (104., 107.99):
            self.feed(raw, t)
            self.assertEqual(self.adapter.curated_evasion.active_route_id, self.routes[0].route_id)
        self.feed(raw, 108.)
        self.assertNotEqual(self.adapter.curated_evasion.active_route_id, self.routes[0].route_id)

    def test_approach_exposed_and_safe_copy_across_all_fields(self):
        for rid, interior in (("strawberry_light_rail", 79106), ("parking_garage_little_seoul", 0)):
            route = next(r for r in self.routes if r.route_id == rid)
            st = route.stages[-2]
            raw = _mk_raw(SID, st.x, st.y, st.z)
            raw["interior_id"] = interior
            frame = self.adapter.transform(raw)
            hint, spoken = self.adapter.answer_voice_question("带我去" + route.display_name, frame)
            frame = self.feed(raw, 100.)
            self.assertFalse(self.adapter.curated_evasion.arrived_final)
            text = self.copy(frame) + hint.title + hint.body + str(spoken)
            for word in ("已到达", "安全点", "静待消星"):
                self.assertNotIn(word, text)
        st = self.routes[0].stages[-1]
        raw = _mk_raw(SID, st.x, st.y, st.z)
        raw["interior_id"] = 36610
        hint = self.adapter.answer_question("带我去阿尔塔街施工隧道", self.adapter.transform(raw))
        frame = self.feed(raw, 200.)
        for word in ("安全点", "静待消星"):
            self.assertNotIn(word, self.copy(frame) + hint.title + hint.body)
        self.assertIn("仍被目击", self.copy(frame))
        self.assertEqual(frame.extensions["hud_objective_nav"]["tone"], "danger")
        raw["player_status"].update(stars_flashing=True, in_police_sight=False)
        safe = self.feed(raw, 201.)
        self.assertEqual(safe.extensions["hud_objective_nav"]["tone"], "safe")
        self.assertIn("已到达安全点，静待消星", self.copy(safe))
        leaving = self.feed(_mk_raw(SID, 300., -500., 32.), 202.)
        self.assertFalse(self.adapter.curated_evasion.arrived_final)
        self.assertNotIn("已到达", self.copy(leaving))

    def test_legacy_override_arrival_copy_cannot_override_approach_evidence(self):
        doc = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        doc["routes"] = doc["routes"][:1]
        final = doc["routes"][0]["stages"][-1]
        for key in ("label", "sub", "hud_title", "hud_body", "voice_prompt"):
            final[key] = "已到达安全点，静待消星"
        path = self.folder / "old-copy.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.adapter.curated_evasion = CuratedEvasionRouter(default_path=path)
        st = self.routes[0].stages[-2]
        raw = _mk_raw(SID, st.x, st.y, st.z)
        raw["interior_id"] = (st.require_interior_ids or (0,))[0]
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.adapter.transform(raw))
        frame = self.feed(raw, 100.)
        self.assertFalse(self.adapter.curated_evasion.arrived_final)
        for word in ("已到达", "安全点", "静待消星"):
            self.assertNotIn(word, self.copy(frame))

    def test_single_route_exposure_blacklist_degrades_and_exact_expiry(self):
        doc = json.loads(DEFAULT_CURATED_ROUTES_PATH.read_text(encoding="utf-8"))
        doc["routes"] = doc["routes"][:1]
        path = self.folder / "single.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.adapter.curated_evasion = CuratedEvasionRouter(default_path=DEFAULT_CURATED_ROUTES_PATH, custom_path=path)
        st = self.routes[0].stages[-1]
        raw = _mk_raw(SID, st.x, st.y, st.z)
        raw["interior_id"] = 36610
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.adapter.transform(raw))
        self.feed(raw, 0.)
        for t in (4., 10.):
            frame = self.feed(raw, t)
            self.assertIn("临时机动", frame.extensions["guidance_direction"])
            self.assertIsNone(frame.extensions.get("hud_objective_nav"))
            self.assertNotIn("proactive_voice_prompt", frame.extensions)
        router = self.adapter.curated_evasion
        self.assertEqual(router._compromised_until_mono[self.routes[0].route_id], 64.)
        self.assertIsNone(router.preview_route(st.x, st.y, st.z, 0., now_mono=63.99))
        self.assertIsNotNone(router.activate(st.x, st.y, st.z, 0., session=SID, wanted_level=3, now_mono=64.))
        self.assertIsNone(router.degraded_reason)

    def test_transient_manual_target_locks_retries_and_revokes_confirmation(self):
        for confirmed in (False, True):
            self.adapter = Gta5Adapter(waypoint_dir=self.folder)
            raw = _mk_raw(SID, 300., -500., 32.)
            with patch("games.gta5.adapter.time.monotonic", return_value=100.), patch("games.gta5.adapter.request_mission_evasion_waypoint", return_value="one") as write:
                self.adapter.answer_question("带我去阿尔塔街施工隧道", self.adapter.transform(raw))
                target = self.adapter.curated_evasion.load_routes()[0].stages[0]
                if confirmed:
                    raw.update(waypoint_receipt="sent:one", waypoint={"x": target.x, "y": target.y, "z": target.z})
                    frame = self.feed(raw, 100.5)
                    self.assertIn("已设地图导航", self.copy(frame))
                    self.assertIn("紫线", self.copy(frame))
                raw.update(waypoint_receipt="sent:one" if confirmed else "rejected:one", waypoint={"x": 500., "y": -500., "z": 30.})
                frame = self.feed(raw, 101.)
                self.assertNotIn("已设地图导航", self.copy(frame))
                self.assertNotIn("紫线", self.copy(frame))
                raw.pop("waypoint")
                self.feed(raw, 102.)
                raw["waypoint_receipt"] = "rejected:one"
                self.feed(raw, 104.)
                self.assertEqual(write.call_count, 1)
                self.assertTrue(self.adapter._wp_retry_blocked)
                self.adapter.answer_question("帮我消星", self.adapter.transform(raw))
                self.assertEqual(write.call_count, 2)

    def test_preview_pending_and_timeout_exhaustion_share_honest_copy(self):
        raw = _mk_raw(SID, 300., -500., 32.)
        frame = self.adapter.transform(raw)
        hint = self.adapter.answer_question("卡森大街地铁隧道在哪里", frame)
        self.assertNotIn("紫线", hint.body)
        with patch("games.gta5.adapter.time.monotonic", return_value=100.), patch("games.gta5.adapter.request_mission_evasion_waypoint", side_effect=["one", "two", "three"]) as write:
            hint, spoken = self.adapter.answer_voice_question("带我去阿尔塔街施工隧道", frame)
            self.assertNotIn("紫线", hint.body + str(spoken))
            self.assertNotIn("紫线", self.copy(self.feed(raw, 101.)))
            self.feed(raw, 115.)
            self.feed(raw, 130.)
            exhausted = self.feed(raw, 145.)
            self.assertEqual(write.call_count, 3)
            self.assertNotIn("待确认", self.copy(exhausted))
            self.assertIn("未生效", self.copy(exhausted))


class TestLoop2Packaging(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)

    def powershell(self, code, cwd=None):
        script = self.folder / "probe.ps1"
        script.write_text(code, encoding="utf-8-sig")
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], capture_output=True, text=True, errors="replace", cwd=cwd or ROOT)

    @staticmethod
    def quote(path):
        return "'" + str(path).replace("'", "''") + "'"

    def _make_isolated_plugin_repo(self, name: str, *, compiled: bool = False) -> Path:
        repo = self.folder / name
        mod = repo / "games/gta5/mod"
        mod.mkdir(parents=True)
        for fname in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"):
            shutil.copyfile(ROOT / "games/gta5/mod" / fname, mod / fname)
        if compiled:
            bin_dir = mod / "bin"
            bin_dir.mkdir()
            dll = bin_dir / "GTAVTelemetryServer.dll"
            dll.write_bytes(b"unit-test-compiled-fixture-not-an-assembly")
            manifest = {
                "schema_version": "1.0",
                "artifact": "GTAVTelemetryServer.dll",
                "framework": ".NET Framework 4",
                "source_sha256": hashlib.sha256((mod / "GTAVTelemetryServer.cs").read_bytes()).hexdigest(),
                "artifact_sha256": hashlib.sha256(dll.read_bytes()).hexdigest(),
                "reference_sha256": "a" * 64,
                "reference_version": "3.6.0.0",
            }
            (bin_dir / "build-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        return repo

    def test_source_kit_repackage_removes_old_and_unknown_dll_preserves_settings(self):
        fake_repo = self._make_isolated_plugin_repo("source-only-repo", compiled=False)
        out = self.folder / "dist/plugins/gta5"
        (out / "bin/stale").mkdir(parents=True)
        (out / "bin/GTAVTelemetryServer.dll").write_bytes(b"old DLL")
        (out / "bin/stale/unknown.DLL").write_bytes(b"untrusted DLL")
        (out / "bin/build-manifest.json").write_text("{}")
        env = self.folder / "dist/.env"
        env.write_bytes(b"personal-settings")
        (out / "settings.json").write_bytes(b"personal-plugin-settings")
        # Execute the exact packaging function against an isolated source-only repo root.
        script = ROOT / "tools/build_desktop_exe.ps1"
        code = f"$ErrorActionPreference='Stop'\nSet-Location -LiteralPath {self.quote(fake_repo)}\n[Environment]::CurrentDirectory = {self.quote(fake_repo)}\n$t=$null; $e=$null\n$a=[System.Management.Automation.Language.Parser]::ParseFile({self.quote(script)},[ref]$t,[ref]$e)\nif ($e.Count) {{ throw 'parse failed' }}\n$f=$a.Find({{param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Copy-GtaPluginKit'}},$true)\nInvoke-Expression $f.Extent.Text\nCopy-GtaPluginKit {self.quote(out)}\nCopy-GtaPluginKit {self.quote(out)}\n"
        result = self.powershell(code, cwd=fake_repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(out.rglob("*.dll")), [])
        self.assertFalse((out / "bin/stale/unknown.DLL").exists())
        self.assertFalse((out / "bin/build-manifest.json").exists())
        self.assertEqual(env.read_bytes(), b"personal-settings")
        self.assertEqual((out / "settings.json").read_bytes(), b"personal-plugin-settings")
        for name in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"):
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), hashlib.sha256((fake_repo / "games/gta5/mod" / name).read_bytes()).hexdigest())

    def test_compiled_kit_repackage_copies_dll_and_manifest_removes_unknown_dll_preserves_settings(self):
        fake_repo = self._make_isolated_plugin_repo("compiled-repo", compiled=True)
        out = self.folder / "dist-compiled/plugins/gta5"
        (out / "bin/stale").mkdir(parents=True)
        (out / "bin/GTAVTelemetryServer.dll").write_bytes(b"old DLL")
        (out / "bin/stale/unknown.DLL").write_bytes(b"untrusted DLL")
        (out / "bin/build-manifest.json").write_text("{}")
        env = self.folder / "dist-compiled/.env"
        env.write_bytes(b"personal-settings")
        (out / "settings.json").write_bytes(b"personal-plugin-settings")
        script = ROOT / "tools/build_desktop_exe.ps1"
        code = f"$ErrorActionPreference='Stop'\nSet-Location -LiteralPath {self.quote(fake_repo)}\n[Environment]::CurrentDirectory = {self.quote(fake_repo)}\n$t=$null; $e=$null\n$a=[System.Management.Automation.Language.Parser]::ParseFile({self.quote(script)},[ref]$t,[ref]$e)\nif ($e.Count) {{ throw 'parse failed' }}\n$f=$a.Find({{param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Copy-GtaPluginKit'}},$true)\nInvoke-Expression $f.Extent.Text\nCopy-GtaPluginKit {self.quote(out)}\nCopy-GtaPluginKit {self.quote(out)}\n"
        result = self.powershell(code, cwd=fake_repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        dlls = list(out.rglob("*.dll"))
        self.assertEqual(dlls, [out / "bin/GTAVTelemetryServer.dll"])
        self.assertEqual(
            hashlib.sha256((out / "bin/GTAVTelemetryServer.dll").read_bytes()).hexdigest(),
            hashlib.sha256((fake_repo / "games/gta5/mod/bin/GTAVTelemetryServer.dll").read_bytes()).hexdigest(),
        )
        self.assertEqual(
            hashlib.sha256((out / "bin/build-manifest.json").read_bytes()).hexdigest(),
            hashlib.sha256((fake_repo / "games/gta5/mod/bin/build-manifest.json").read_bytes()).hexdigest(),
        )
        self.assertFalse((out / "bin/stale/unknown.DLL").exists())
        self.assertEqual(env.read_bytes(), b"personal-settings")
        self.assertEqual((out / "settings.json").read_bytes(), b"personal-plugin-settings")
        for name in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"):
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), hashlib.sha256((fake_repo / "games/gta5/mod" / name).read_bytes()).hexdigest())

    def test_spec_allowlist_excludes_unknown_dll_and_stale_manifest(self):
        source = (ROOT / "packaging/yinluren.spec").read_text(encoding="utf-8")
        prefix = source[source.index("plugin_root ="):source.index("game_data =")]
        fake_root = self.folder
        plugin = fake_root / "games/gta5/mod"
        plugin.mkdir(parents=True)
        for name in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md", "unknown.dll", "build-manifest.json"):
            (plugin / name).write_text("placeholder")
        scope = {"Path": Path, "root": fake_root}
        exec(prefix, scope)
        names = {Path(src).name for src, _ in scope["plugin_data"]}
        self.assertEqual(names, {"GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"})
        (plugin / "bin").mkdir()
        dll = plugin / "bin/GTAVTelemetryServer.dll"
        dll.write_bytes(b"reviewed-placeholder-no-execution")
        manifest = {"source_sha256": hashlib.sha256((plugin / "GTAVTelemetryServer.cs").read_bytes()).hexdigest(),
                    "artifact_sha256": hashlib.sha256(dll.read_bytes()).hexdigest()}
        manifest.update(schema_version='1.0', artifact='GTAVTelemetryServer.dll', framework='.NET Framework 4', reference_sha256='a'*64, reference_version='3.6.0.0')
        (plugin / "bin/build-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        exec(prefix, scope)
        self.assertEqual(len(scope["plugin_data"]), 5)
        self.assertNotIn("unknown.dll", {Path(src).name for src, _ in scope["plugin_data"]})
        dll.write_bytes(b"corrupt")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            exec(prefix, scope)

    def test_rollback_invalid_empty_dual_target_and_copy_failure_leave_current_intact(self):
        script = ROOT / "games/gta5/mod/build_gtav_mod.ps1"
        game = self.folder / "fake-game"
        scripts = game / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "GTAVTelemetryServer.dll").write_bytes(b"current-dll")
        (scripts / "GTAVTelemetryServer.cs").write_bytes(b"current-source")
        restore = self.folder / "backup"
        restore.mkdir()
        invoke = f"& {self.quote(script)} -GameDirectory {self.quote(game)} -RollbackBackup {self.quote(restore)}"
        for kind in ("missing", "empty", "dual", "invalid-target", "copy-failure"):
            with self.subTest(kind=kind):
                for p in restore.iterdir():
                    p.unlink()
                if kind in ("dual", "invalid-target", "copy-failure"):
                    (restore / "GTAVTelemetryServer.dll").write_bytes(b"restore-dll")
                if kind == "dual":
                    (restore / "GTAVTelemetryServer.cs").write_bytes(b"restore-source")
                command = invoke
                if kind == "missing":
                    command = invoke.replace(self.quote(restore), self.quote(self.folder / "absent"))
                if kind == "invalid-target":
                    command = invoke.replace(self.quote(game), self.quote(self.folder / "missing-game"))
                mock = "function Copy-Item { param($LiteralPath,$Destination,[switch]$Force) [IO.File]::WriteAllText($Destination,'partial'); throw 'injected copy failure' }\n" if kind == "copy-failure" else ""
                result = self.powershell("$ErrorActionPreference='Stop'\n" + mock + command)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual((scripts / "GTAVTelemetryServer.dll").read_bytes(), b"current-dll")
                self.assertEqual((scripts / "GTAVTelemetryServer.cs").read_bytes(), b"current-source")
        result = self.powershell("$ErrorActionPreference='Stop'\n" + invoke)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((scripts / "GTAVTelemetryServer.dll").read_bytes(), b"restore-dll")
        self.assertFalse((scripts / "GTAVTelemetryServer.cs").exists())


class TestAntigravityLoop1Regressions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.enterContext(patch("games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH", self.folder / "absent.json"))
        self.enterContext(patch("games.gta5.adapter.DEFAULT_CURATED_ROUTES_PATH", DEFAULT_CURATED_ROUTES_PATH))
        self.wp = self.folder / "wp"
        self.wp_file = self.wp / f"sgg-waypoint-{SID}.json"

    def _start(self, *, wanted: int = 3, active: bool = True):
        self.wp_file.unlink(missing_ok=True)
        adapter = Gta5Adapter(waypoint_dir=self.wp)
        frame = adapter.transform(_mk_raw(SID, 300.0, -500.0, 32.0, wanted=wanted))
        adapter.observe_frame(frame)
        if active:
            adapter.answer_question("带我去阿尔塔街施工隧道", frame)
            self.assertTrue(self.wp_file.exists())
            self.wp_file.unlink()
        return adapter, frame

    def test_f1_negations_questions_and_hypotheticals_never_write_or_mutate(self):
        negatives = [
            "消星要等多长",
            "消星需要等几分多钟",
            "消星要等几分半钟吗",
            "三星通缉会发生什么",
            "三星通缉会被扣多少钱",
            "我不被警察追了",
            "我没让你帮我消星",
            "我不让你帮我消星",
            "请勿帮我消星",
            "我并不是被通缉了",
            "现在还有警星吗",
            "我是不是被通缉了",
            "我没说要去阿尔塔街施工隧道",
            "我没叫你帮我消星",
            "三星通缉会来直升机吗",
            "已经甩掉警察了",
            "如果被通缉了怎么办",
            "我并不是想去阿尔塔街施工隧道",
            "我没打算去卡森大街地铁隧道",
        ]
        positives = [
            "帮我消星",
            "我被通缉了",
            "带我去阿尔塔街施工隧道",
            "换一个消星点",
        ]
        for question in negatives:
            for wanted, active, voice in itertools.product((0, 3), (False, True), (False, True)):
                with self.subTest(question=question, wanted=wanted, active=active, voice=voice):
                    adapter, frame = self._start(wanted=wanted, active=active)
                    before = pickle.dumps((vars(adapter), frame.model_dump()))
                    with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                        (adapter.answer_voice_question if voice else adapter.answer_question)(question, frame)
                    self.assertEqual(write.call_count, 0)
                    self.assertFalse(self.wp_file.exists())
                    self.assertEqual(pickle.dumps((vars(adapter), frame.model_dump())), before)
        for question in positives:
            with self.subTest(positive=question):
                adapter, frame = self._start(wanted=3, active=False)
                (adapter.answer_voice_question if question == "我被通缉了" else adapter.answer_question)(question, frame)
                self.assertTrue(self.wp_file.exists())

    def test_f4_telemetry_error_and_age_sum_match_across_all_three_inputs(self):
        def feed(adapter, source, t, mode):
            with patch("time.monotonic", return_value=t):
                if mode == "unified":
                    frame = (
                        source
                        if not isinstance(source, dict)
                        else Gta5Adapter(waypoint_dir=self.wp).transform(source)
                    )
                else:
                    frame = adapter.transform(source)
                    if mode == "gateway":
                        frame = validate_telemetry_dict(frame.model_dump(mode="json"))
                adapter.observe_frame(frame)
                return frame

        for mode in ("native", "unified", "gateway"):
            for bad in ("telemetry_error", "ageSum"):
                with self.subTest(mode=mode, bad=bad):
                    adapter, _ = self._start(wanted=3, active=True)
                    end = adapter.curated_evasion.load_routes()[0].stages[-1]
                    raw = _mk_raw(SID, end.x, end.y, end.z, wanted=3)
                    raw["interior_id"] = 36610
                    first = feed(adapter, raw, 100.0, mode)
                    err = first.model_copy(deep=True) if mode == "unified" else copy.deepcopy(raw)
                    if bad == "telemetry_error":
                        if mode == "unified":
                            err.extensions["telemetry_error"] = True
                        else:
                            err["telemetry_error"] = True
                    else:
                        if mode == "unified":
                            err.meta = MetaInfo(source_age_sec=4.0)
                            err.extensions["last_seen_age_sec"] = 1.01
                        else:
                            err["meta"] = {"source_age_sec": 4.0}
                            err["last_seen_age_sec"] = 1.01
                    feed(adapter, err, 102.0, mode)
                    recovered = feed(adapter, raw if mode != "unified" else first.model_copy(deep=True), 104.0, mode)
                    router = adapter.curated_evasion
                    self.assertEqual(router.active_route_id, "underground_garage")
                    self.assertEqual(router._arrived_exposed_since_mono, 104.0)
                    self.assertEqual(router._compromised_until_mono, {})
                    self.assertFalse(self.wp_file.exists())
                    self.assertNotIn("proactive_voice_prompt", recovered.extensions)
                    feed(adapter, raw if mode != "unified" else first.model_copy(deep=True), 107.99, mode)
                    self.assertEqual(router._compromised_until_mono, {})
                    feed(adapter, raw if mode != "unified" else first.model_copy(deep=True), 108.0, mode)
                    self.assertEqual(router._compromised_until_mono["underground_garage"], 168.0)

    def test_n1_n2_speech_act_clause_guard_negatives_and_positives(self):
        negatives = [
            "我听说阿尔塔街施工隧道可以消星",
            "朋友说去阿尔塔街施工隧道能消星",
            "网上说被通缉了可以去消星",
            "待会如果被通缉了怎么办",
            "GTA5里要是被通缉了怎么消星",
            "任务里万一被通缉了去哪躲",
            "我记得三星通缉很难甩掉警察",
            "刚才被警察追了一路",
            "昨天我被通缉了两次",
            "上次去阿尔塔街施工隧道消星挺快",
            "刚才那波三星通缉真刺激",
            "刚刚被通缉了但现在没事了",
            "我已经脱警了",
            "警星已经消失了",
            "星已经掉了",
            "已经消完星了",
            "谁让你帮我消星的",
            "谁说我要去阿尔塔街施工隧道的",
            "用不到你帮我消星",
            "轮不到你帮我消星",
            "我拒绝消星",
            "我放弃消星",
            "我自己消星就行",
            "我自己去阿尔塔街施工隧道",
            "等会儿再帮我消星",
            "先缓一缓，晚点再消星",
            "算了，还是继续开，慢慢消星吧",
            "故事模式怎么消星",
            "讲讲消星的方法",
            "怎么快速掉星",
            "怎么查看警星数量",
            "五星通缉跟三星通缉哪个难",
            "阿尔塔街施工隧道和卡森大街地铁隧道去哪个好",
            "三星通缉警察有多厉害",
            "这附近哪有警察",
            "我想问问被通缉了怎么办",
            "帮我科普一下三星通缉",
            # Extra unseen variants
            "三星通缉",
            "如果待会儿有警察追我，帮我消星",
            "我朋友被通缉了",
            "现在安全了，不用管了",
            "阿尔塔街施工隧道好还是军团广场地下车库好",
            "我不想被警察抓，但别给我导航",
            "我被通缉了？",
        ]
        positives = [
            ("帮我消星", "find"),
            ("我被通缉了", "find"),
            ("带我去阿尔塔街施工隧道", "find"),
            ("换一个消星点", "switch"),
            ("你能帮我消星吗", "find"),
            ("请问你能帮我消星吗", "find"),
            ("警察在追我，能帮我消星吗", "find"),
            ("我被通缉了，可以带我去阿尔塔街施工隧道吗", "find"),
            ("帮我消星好吗", "find"),
            ("帮我消星可以吗", "find"),
            ("带我去阿尔塔街施工隧道好吗", "find"),
            ("换个消星点行吗", "switch"),
            ("我不想被警察抓，帮我消星", "find"),
            ("不要被抓，带我去消星", "find"),
            ("别让警察抓到我，帮我消星", "find"),
            ("快帮我消星，不然会死", "find"),
            ("警察会来抓我，带我去阿尔塔街施工隧道", "find"),
            ("再不跑会被抓了，帮我消星", "find"),
            ("帮我换一个能掉星的地方", "switch"),
            ("能帮我消星吗", "find"),
            ("请带我去阿尔塔街施工隧道", "find"),
            ("麻烦帮我消星", "find"),
            # Extra unseen variants
            ("能不能帮我消星", "find"),
            ("我不想死，快带我去卡森大街地铁隧道", "find"),
            ("帮我换一个地方躲警察行吗", "switch"),
            ("再换个地方消星", "switch"),
            ("警察在追我能帮我消星吗", "find"),
        ]
        for question in negatives:
            for wanted, active, voice in itertools.product((0, 3), (False, True), (False, True)):
                with self.subTest(neg=question, wanted=wanted, active=active, voice=voice):
                    adapter, frame = self._start(wanted=wanted, active=active)
                    before = pickle.dumps((vars(adapter), frame.model_dump()))
                    with patch("games.gta5.adapter.request_mission_evasion_waypoint") as write:
                        (adapter.answer_voice_question if voice else adapter.answer_question)(question, frame)
                    self.assertEqual(write.call_count, 0)
                    self.assertFalse(self.wp_file.exists())
                    self.assertEqual(pickle.dumps((vars(adapter), frame.model_dump())), before)
        for question, expected_mode in positives:
            for wanted, active, voice in itertools.product((0, 3), (False, True), (False, True)):
                with self.subTest(pos=question, wanted=wanted, active=active, voice=voice):
                    adapter, frame = self._start(wanted=wanted, active=active)
                    named = adapter.curated_evasion.match_route_id(adapter._normalize_query_text(question))
                    _, mode, allow_w = adapter._analyze_evasion_utterance(
                        question, wanted_level=wanted, active=active, route_matched=bool(named)
                    )
                    self.assertEqual((mode, allow_w), (expected_mode, True))
                    (adapter.answer_voice_question if voice else adapter.answer_question)(question, frame)
                    self.assertTrue(self.wp_file.exists())

    def test_n4_meta_passthrough_split_age_and_error_visibility(self):
        from core.voice import fresh_frame

        adapter, _ = self._start(wanted=3, active=True)
        end = adapter.curated_evasion.load_routes()[0].stages[-1]
        raw = _mk_raw(SID, end.x, end.y, end.z, wanted=3)
        raw["interior_id"] = 36610

        # Absent / empty / invalid meta remains None (never fabricated).
        self.assertIsNone(adapter.transform(raw).meta)
        empty_meta = copy.deepcopy(raw)
        empty_meta["meta"] = {}
        self.assertIsNone(adapter.transform(empty_meta).meta)
        neg_meta = copy.deepcopy(raw)
        neg_meta["meta"] = {"source_age_sec": -1.0}
        self.assertIsNone(adapter.transform(neg_meta).meta)

        # Split-age: meta.source_age_sec=3.0 survives transform + JSON validation, plus last_seen_age_sec=2.5 interrupts.
        with patch("time.monotonic", return_value=100.0):
            f100 = validate_telemetry_dict(adapter.transform(raw).model_dump(mode="json"))
            adapter.observe_frame(f100)
        split_raw = copy.deepcopy(raw)
        split_raw["meta"] = {"source_age_sec": 3.0}
        with patch("time.monotonic", return_value=102.0):
            f_split = validate_telemetry_dict(adapter.transform(split_raw).model_dump(mode="json"))
            self.assertIsNotNone(f_split.meta)
            self.assertEqual(f_split.meta.source_age_sec, 3.0)
            f_split.extensions["last_seen_age_sec"] = 2.5
            adapter.observe_frame(f_split)
        with patch("time.monotonic", return_value=104.0):
            f104 = validate_telemetry_dict(adapter.transform(raw).model_dump(mode="json"))
            adapter.observe_frame(f104)
        self.assertEqual(adapter.curated_evasion.active_route_id, "underground_garage")
        self.assertEqual(adapter.curated_evasion._arrived_exposed_since_mono, 104.0)
        self.assertEqual(adapter.curated_evasion._compromised_until_mono, {})

        # Error meta is visible to downstream fresh_frame.
        err_raw = copy.deepcopy(raw)
        err_raw["meta"] = {"error": "bridge_down", "source_age_sec": 6.0}
        f_err = adapter.transform(err_raw)
        self.assertIsNotNone(f_err.meta)
        self.assertEqual(f_err.meta.error, "bridge_down")
        self.assertEqual(f_err.meta.source_age_sec, 6.0)
        hub = StateHub()
        asyncio.run(hub.ingest(f_err))
        self.assertIsNone(fresh_frame(hub, "gta5"))

        # _transform_flat also preserves valid meta and leaves absent meta as None.
        self.assertIsNone(adapter.transform({"wanted_level": 3}).meta)
        f_flat = adapter.transform({"wanted_level": 3, "meta": {"source_age_sec": 3.0, "error": "flat_err"}})
        self.assertIsNotNone(f_flat.meta)
        self.assertEqual(f_flat.meta.source_age_sec, 3.0)
        self.assertEqual(f_flat.meta.error, "flat_err")

    def test_n5_unpaired_transform_sample_key_includes_police_and_waypoint(self):
        base_raw = _mk_raw(SID, 300.0, -500.0, 32.0, wanted=3)
        base_raw["timestamp"] = 1700000000000
        for field, value in (
            ("nearby_police", [{"kind": "police", "x": 300.0, "y": -500.0, "z": 32.0, "dist": 5.0, "in_sight": True}]),
            ("waypoint", {"x": 999.0, "y": -999.0, "z": 30.0}),
        ):
            with self.subTest(field=field):
                adapter, _ = self._start(wanted=3, active=True)
                adapter.transform(base_raw)  # intentionally unpaired
                changed_raw = copy.deepcopy(base_raw)
                changed_raw[field] = value
                other_frame = Gta5Adapter(waypoint_dir=self.wp).transform(changed_raw)
                calls = []
                real_eval = adapter.curated_evasion.evaluate
                with patch.object(
                    adapter.curated_evasion,
                    "evaluate",
                    side_effect=lambda *a, **kw: (calls.append(1), real_eval(*a, **kw))[1],
                ):
                    adapter.observe_frame(other_frame)
                self.assertEqual(len(calls), 1)

    def test_n6_interrupted_zero_star_preserves_active_and_a2_still_clears(self):
        def feed(adapter, source, t, mode):
            with patch("time.monotonic", return_value=t):
                if mode == "unified":
                    frame = source if not isinstance(source, dict) else Gta5Adapter(waypoint_dir=self.wp).transform(source)
                else:
                    frame = adapter.transform(source)
                    if mode == "gateway":
                        frame = validate_telemetry_dict(frame.model_dump(mode="json"))
                adapter.observe_frame(frame)
                return frame

        for mode in ("native", "unified", "gateway"):
            for flag in ("telemetry_error", "telemetry_stale"):
                with self.subTest(mode=mode, flag=flag):
                    adapter, _ = self._start(wanted=3, active=True)
                    raw = _mk_raw(SID, 300.0, -500.0, 32.0, wanted=3)
                    f100 = feed(adapter, raw, 100.0, mode)
                    bad0 = f100.model_copy(deep=True) if mode == "unified" else copy.deepcopy(raw)
                    if mode == "unified":
                        bad0.extensions["wanted_level"] = 0
                        bad0.extensions[flag] = True
                    else:
                        bad0["player_status"]["wanted_level"] = 0
                        bad0[flag] = True
                    feed(adapter, bad0, 102.0, mode)
                    self.assertTrue(adapter.curated_evasion.active)

        # Normal wanted=0 missing z/heading/pose (no interruption flag) still clears immediately and never revives.
        for drop in ("z", "heading", "pose"):
            with self.subTest(a2_drop=drop):
                adapter, _ = self._start(wanted=3, active=True)
                raw = _mk_raw(SID, 300.0, -500.0, 32.0, wanted=3)
                zero = copy.deepcopy(raw)
                zero["player_status"]["wanted_level"] = 0
                if drop == "pose":
                    zero.pop("location", None)
                else:
                    zero["location"].pop(drop, None)
                feed(adapter, zero, 101.0, "native")
                self.assertFalse(adapter.curated_evasion.active)
                self.assertIsNone(adapter._curated_authorized_session)
                revived = feed(adapter, raw, 102.0, "native")
                self.assertFalse(adapter.curated_evasion.active)
                self.assertNotIn("proactive_voice_prompt", revived.extensions)


class TestAntigravityLoop1HttpRegressions(AioHTTPTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(self.temp.cleanup)
        self.wp_dir = Path(self.temp.name) / "wp"
        self.tts_texts: list[str] = []
        self.enterContext(patch("core.voice.CACHE_DIR", Path(self.temp.name) / "cache"))
        # Keep production DEFAULT_CURATED_ROUTES_PATH and isolate any local runtime hot override.
        self.enterContext(
            patch(
                "games.gta5.adapter.RUNTIME_CURATED_ROUTES_PATH",
                Path(self.temp.name) / "__no_runtime_curated_override__.json",
            )
        )
        self.adapter = Gta5Adapter(
            escape_route_path=Path(self.temp.name) / "route.json",
            escape_state_path=Path(self.temp.name) / "state.json",
            waypoint_dir=self.wp_dir,
        )
        self.hub = StateHub()
        llm = OpenAICompatibleLlmClient(
            LlmConfig(api_key="test", base_url="http://127.0.0.1:0"), TtsConfig(provider="legacy")
        )
        self.agent = LlmGuideAgent(
            FileKnowledgeEngine(),
            llm,
            Mock(spec=ScreenCaptureService),
            adapters={"gta5": self.adapter},
        )
        self.enterContext(patch("core.server.discover_push_adapters", return_value={"gta5": self.adapter}))
        app = create_app(hub=self.hub, guide_agent=self.agent, screen_capture=self.agent.screen_capture)

        async def tts(request):
            payload = await request.json()
            self.tts_texts.append(payload["text"])
            return web.Response(body=b"abcd", content_type="audio/pcm")

        app.router.add_post("/v1/tools/tts", tts)
        return app

    async def test_f2_first_zero_star_frame_preserves_mission_local_lock_l1_to_l3(self):
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            hud = HudAppController(app, str(self.client.make_url("/")).rstrip("/"), "gta5", pinned=True)

        async def send(wanted: int):
            raw = _mk_raw("af" * 16, -845.0, 159.0, 66.0, wanted=wanted, vehicle="On Foot")
            raw.update(
                active_mission_script="armenian3",
                is_mission_active=True,
                interior_id=0,
                timestamp=int(time.time() * 1000),
            )
            raw["location"]["zone_name"] = "Rockford Hills"
            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as resp:
                self.assertEqual(resp.status, 200)
            async with self.client.get("/api/v1/state/gta5") as resp:
                payload = await resp.json()
            hud._on_telemetry(payload)
            app.processEvents()
            return payload

        with patch.object(
            self.agent.llm_client, "chat", new=AsyncMock(side_effect=AssertionError("LLM must not be called"))
        ) as llm, patch.object(
            self.agent, "_capture", new=AsyncMock(return_value=None)
        ) as capture:
            await send(3)
            self.adapter.answer_question("带我去阿尔塔街施工隧道", self.hub.latest_frames["gta5"])
            await send(3)
            self.assertTrue(self.adapter.curated_evasion.active)
            first_zero = await send(0)
            self.assertFalse(self.adapter.curated_evasion.active)
            self.assertFalse(first_zero["extensions"].get("guide_objective_pending"))
            self.assertTrue(first_zero["extensions"].get("guidance_has_evidence"))
            self.assertTrue(bool(first_zero["extensions"].get("local_advisory")))
            self.assertNotIn("proactive_voice_prompt", first_zero["extensions"])
            hud._loop = asyncio.get_running_loop()
            try:
                for tier in ("L1", "L2", "L3"):
                    hud._handle_hotkey_action("progressive_guide")
                    await asyncio.sleep(0.05)
                    app.processEvents()
                    self.assertTrue(hud.hud._tier_badge.text().startswith(tier))
                    self.assertTrue((hud._cached_bundle or {}).get("lock_local"))
                self.assertEqual(llm.call_count, 0)
                self.assertEqual(capture.call_count, 0)
            finally:
                hud._loop = None
                hud.hud.hide()
                hud.collectibles_hud.hide()

    async def test_f3_http_post_reconstructed_recovery_frame_evaluates_once_and_suppresses_old_prompt(self):
        from aiohttp import WSMsgType

        self.agent.llm_client.config.base_url = str(self.client.make_url("/v1")).rstrip("/")
        raw = _mk_raw(SID, 300.0, -500.0, 32.0, wanted=3)
        raw["transport"] = "http_push"

        async def feed():
            raw["timestamp"] = int(time.time() * 1000)
            async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as resp:
                self.assertEqual(resp.status, 200)
            async with self.client.get("/api/v1/state/gta5") as resp:
                return await resp.json()

        await feed()
        wp_file = self.wp_dir / f"sgg-waypoint-{SID}.json"
        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json(dict(game_id="gta5", question="带我去阿尔塔街施工隧道", auto_screen=False, voice_id="tide"))
        async for msg in ws:
            if msg.type == WSMsgType.CLOSE:
                break
        await ws.close()
        data = json.loads(wp_file.read_text("utf-8"))
        wp_file.unlink()
        raw.update(waypoint_receipt="sent:" + data["id"], waypoint=dict(x=data["x"], y=data["y"], z=31.18))
        await feed()
        raw["location"].update(x=data["x"], y=data["y"], z=31.18)
        stage_ext = (await feed())["extensions"]
        self.assertIn("proactive_voice_prompt", stage_ext)

        router = self.adapter.curated_evasion
        real_evaluate = router.evaluate
        observed = []

        def record(*args, **kwargs):
            state = real_evaluate(*args, **kwargs)
            observed.append((router.sample_resumed, router.active_route_id, router.stage_index))
            return state

        gap = router._last_sample_mono + 12.0

        class Clock:
            def monotonic(self):
                return gap

        with patch.object(curated_evasion_module, "time", Clock()), patch.object(router, "evaluate", side_effect=record):
            restored = (await feed())["extensions"]

        self.assertEqual(observed, [(True, "underground_garage", 1)])
        self.assertNotIn("proactive_voice_prompt", restored)
        self.assertEqual(router._compromised_until_mono, {})
        self.assertFalse(wp_file.exists())

    async def test_n3_unified_first_zero_star_preserves_mission_nav_and_clears_stale_or_freeroam(self):
        async def post_json(payload):
            async with self.client.post("/api/v1/telemetry", json=payload) as resp:
                self.assertEqual(resp.status, 200)
            async with self.client.get("/api/v1/state/gta5") as resp:
                return await resp.json()

        raw3 = _mk_raw("af" * 16, -845.0, 159.0, 66.0, wanted=3, vehicle="On Foot")
        raw3.update(active_mission_script="armenian3", is_mission_active=True, interior_id=0, timestamp=int(time.time() * 1000))
        raw3["location"]["zone_name"] = "Rockford Hills"
        await post_json({"adapter_game_id": "gta5", "raw": raw3})
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.hub.latest_frames["gta5"])
        self.assertTrue(self.adapter.curated_evasion.active)

        clean_adapter = Gta5Adapter(waypoint_dir=self.wp_dir)
        raw0 = copy.deepcopy(raw3)
        raw0["player_status"]["wanted_level"] = 0
        raw0["timestamp"] = int(time.time() * 1000) + 1000
        u_frame = clean_adapter.transform(raw0)
        adv = clean_adapter.build_local_advisory(u_frame)
        if adv is not None:
            u_frame.extensions["local_advisory"] = adv.model_dump(exclude_none=True)
        self.assertIsNotNone(u_frame.extensions.get("hud_objective_nav"))
        st = await post_json(u_frame.model_dump(mode="json"))
        self.assertFalse(self.adapter.curated_evasion.active)
        self.assertTrue(st["extensions"].get("guidance_has_evidence"))
        self.assertTrue(bool(st["extensions"].get("local_advisory")))
        self.assertIsNotNone(st["extensions"].get("hud_objective_nav"))

        # Stale evasion_route_id on unified frame MUST still clear hud_objective_nav.
        await post_json({"adapter_game_id": "gta5", "raw": raw3})
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.hub.latest_frames["gta5"])
        u_stale = u_frame.model_copy(deep=True)
        u_stale.extensions["evasion_route_id"] = "underground_garage"
        st_stale = await post_json(u_stale.model_dump(mode="json"))
        self.assertIsNone(st_stale["extensions"].get("hud_objective_nav"))

        # Free-roam unified zero-star frame MUST still clear hud_objective_nav.
        await post_json({"adapter_game_id": "gta5", "raw": raw3})
        self.adapter.answer_question("带我去阿尔塔街施工隧道", self.hub.latest_frames["gta5"])
        raw_fr = _mk_raw("af" * 16, 300.0, -500.0, 32.0, wanted=0, vehicle="On Foot")
        raw_fr.update(active_mission_script="", is_mission_active=False, interior_id=0, timestamp=int(time.time() * 1000) + 2000)
        u_fr = Gta5Adapter(waypoint_dir=self.wp_dir).transform(raw_fr)
        st_fr = await post_json(u_fr.model_dump(mode="json"))
        self.assertIsNone(st_fr["extensions"].get("hud_objective_nav"))


if __name__ == "__main__":
    unittest.main()
