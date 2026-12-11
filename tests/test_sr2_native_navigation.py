from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aiohttp.test_utils import TestClient, TestServer

from core.server import HUB_KEY
from games.slime_rancher2.bridge import create_sr2_app
from games.slime_rancher2.pods import PODS
from tests.test_sr2_guide_map import GAME


class TestNativeNavigation(unittest.IsolatedAsyncioTestCase):
    async def test_ember_navigation_without_a_terrain_map(self):
        catalog = [pod for pod in PODS if pod["region"] == "ember-valley"]
        native = [pod for pod in catalog if pod.get("world_position")]
        self.assertEqual(len(catalog), 33)
        self.assertEqual(len(native), 27)
        chosen = next(pod for pod in native if pod["id"] == "ember-valley-pod-24")
        raw = json.loads((GAME / "sample_pod_snapshot.json").read_text(encoding="utf-8"))
        raw["scene"]["name"] = "environmentGorge"
        position = chosen["world_position"]
        raw["player"]["position"] = {"x": position["x"] - 10, "y": position["y"] - 5, "z": position["z"]}
        raw["player"]["yaw"] = 0
        raw["treasurePods"]["items"] = [{
            "gameId": pod["game_id"], "opened": False, "blueprintName": None, "position": None,
        } for pod in native]
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            app = create_sr2_app(relay=False, maps_dir=directory, progress_path=directory / "progress.sqlite3")
            async with TestClient(TestServer(app)) as client:
                async def send():
                    now = datetime.now(timezone.utc).isoformat()
                    raw["capturedAtUtc"] = now
                    raw["treasurePods"]["capturedAtUtc"] = now
                    async with client.post("/v1/snapshot", json=raw) as response:
                        self.assertEqual(response.status, 200)

                async def get(**params):
                    async with client.get("/sr2/pods", params=params) as response:
                        self.assertEqual(response.status, 200)
                        return await response.json()

                await send()
                hints = await get()
                self.assertEqual(hints["status"], "ready")
                self.assertEqual(hints["results"][0]["id"], chosen["id"])
                self.assertEqual(hints["results"][0]["distance"], 10)
                self.assertEqual(hints["results"][0]["bearing_deg"], 90)
                self.assertEqual(hints["results"][0]["progress_source"], "game")
                self.assertEqual(hints["sync"]["matched"], 27)
                self.assertEqual(hints["coverage"], {"catalog": 33, "positioned": 27})
                self.assertIsNone(hints["map"])
                self.assertNotIn("reward", hints["results"][0])
                self.assertTrue(all(pod["id"].startswith("ember-valley-") for pod in hints["results"]))

                area = await get(pod=chosen["id"], level="approach")
                self.assertEqual(area["map"]["kind"], "compass")
                self.assertIsNone(area["map"]["image"])
                self.assertEqual(area["map"]["targets"][0]["kind"], "area")
                answer = await get(pod=chosen["id"], level="walkthrough")
                self.assertEqual(answer["map"]["targets"][0]["kind"], "point")
                self.assertEqual(answer["map"]["player"], [0.5, 0.5])
                self.assertEqual(answer["results"][0]["height_delta"], 5)
                async with client.get("/sr2/map/current") as response:
                    self.assertEqual((await response.json())["map"]["kind"], "compass")

                # Opening the real-ID target hides it without relying on any image.
                next(row for row in raw["treasurePods"]["items"] if row["gameId"] == chosen["game_id"])["opened"] = True
                await send()
                self.assertNotIn(chosen["id"], [row["id"] for row in (await get())["results"]])
                self.assertEqual((await get(pod=chosen["id"]))["status"], "all_opened")
                missing = next(pod for pod in catalog if not pod.get("world_position"))
                self.assertEqual((await get(pod=missing["id"]))["status"], "positions_pending")

                # A stale frame or unsupported scene cannot produce navigation.
                app[HUB_KEY].latest_frames["slime_rancher2"].timestamp = (datetime.now(timezone.utc) - timedelta(seconds=20)).isoformat()
                self.assertEqual((await get())["results"], [])
                raw["scene"]["name"] = "SystemCore"
                await send()
                self.assertEqual((await get())["results"], [])
