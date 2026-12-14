"""Regression checks for live guidance, per-game policy isolation and IPC."""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from core.advisory import build_local_advisory
from core.freshness import is_frame_fresh, telemetry_timeout
from core.poi_matcher import PoiEntry, SpatialAnchor, build_collectible_navigation, match_pois, resolve_anchor_state
from core.server import create_app
from games.slime_rancher2 import adapter, advisory, bridge
from games.slime_rancher2.tools import launch_live_guide as launcher
from tests.test_sr2_unified_integration import GAME, raw_frame


def live_frame():
    return adapter.SlimeRancher2Adapter().transform(raw_frame())


class PolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_timestamp_boundaries_and_offsets(self):
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for stamp in ("2025-12-31T23:59:57Z", "2026-01-01T08:00:02+08:00"):
            self.assertTrue(is_frame_fresh(stamp, 3, now=now))
        for stamp in (None, "invalid", "2026-01-01T00:00:00", "2026-01-01T00:00:02.001Z",
                      "2025-12-31T23:59:56.999Z"):
            self.assertFalse(is_frame_fresh(stamp, 3, now=now))
        self.assertEqual(telemetry_timeout({}), 5)
        self.assertIsNone(telemetry_timeout({"telemetry_timeout_sec": True}, default=None))

    async def test_default_guide_uses_three_second_manifest_window(self):
        frame = live_frame()
        async with TestClient(TestServer(create_app())) as client:
            frame.timestamp = (datetime.now(timezone.utc) - timedelta(seconds=2.5)).isoformat()
            self.assertTrue(bridge.fresh(frame.timestamp))
            self.assertIsNotNone(build_local_advisory(frame))
            await client.post("/api/v1/telemetry", json=frame.model_dump(mode="json"))
            response = await client.post("/api/v1/guide/progressive",
                                         json={"game_id": frame.game_id, "screen_mode": "never"})
            self.assertEqual((await response.json())["llm_metrics"]["source"], "local_advisory")
        frame.timestamp = (datetime.now(timezone.utc) - timedelta(seconds=3.1)).isoformat()
        self.assertFalse(bridge.fresh(frame.timestamp))
        self.assertIsNone(build_local_advisory(frame))

    def test_hook_failures_and_digits(self):
        frame = live_frame()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / frame.game_id
            folder.mkdir()
            (folder / "manifest.json").write_text('{"local_advisory":"policy2:guide3"}', encoding="utf-8")
            frame.timestamp = (datetime.now(timezone.utc) - timedelta(seconds=4)).isoformat()
            errors = [KeyError("private"), ZeroDivisionError()]
            def fail(*args, **kwargs):
                raise errors.pop()
            with patch("core.advisory.importlib.import_module", return_value=SimpleNamespace(guide3=fail)) as load:
                for kind in ("ZeroDivisionError", "KeyError"):
                    with self.assertLogs(level="WARNING") as logs:
                        self.assertIsNone(build_local_advisory(frame, games_dir=root))
                    self.assertIn(kind, logs.output[0])
                    self.assertNotIn("private", logs.output[0])
                load.assert_called_once_with(f"games.{frame.game_id}.policy2")
        with patch("core.advisory._load_hook", side_effect=ImportError), self.assertLogs(level="WARNING"):
            self.assertIsNone(build_local_advisory(live_frame()))

    def test_no_prompt_coupling_or_duplicate_recipe_text(self):
        frame = live_frame()
        self.assertIsNone(build_local_advisory(frame, "结合当前实时遥测与进度上下文，请分析天气"))
        result = build_local_advisory(frame, "喷气背包")
        cards = json.loads((GAME / "knowledge/cards.json").read_text(encoding="utf-8"))
        self.assertEqual(result.tiers["approach"].body,
                         next(c for c in cards if c["card_id"] == "jetpack")["hints"]["approach"])
        with patch.object(advisory, "catalog_entry", return_value={"regions": ["unknown"]}):
            self.assertIsNone(advisory.build_local_advisory(frame, "喷气背包"))

    def test_live_ids_must_be_present_and_nonblank(self):
        frame = live_frame()
        entity = frame.entities.nearby_interactables[0]
        frame.entities.nearby_interactables = [entity]
        poi = PoiEntry(poi_id="test", zone_id=frame.region.zone_id, name=entity.name, position=entity.position,
                       require_live_state=True)
        anchor = SpatialAnchor(poi_id="live", name=entity.name, position=entity.position, source="live_entity",
                               missing_is_collected=False)
        for identifier in (None, "", "  "):
            entity.id = poi.live_entity_id = anchor.entity_id = identifier
            frame.extensions["collection_updates"] = [{"id": identifier, "status": "collected"}]
            match = match_pois(frame, [poi])
            self.assertFalse(match.nearby_pois or match.triggered_pois)
            self.assertEqual(resolve_anchor_state(anchor, frame)["status"], "unknown")
        entity.id, poi.live_entity_id = 0, "0"
        self.assertEqual(match_pois(frame, [poi]).nearby_pois[0].poi_id, "test")
        entity.status = "opened"
        self.assertFalse(match_pois(frame, [poi]).nearby_pois)

    def test_observations_single_validation_and_schema_init(self):
        raw = raw_frame()
        commands = []
        connect = sqlite3.connect
        def traced(path):
            db = connect(path)
            db.set_trace_callback(commands.append)
            return db

        with TemporaryDirectory() as directory, patch("sqlite3.connect", side_effect=traced), patch.object(
                adapter, "pod_telemetry", wraps=adapter.pod_telemetry) as validate:
            store = bridge.ObservationStore(Path(directory) / "observations.db")
            frame, pods = adapter.SlimeRancher2Adapter().transform_with_observations(raw)
            for _ in range(2):
                store.record(frame.extensions["save_key"], frame.extensions["unity_scene"], pods)
            self.assertEqual(validate.call_count, 1)
            self.assertEqual(sum(sql.startswith("CREATE TABLE") for sql in commands), 1)
            self.assertNotIn("treasure_pods", frame.extensions)
            raw["treasurePods"]["capturedAtUtc"] = "2000-01-01T00:00:00Z"
            self.assertIsNone(adapter.SlimeRancher2Adapter().transform_with_observations(raw)[1])

    def test_launcher_diagnostics_and_log_rotation(self):
        with TemporaryDirectory() as directory, patch.object(launcher, "RUNTIME", Path(directory)), patch.object(
                launcher, "LOG_LIMIT", 5):
            with launcher.open_log("server") as log:
                log.write("12345")
            with launcher.open_log("server") as log:
                log.write("ok")
            path = launcher.log_path("server")
            self.assertEqual(path.read_text(), "ok")
            self.assertEqual(path.with_suffix(".log.1").read_text(), "12345")
            status = {"connected_games": {"slime_rancher2": {"connected": True, "hz": 2}}}
            with patch.object(launcher, "server_status", return_value=status), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(launcher.launch(SimpleNamespace(check=True, snapshot=Path(directory) / "missing")), 0)
            data = json.loads(out.getvalue())
            self.assertTrue(data["connected"])
            self.assertFalse(data["snapshot_fresh"])
            self.assertEqual(data["logs"]["server"], str(path))

    def test_startup_shims_delegate(self):
        for file in ("overlay.ps1", "watch-assistant.ps1"):
            text = (GAME / file).read_text(encoding="utf-8-sig")
            self.assertIn("start-assistant.ps1", text)
            self.assertIn("-Python $Python", text)
            self.assertNotIn("Start-Process", text)


