from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from games.gta5.adapter import Gta5Adapter
from games.gta5.tools.demo_replay import ACT_ORDER, build_demo_acts, run_self_test


class TestGta5DemoReplay(unittest.TestCase):
    def test_all_demo_acts_transform_cleanly_through_real_adapter(self) -> None:
        acts = build_demo_acts()
        self.assertEqual(tuple(acts.keys()), ACT_ORDER)
        for act_id in ACT_ORDER:
            adapter = Gta5Adapter()
            for step in acts[act_id].steps:
                frame = adapter.transform(step.raw_frame)
                self.assertEqual(frame.game_id, "gta5")
                self.assertIsNotNone(frame.pose)
                self.assertIsNotNone(frame.region)

    def test_demo_replay_end_to_end_self_test(self) -> None:
        self.assertEqual(run_self_test(), 0)


if __name__ == "__main__":
    unittest.main()
