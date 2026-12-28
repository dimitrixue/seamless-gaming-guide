"""Portable GTA route configuration must use the same runtime as the desktop."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / "build/test-tmp"
TMP.mkdir(parents=True, exist_ok=True)


class PortableGtaRuntimeTests(unittest.TestCase):
    def test_frozen_route_override_and_control_paths_use_portable_runtime(self):
        with tempfile.TemporaryDirectory(dir=TMP) as temporary:
            portable = Path(temporary).resolve()
            runtime = portable / "data/runtime"
            runtime.mkdir(parents=True)
            source = ROOT / "games/gta5/knowledge/curated_evasion_routes.json"
            document = json.loads(source.read_text("utf8"))
            document["routes"] = document["routes"][:1]
            (runtime / "curated_evasion_routes.json").write_text(json.dumps(document), "utf8")
            code = """
import json, sys
from pathlib import Path
sys.frozen = True
sys.executable = str(Path(sys.argv[1]) / 'portable.exe')
from core.runtime_paths import RUNTIME
from games.gta5.curated_evasion import CuratedEvasionRouter, RUNTIME_CURATED_ROUTES_PATH
from games.gta5.demo_routes import CUSTOM_ROUTE_PATH, CONTROL_STATE_PATH
assert RUNTIME_CURATED_ROUTES_PATH == RUNTIME / 'curated_evasion_routes.json'
assert CUSTOM_ROUTE_PATH == RUNTIME / 'long_stretch_escape_route.json'
assert CONTROL_STATE_PATH == RUNTIME / 'gta5_demo_route_state.json'
assert len(CuratedEvasionRouter().load_routes()) == 1
print('PASS: portable override loaded from external runtime')
"""
            result = subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(portable)],
                                    cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
