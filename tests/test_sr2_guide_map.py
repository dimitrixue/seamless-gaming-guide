from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from aiohttp.test_utils import TestClient, TestServer

from games.slime_rancher2.bridge import create_sr2_app
from games.slime_rancher2.guide import CATALOG, search
from games.slime_rancher2.map_data import Calibration, MapSurvey, TARGETS

GAME = Path(__file__).resolve().parents[1] / "games" / "slime_rancher2"
# Synthetic PNG header and coordinates. Live map files are collected separately.
IMAGE = bytes.fromhex("89504e470d0a1a0a0000000d49484452000003e800000320")


def position(x, z, y=10):
    return {"x": x, "y": y, "z": z}


def sample_survey():
    coordinates = [
        (0, 0), (0, 100), (100, 0), (100, 100), (0, 50), (50, 0),
        (25, 25), (45, 68), (70, 40),
    ]
    return {
        "region": "ember-valley",
        "game_version": "test",
        "width": 1000,
        "height": 800,
        "image_sha256": sha256(IMAGE).hexdigest(),
        "anchors": [
            {
                "id": f"a-{index}",
                "position": position(x, z),
                "image": [0.2 + 0.002 * x + 0.001 * z, 0.8 - 0.004 * z + 0.001 * x],
                "role": "fit" if index < 6 else "check",
            }
            for index, (x, z) in enumerate(coordinates)
        ],
        "targets": [
            {"id": "radiant-ore-search", "positions": [position(20, 22), position(30, 22), position(20, 32)],
             "evidence": "sample only", "floor_y": [0, 20]},
            {"id": "powderfall-gate-entry", "positions": [position(20, 22)], "evidence": "sample only"},
            {"id": "powderfall-gate-effect", "positions": [position(30, 22)], "evidence": "sample only"},
        ],
    }


class TestSR2Guide(unittest.TestCase):
    def test_named_questions_and_material_links(self):
        by_id = {entry["id"] for entry in CATALOG}
        self.assertEqual(len(by_id), len(CATALOG))
        for card in CATALOG:
            for target in card.get("map_targets", []):
                self.assertIn(target, TARGETS)
            for material in card.get("materials", []):
                if material.get("guide_id"):
                    self.assertIn(material["guide_id"], by_id)
        examples = (
            ("喷气背包怎么做", "jetpack"), ("Radiant Ore 在哪？", "radiant-ore"),
            ("哪里有阳光树液", "sun-sap"), ("石像门打不开", "powderfall-statues"),
            ("矿石吸不动", "resource-harvester"), ("荧光结晶怎么拿", "phosphor-plort"),
            ("丝滑沙在哪", "silky-sand"), ("奇异钻石怎么挖", "strange-diamond"),
            ("找不到蛋黄史莱姆", "yolky-slime"), ("刚打开了一个柱子", "activated-pillar"),
        )
        for question, expected in examples:
            with self.subTest(question=question):
                self.assertEqual(search(question, "any", "direction", None)[0]["id"], expected)

    def test_calibration_rejects_a_shifted_check_anchor(self):
        data = sample_survey()
        fit = Calibration(MapSurvey.model_validate(data))
        self.assertAlmostEqual(fit.marker(MapSurvey.model_validate(data).anchors[6].position)[0], 0.275)
        data["anchors"][6]["image"][0] += 0.08
        with self.assertRaisesRegex(ValueError, "Maximum calibration error"):
            Calibration(MapSurvey.model_validate(data))


class TestSR2MapEndpoints(unittest.IsolatedAsyncioTestCase):
    async def test_live_map_scope_and_progressive_hints(self):
        with TemporaryDirectory() as folder:
            directory = Path(folder)
            (directory / "ember-valley.json").write_text(json.dumps(sample_survey()), encoding="utf-8")
            image = directory / "ember-valley.png"
            image.write_bytes(IMAGE)
            app = create_sr2_app(relay=False, maps_dir=directory)
            from core.server import HUB_KEY
            hub = app[HUB_KEY]
            frame = json.loads((GAME / "sample_snapshot.json").read_text(encoding="utf-8"))
            async with TestClient(TestServer(app)) as client:
                async def get(path):
                    async with client.get(path) as response:
                        self.assertEqual(response.status, 200)
                        return await response.json()

                async def snapshot(scene="environmentGorge", y=10):
                    frame["capturedAtUtc"] = datetime.now(timezone.utc).isoformat()
                    frame["scene"]["name"] = scene
                    frame["player"]["position"] = position(25, 25, y)
                    async with client.post("/v1/snapshot", json=frame) as response:
                        self.assertEqual(response.status, 200)

                ore = "/sr2/map/radiant-ore?level=approach"
                self.assertEqual((await get(ore))["map"]["status"], "unconfirmed_region")
                self.assertEqual((await get("/sr2/map/current"))["map"]["status"], "unconfirmed_region")
                await snapshot()
                current = (await get("/sr2/map/current"))["map"]
                self.assertEqual(current["status"], "ready")
                self.assertAlmostEqual(current["player"][0], 0.275)
                self.assertEqual(current["targets"], [])
                self.assertEqual(current["links"], [])
                self.assertIsNone((await get("/sr2/map/radiant-ore"))["map"])
                result = (await get(ore))["map"]
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["targets"][0]["kind"], "area")
                self.assertAlmostEqual(result["player"][0], 0.275)
                async with client.get(result["image"]) as response:
                    self.assertEqual(await response.read(), IMAGE)

                gate = "/sr2/map/powderfall-statues?level="
                self.assertIsNone((await get(gate + "walkthrough"))["map"])
                self.assertEqual((await get(gate + "approach&confirmed=1"))["map"]["targets"], [])
                self.assertEqual(
                    (await get(gate + "walkthrough&confirmed=1"))["map"]["links"],
                    [["powderfall-gate-entry", "powderfall-gate-effect"]],
                )

                recipe = (await get("/sr2/search?entry=jetpack&level=approach"))["results"][0]
                self.assertIn("radiant-ore", [material["guide_id"] for material in recipe["materials"]])
                self.assertEqual((await get("/sr2/search?entry=radiant-ore"))["results"][0]["materials"], [])
                gate_card = (await get("/sr2/search?entry=powderfall-statues&level=walkthrough"))["results"][0]
                self.assertIn("confirmation", gate_card)
                self.assertNotIn("materials", gate_card)

                await snapshot(y=40)
                self.assertEqual((await get(ore))["map"]["status"], "target_pending")
                await snapshot(scene="SystemCore")
                self.assertEqual((await get(ore))["map"]["status"], "unconfirmed_region")
                self.assertEqual((await get("/sr2/map/current"))["map"]["status"], "unconfirmed_region")
                await snapshot()
                stale = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
                hub.latest_frames["slime_rancher2"].timestamp = stale
                self.assertEqual((await get(ore))["map"]["status"], "unconfirmed_region")
                self.assertEqual((await get("/sr2/map/current"))["map"]["status"], "unconfirmed_region")
                async with client.get(result["image"]) as response:
                    self.assertEqual(response.status, 404)

                await snapshot()
                image.write_bytes(IMAGE + b"changed")
                self.assertEqual((await get(ore))["map"]["status"], "survey_pending")
