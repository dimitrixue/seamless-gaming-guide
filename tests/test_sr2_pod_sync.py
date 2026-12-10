from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from games.slime_rancher2.adapter import SlimeRancher2Adapter
from games.slime_rancher2.bridge import create_sr2_app
from games.slime_rancher2.pods import PODS, PodProgress, active_profile, live_pod_records, match_game_pods
from tests.test_sr2_guide_map import GAME, IMAGE, sample_survey
import json


def snapshot(save="test-save", opened=True):
    data = json.loads((GAME / "sample_pod_snapshot.json").read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc).isoformat()
    data.update(saveId=save, capturedAtUtc=now)
    data["treasurePods"].update(saveId=save, capturedAtUtc=now)
    data["treasurePods"]["items"][0]["opened"] = opened
    return data


class TestPodSync(unittest.TestCase):
    def test_optional_protocol_validation_and_freshness(self):
        adapter = SlimeRancher2Adapter()
        raw = snapshot()
        frame = adapter.from_plugin(raw)
        self.assertTrue(frame.capabilities.treasure_pods)
        self.assertNotIn("test-save", json.dumps(frame.model_dump()))
        self.assertEqual(len(live_pod_records(frame)), 2)
        frame.extensions["treasure_pods"]["captured_at"] = (datetime.now(timezone.utc) - timedelta(seconds=6)).isoformat()
        self.assertIsNone(live_pod_records(frame))
        legacy = json.loads((GAME / "sample_snapshot.json").read_text(encoding="utf-8"))
        frame = adapter.from_plugin(legacy)
        self.assertFalse(frame.capabilities.treasure_pods)
        self.assertIsNone(live_pod_records(frame))
        for mutate in (
            lambda d: d["treasurePods"].update(saveId="other-save"),
            lambda d: d["treasurePods"].update(capturedAtUtc="invalid"),
            lambda d: d["treasurePods"]["items"][0].update(opened="false"),
            lambda d: d["treasurePods"]["items"].append(d["treasurePods"]["items"][0]),
            lambda d: d["treasurePods"]["items"][0].update(position={"x": float("nan"), "y": 0, "z": 0}),
            lambda d: d.update(saveId=[]),
        ):
            invalid = snapshot()
            mutate(invalid)
            with self.assertRaises(ValueError):
                adapter.from_plugin(invalid)

    def test_binding_requires_unique_blueprint_and_location(self):
        with TemporaryDirectory() as folder:
            progress = PodProgress(Path(folder) / "progress.sqlite3")
            pod = copy.deepcopy(PODS[0])
            pod.pop("game_id")
            positions = {pod["id"]: (500, 500)}
            row = {"game_id": "observed-id", "opened": False, "blueprint": "FlagMeat",
                   "position": {"x": 501, "y": 30, "z": 500}}
            self.assertEqual(match_game_pods([pod], [{**row, "blueprint": "WrongReward"}], positions, progress, "A"), {})
            self.assertEqual(match_game_pods([pod], [{**row, "position": {"x": 800, "y": 30, "z": 500}}], positions, progress, "A"), {})
            self.assertEqual(match_game_pods([pod], [row, {**row, "game_id": "ambiguous"}], positions, progress, "A"), {})
            self.assertEqual(match_game_pods([pod], [row], positions, progress, "A"), {pod["id"]: "unopened"})
            # Unloaded object: still identified by its previously established ID.
            unloaded = {**row, "opened": True, "position": None, "blueprint": None}
            progress = PodProgress(progress.path)
            self.assertEqual(match_game_pods([pod], [unloaded], positions, progress, "A"), {pod["id"]: "opened"})
            self.assertEqual(match_game_pods([pod], [unloaded], positions, progress, "B"), {})
            self.assertEqual(match_game_pods([pod], [], positions, progress, "A"), {})


class TestPodSyncHTTP(unittest.IsolatedAsyncioTestCase):
    async def test_auto_filter_save_switch_correction_and_disconnect(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            survey = sample_survey()
            survey.update(region="conservatory", targets=[])
            (directory / "conservatory.json").write_text(json.dumps(survey), encoding="utf-8")
            (directory / "conservatory.png").write_bytes(IMAGE)
            app = create_sr2_app(relay=False, maps_dir=directory, progress_path=directory / "progress.sqlite3")
            raw = snapshot()
            raw["player"]["position"] = {"x": 25, "y": 10, "z": 25}
            with patch("games.slime_rancher2.pods.reference_transform", return_value=[]), patch(
                "games.slime_rancher2.pods.candidate_position", return_value=(30, 30)
            ):
                async with TestClient(TestServer(app)) as client:
                    async def send(data):
                        data["capturedAtUtc"] = datetime.now(timezone.utc).isoformat()
                        async with client.post("/v1/snapshot", json=data) as response:
                            self.assertEqual(response.status, 200)

                    async def get(**params):
                        async with client.get("/sr2/pods", params=params) as response:
                            self.assertEqual(response.status, 200)
                            return await response.json()

                    async def mark(profile, **payload):
                        return await client.post(f"/sr2/pods/{PODS[0]['id']}/progress", json={"profile": profile, **payload})

                    await send(raw)
                    result = await get()
                    profile_a = result["profile"]
                    self.assertTrue(result["sync"]["automatic_profile"])
                    self.assertEqual(result["sync"]["matched"], 2)
                    self.assertNotIn(PODS[0]["id"], [r["id"] for r in result["results"]])
                    self.assertEqual(next(r for r in result["results"] if r["id"] == PODS[2]["id"])["progress"], "unknown")
                    visible = await get(include_opened="1")
                    self.assertEqual(next(r for r in visible["results"] if r["id"] == PODS[0]["id"])["progress_source"], "game")
                    async with await mark(profile_a, opened=False) as response:
                        self.assertEqual(response.status, 200)
                    corrected = await get()
                    self.assertEqual(next(r for r in corrected["results"] if r["id"] == PODS[0]["id"])["progress_source"], "manual")
                    async with await mark(profile_a, reset=True) as response:
                        self.assertEqual(response.status, 200)
                    self.assertNotIn(PODS[0]["id"], [r["id"] for r in (await get())["results"]])

                    other = snapshot("second-save", opened=False)
                    other["player"]["position"] = raw["player"]["position"]
                    await send(other)
                    self.assertNotEqual((await get())["profile"], profile_a)
                    self.assertEqual(next(r for r in (await get())["results"] if r["id"] == PODS[0]["id"])["progress"], "unopened")
                    async with await mark(profile_a, opened=True) as response:
                        self.assertEqual(response.status, 409)
                    # The first save's state cannot leak into another save or a missing record.
                    other["treasurePods"]["items"] = []
                    await send(other)
                    self.assertTrue(all(r["progress"] == "unknown" for r in (await get())["results"]))
                    await send(raw)
                    self.assertNotIn(PODS[0]["id"], [r["id"] for r in (await get())["results"]])
                    raw["treasurePods"]["capturedAtUtc"] = (datetime.now(timezone.utc) - timedelta(seconds=6)).isoformat()
                    await send(raw)
                    expired = await get()
                    self.assertEqual(expired["sync"]["status"], "unavailable")
                    self.assertTrue(all(r["progress_source"] == "unknown" for r in expired["results"]))
