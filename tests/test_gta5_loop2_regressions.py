"""Exact Loop 2 counterexamples against production routes and isolated package trees."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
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

    def powershell(self, code):
        script = self.folder / "probe.ps1"
        script.write_text(code, encoding="utf-8-sig")
        return subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)], capture_output=True, text=True, errors="replace", cwd=ROOT)

    @staticmethod
    def quote(path):
        return "'" + str(path).replace("'", "''") + "'"

    def test_source_kit_repackage_removes_old_and_unknown_dll_preserves_settings(self):
        out = self.folder / "dist/plugins/gta5"
        (out / "bin/stale").mkdir(parents=True)
        (out / "bin/GTAVTelemetryServer.dll").write_bytes(b"old DLL")
        (out / "bin/stale/unknown.DLL").write_bytes(b"untrusted DLL")
        (out / "bin/build-manifest.json").write_text("{}")
        env = self.folder / "dist/.env"
        env.write_bytes(b"personal-settings")
        (out / "settings.json").write_bytes(b"personal-plugin-settings")
        # Execute the exact packaging function without requiring large local model files.
        script = ROOT / "tools/build_desktop_exe.ps1"
        code = f"$ErrorActionPreference='Stop'\n$t=$null; $e=$null\n$a=[System.Management.Automation.Language.Parser]::ParseFile({self.quote(script)},[ref]$t,[ref]$e)\nif ($e.Count) {{ throw 'parse failed' }}\n$f=$a.Find({{param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Copy-GtaPluginKit'}},$true)\nInvoke-Expression $f.Extent.Text\nCopy-GtaPluginKit {self.quote(out)}\nCopy-GtaPluginKit {self.quote(out)}\n"
        result = self.powershell(code)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(list(out.rglob("*.dll")), [])
        self.assertFalse((out / "bin/stale/unknown.DLL").exists())
        self.assertFalse((out / "bin/build-manifest.json").exists())
        self.assertEqual(env.read_bytes(), b"personal-settings")
        self.assertEqual((out / "settings.json").read_bytes(), b"personal-plugin-settings")
        for name in ("GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"):
            self.assertEqual(hashlib.sha256((out / name).read_bytes()).hexdigest(), hashlib.sha256((ROOT / "games/gta5/mod" / name).read_bytes()).hexdigest())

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


if __name__ == "__main__":
    unittest.main()
