from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from core.server import HUB_KEY
from tests.sr2_legacy_http import create_sr2_app
from games.slime_rancher2.map_data import REGIONS
from games.slime_rancher2.pods import PODS, REGISTRATION
from tests.test_sr2_guide_map import GAME, IMAGE, sample_survey


class TestNearbyPods(unittest.IsolatedAsyncioTestCase):
    async def test_five_region_catalog_and_cross_region_ranking(self):
        counts = {region: sum(pod["region"] == region for pod in PODS) for region in REGIONS}
        self.assertEqual(counts, {
            "conservatory": 3, "ember-valley": 33, "rainbow-fields": 16,
            "starlight-strand": 31, "powderfall-bluffs": 24,
            "grey-labyrinth": 0,
        })
        self.assertEqual(sum(counts.values()), 107)
        self.assertTrue(all(pod["sources"][0]["url"] == "https://sr2interactivemap.com/" for pod in PODS))

    async def test_navigation_progress_profiles_and_reconnect(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            survey = sample_survey()
            survey.update(region="conservatory", targets=[])
            (directory / "conservatory.json").write_text(json.dumps(survey), encoding="utf-8")
            (directory / "conservatory.png").write_bytes(IMAGE)
            reference = copy.deepcopy(REGISTRATION)
            reference.update(base_image_sha256=sha256(IMAGE).hexdigest(), width=1000, height=800)
            reference["landmarks"] = [
                [lat, lon, x * 0.6, y * 0.6, role]
                for lat, lon, x, y, role in reference["landmarks"]
            ]
            progress_path = directory / "progress.sqlite3"
            frame = json.loads((GAME / "sample_snapshot.json").read_text(encoding="utf-8"))
            frame["player"]["position"] = {"x": 25, "y": 10, "z": 25}
            app = create_sr2_app(maps_dir=directory, progress_path=progress_path)
            with patch("games.slime_rancher2.pods.REGISTRATION", reference):
                async with TestClient(TestServer(app)) as client:
                    async def get(**params):
                        async with client.get("/sr2/pods", params=params) as response:
                            self.assertEqual(response.status, 200)
                            return await response.json()

                    async def snapshot(scene="environmentConservatoryFields"):
                        frame["capturedAtUtc"] = datetime.now(timezone.utc).isoformat()
                        frame["scene"]["name"] = scene
                        async with client.post("/v1/snapshot", json=frame) as response:
                            self.assertEqual(response.status, 200)

                    async def mark(pod_id, opened, profile="test-save"):
                        async with client.post(f"/sr2/pods/{pod_id}/progress", json={
                            "profile": profile, "opened": opened,
                        }) as response:
                            self.assertEqual(response.status, 200)
                            self.assertTrue((await response.json())["ok"])

                    self.assertEqual((await get())["status"], "unconfirmed_region")
                    await snapshot()
                    initial = await get(profile="test-save")
                    self.assertEqual(initial["status"], "ready")
                    self.assertEqual(len(initial["results"]), 3)
                    distances = [item["distance"] for item in initial["results"]]
                    self.assertEqual(distances, sorted(distances))
                    self.assertIsNone(initial["map"])
                    for item in initial["results"]:
                        self.assertEqual(item["progress"], "unknown")
                        self.assertNotIn("reward", item)
                        self.assertNotIn("sources", item)
                        self.assertNotIn("position", item)

                    selected = initial["results"][0]["id"]
                    method = await get(profile="test-save", pod=selected, level="approach")
                    self.assertEqual(len(method["results"]), 1)
                    self.assertNotIn("reward", method["results"][0])
                    self.assertEqual(method["map"]["targets"][0]["kind"], "area")
                    answer = await get(profile="test-save", pod=selected, level="walkthrough")
                    self.assertTrue(answer["results"][0]["reward"])
                    self.assertTrue(answer["results"][0]["sources"])
                    self.assertEqual(answer["map"]["targets"][0]["kind"], "point")

                    # A target to the player's east starts right, then moves left
                    # as the player turns south. Positive UI rotation is clockwise.
                    with patch("games.slime_rancher2.pods.candidate_position", return_value=(75, 25)):
                        for yaw, expected in ((0, 90), (90, 0), (180, -90), (270, -180), (359, 91)):
                            frame["player"]["yaw"] = yaw
                            await snapshot()
                            precise = (await get(pod=selected, level="walkthrough"))["results"][0]
                            self.assertAlmostEqual(precise["bearing_deg"], expected)
                            coarse = (await get(pod=selected))["results"][0]
                            self.assertEqual(coarse["bearing_deg"] % 45, 0)
                            self.assertEqual(coarse["bearing_precision"], "sector")
                        frame["player"]["yaw"] = None
                        await snapshot()
                        missing = (await get(pod=selected))["results"][0]
                        self.assertIsNone(missing["bearing_deg"])
                        self.assertIsNone(missing["direction"])
                    # At the target there is no meaningful directional arrow.
                    with patch("games.slime_rancher2.pods.candidate_position", return_value=(25, 25)):
                        frame["player"]["yaw"] = 0
                        await snapshot()
                        self.assertIsNone((await get(pod=selected))["results"][0]["bearing_deg"])

                    await mark(selected, True)
                    remaining = await get(profile="test-save")
                    self.assertNotIn(selected, [item["id"] for item in remaining["results"]])
                    self.assertTrue(remaining["results"])
                    self.assertNotEqual(remaining["results"][0]["id"], selected)
                    other_save = await get(profile="other-save")
                    self.assertEqual(len(other_save["results"]), 3)
                    visible = await get(profile="test-save", include_opened="1")
                    self.assertEqual(next(item for item in visible["results"] if item["id"] == selected)["progress"], "opened")
                    await mark(selected, False)
                    restored = await get(profile="test-save")
                    self.assertEqual(next(item for item in restored["results"] if item["id"] == selected)["progress"], "unopened")

                    connection = sqlite3.connect(progress_path)
                    try:
                        connection.executemany(
                            "INSERT INTO progress(profile, pod_id, opened) VALUES (?, ?, 1) "
                            "ON CONFLICT(profile, pod_id) DO UPDATE SET opened=1",
                            [("test-save", pod["id"]) for pod in PODS],
                        )
                        connection.commit()
                    finally:
                        connection.close()
                    self.assertEqual((await get(profile="test-save"))["status"], "all_opened")
                    for payload in ([], {"opened": "true"}, {"opened": True, "profile": ""}):
                        async with client.post(f"/sr2/pods/{selected}/progress", json=payload) as response:
                            self.assertEqual(response.status, 400)
                    async with client.post("/sr2/pods/missing/progress", json={"opened": True}) as response:
                        self.assertEqual(response.status, 400)
                    async with client.get("/sr2/pods?level=invalid") as response:
                        self.assertEqual(response.status, 400)

                    await snapshot("SystemCore")
                    self.assertEqual((await get())["status"], "unconfirmed_region")
                    await snapshot()
                    app[HUB_KEY].latest_frames["slime_rancher2"].timestamp = (
                        datetime.now(timezone.utc) - timedelta(seconds=20)
                    ).isoformat()
                    stale = await get(pod=selected, level="walkthrough")
                    self.assertIsNone(stale["map"])
                    self.assertEqual(stale["results"], [])
                    await snapshot()
                    self.assertEqual((await get(profile="other-save"))["status"], "ready")
                    frame["player"]["position"]["x"] = 101
                    await snapshot()
                    outside = await get(profile="other-save", level="approach")
                    self.assertEqual(outside["status"], "ready")
                    self.assertTrue(outside["map"]["extrapolated"])
                    self.assertTrue(all(item["outside_calibration"] for item in outside["results"]))
                    frame["player"]["position"]["x"] = 25

                # Persisted marks survive recreating the entire HTTP service.
                restarted = create_sr2_app(maps_dir=directory, progress_path=progress_path)
                async with TestClient(TestServer(restarted)) as client:
                    frame["capturedAtUtc"] = datetime.now(timezone.utc).isoformat()
                    async with client.post("/v1/snapshot", json=frame) as response:
                        self.assertEqual(response.status, 200)
                    async with client.get("/sr2/pods?profile=test-save") as response:
                        self.assertEqual((await response.json())["status"], "all_opened")
                    reference["base_image_sha256"] = "0" * 64
                    async with client.get("/sr2/pods?profile=other-save") as response:
                        self.assertEqual((await response.json())["status"], "reference_pending")