class HudReviewTests(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from core import hud_overlay as ui
        self.app = ui.QApplication.instance() or ui.QApplication([])
        self.enterContext(patch.object(ui.HudAppController, "_setup_tray"))
        self.enterContext(patch.object(ui.Win32HotkeyManager, "reload", return_value={}))
        self.enterContext(patch.object(ui, "_set_win32_clickthrough"))
        self.enterContext(patch.object(ui, "find_game_window_rect", return_value=None))
        self.ctl = ui.HudAppController(self.app, "http://127.0.0.1:17890")
        self.addCleanup(self.app.removeNativeEventFilter, self.ctl.hotkey_mgr)
        self.addCleanup(self.ctl.shutdown)

    def test_expiry_without_game_and_normal_zone_switch(self):
        ctl = self.ctl
        ctl._expire_frame()
        self.assertIsNone(ctl._active_game_id)
        ctl._handle_hotkey_action("toggle_hud")
        self.assertIn("等待游戏", ctl.hud._body_label.text())
        ctl._handle_hotkey_action("toggle_hud")
        frame = live_frame()
        ctl._on_telemetry(frame.model_dump(mode="json"))
        frame.region.zone_id = "ember-valley"
        ctl._on_telemetry(frame.model_dump(mode="json"))
        self.assertTrue(ctl._context_changed)
        ctl._handle_hotkey_action("toggle_hud")
        self.assertFalse(ctl._context_changed)
        self.assertNotIn("进入存档", ctl.hud._body_label.text())
        ctl._handle_hotkey_action("toggle_hud")
        ctl._handle_hotkey_action("toggle_hud")
        self.assertTrue(ctl.hud.isVisible())
        ctl.quick_ask.set_include_screen(True)
        self.assertTrue(ctl.quick_ask._screen_chk.isChecked())

    def test_late_results_after_hide_expiry_and_switch(self):
        ctl = self.ctl
        frame = live_frame()
        ctl._on_telemetry(frame.model_dump(mode="json"))
        bundle = build_local_advisory(frame).bundle(frame)
        old = ctl._begin_request()
        ctl.hud.show_loading("direction", "loading")
        ctl._handle_hotkey_action("toggle_hud")
        self.assertFalse(ctl._request_in_flight)
        newer = ctl._begin_request()
        self.assertGreater(newer, old)
        ctl.ask_failed.emit("late", old)
        ctl.bundle_finished.emit(bundle, old)
        self.assertTrue(ctl._request_in_flight)
        self.assertIsNone(ctl._cached_bundle)
        ctl.bundle_finished.emit(bundle, newer)
        self.assertEqual(ctl._cached_bundle, bundle)
        ctl.ask_finished.emit({}, old)
        self.assertEqual(ctl._cached_bundle, bundle)
        pending = ctl._begin_request()
        frame.extensions["context_epoch"] = "next"
        ctl._on_telemetry(frame.model_dump(mode="json"))
        ctl.bundle_finished.emit(bundle, pending)
        self.assertIsNone(ctl._cached_bundle)
        pending = ctl._begin_request()
        ctl._expire_frame()
        ctl.ask_failed.emit("late", pending)
        self.assertFalse(ctl.hud.isVisible())

    def test_collection_status_needs_explicit_completion(self):
        panel = self.ctl.collectibles_hud
        frame = live_frame()
        frame.entities.nearby_interactables.clear()
        panel.render_snapshot(build_collectible_navigation(frame, []))
        self.assertIn("未检测到", panel._list_label.text())
        frame.extensions["collection_zone_complete"] = True
        panel.render_snapshot(build_collectible_navigation(frame, []))
        self.assertIn("全部清空", panel._list_label.text())
        frame.capabilities.entities = False
        panel.render_snapshot(build_collectible_navigation(frame, []))
        self.assertNotIn("全部清空", panel._list_label.text())
