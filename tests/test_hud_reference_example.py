from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from core.adapter_base import discover_manifests
from core.models import validate_telemetry_dict
from examples.hud_overlay_reference import build_demo_telemetry_frame, run_self_test


class TestHudReferenceExample(unittest.TestCase):
    def test_demo_telemetry_frames_valid_for_all_games(self) -> None:
        for game_id in sorted(discover_manifests()):
            frame_dict = build_demo_telemetry_frame(game_id, step=3, include_elite=True)
            frame = validate_telemetry_dict(frame_dict)
            self.assertEqual(frame.game_id, game_id)
            self.assertIsNotNone(frame.entities)
            self.assertTrue(frame.entities.nearby_interactables)
            self.assertTrue(frame.entities.nearby_hostiles)

    def test_reference_demo_self_test_passes(self) -> None:
        self.assertEqual(run_self_test(), 0)


if __name__ == "__main__":
    unittest.main()
