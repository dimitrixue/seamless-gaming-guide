"""Exercise desktop IPC entirely inside a disposable fake user profile."""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from core.file_bridge import bridge_file_candidates, bridge_temp_dir
from core.waypoint_picker import write_waypoint_coords
from games.gta5.adapter import Gta5Adapter
from games.gta5.evasion_copilot import gtav_commands_path, request_mission_evasion_waypoint
from games.gta5.tools import launch_live_guide, record_escape_route


class DesktopBridgeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)))
        self.launcher = root / "launcher"
        self.desktop = root / "Local" / "Temp"
        self.custom = root / "custom"
        for directory in (self.launcher, self.desktop, self.custom):
            directory.mkdir(parents=True)
        self.registry = MagicMock(REG_SZ=1, REG_EXPAND_SZ=2)
        self.registry.QueryValueEx.return_value = ("%LOCALAPPDATA%/Temp", 2)
        self.enterContext(patch("core.file_bridge.winreg", self.registry))
        self.enterContext(patch.dict(os.environ, TMP=str(self.launcher), TEMP=str(self.launcher),
                                     TMPDIR=str(self.launcher), LOCALAPPDATA=str(self.desktop.parent)))
        self.enterContext(patch.object(tempfile, "tempdir", None))
        self.assertEqual(Path(tempfile.gettempdir()), self.launcher)

    def test_picker_and_evasion_replace_one_desktop_request(self):
        session = "a" * 32
        path = self.desktop / f"sgg-waypoint-{session}.json"
        path.write_text("stale", encoding="utf-8")
        for write, mission in ((write_waypoint_coords, False), (request_mission_evasion_waypoint, True)):
            with self.subTest(mission=mission):
                before = time.time_ns() // 1_000_000
                token = write(session, 17.593, -1213.207)
                payload = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual((payload["session"], payload["id"]), (session, token))
                self.assertEqual((payload["x"], payload["y"]), (17.593, -1213.207))
                self.assertTrue(payload["explicit_request"])
                self.assertIs(payload.get("allow_mission", False), mission)
                self.assertLessEqual(before, payload["created_ms"])
                self.assertLessEqual(payload["created_ms"], time.time_ns() // 1_000_000)
                self.assertEqual(list(self.desktop.iterdir()), [path])
                self.assertEqual(list(self.launcher.iterdir()), [])

    def test_injected_directories_never_consult_desktop_settings(self):
        with patch("core.waypoint_picker.tempfile.gettempdir", return_value=str(self.custom)):
            write_waypoint_coords("a" * 32, 1, 2)
            request_mission_evasion_waypoint("b" * 32, 1, 2)
        request_mission_evasion_waypoint("c" * 32, 1, 2, waypoint_dir=self.custom)
        self.registry.OpenKey.assert_not_called()
        self.assertEqual(len(list(self.custom.glob("sgg-waypoint-*.json"))), 3)
        self.assertEqual(list(self.desktop.iterdir()), [])
        self.assertEqual(list(self.launcher.iterdir()), [])

    def test_windows_tmp_precedence_and_fallbacks(self):
        self.registry.QueryValueEx.side_effect = lambda key, name: (
            str(self.custom if name == "TMP" else self.desktop), 1)
        self.assertEqual(gtav_commands_path(), self.custom / "gtav_ai_commands.json")
        self.registry.QueryValueEx.side_effect = [FileNotFoundError(), (str(self.custom), 1)]
        self.assertEqual(bridge_temp_dir(tempfile.gettempdir()), self.custom)
        self.registry.OpenKey.side_effect = PermissionError()
        self.assertEqual(bridge_temp_dir(tempfile.gettempdir()), self.desktop)
        with patch.dict(os.environ, LOCALAPPDATA=""):
            self.assertEqual(bridge_temp_dir(tempfile.gettempdir()), self.launcher)
        with patch("core.file_bridge.winreg", None):
            self.assertEqual(bridge_file_candidates("sample"), (self.launcher / "sample",))

    def test_legacy_telemetry_and_route_recording_share_desktop_path(self):
        filename = "gtav_ai_telemetry.json"
        (self.launcher / filename).write_text("{}", encoding="utf-8")
        self.assertEqual(Gta5Adapter().read_raw(), {})
        raw = {"location": {"x": 1, "y": 2, "z": 3}}
        (self.desktop / filename).write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(Gta5Adapter().read_raw(), raw)
        self.assertTrue(launch_live_guide._has_fresh_legacy_telemetry())
        with patch("urllib.request.urlopen", side_effect=OSError()):
            self.assertEqual(record_escape_route.read_live_position(), (1, 2, 3))
