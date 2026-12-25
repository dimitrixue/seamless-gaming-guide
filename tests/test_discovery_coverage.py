from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from aiohttp.test_utils import AioHTTPTestCase, TestClient, TestServer

from core.coverage import build_coverage_report
from core.discovery import DiscoveryRecorder, load_discovery
from core.knowledge import FileKnowledgeEngine
from core.server import create_app
from games.re4_remake.adapter import Re4RemakeAdapter


def _make_re4_raw(
    *,
    timestamp: str,
    chapter: int,
    stage_id: str,
    stage_name: str,
    purpose_id: int,
    purpose_text: str,
    pos: tuple[float, float, float] = (-100.0, 0.5, -20.0),
    enemies: list[dict] | None = None,
    items: list[dict] | None = None,
) -> dict:
    return {
        "timestamp": timestamp,
        "stage_id": stage_id,
        "stage_name": stage_name,
        "position": {"x": pos[0], "y": pos[1], "z": pos[2]},
        "heading_yaw_deg": 0.0,
        "campaign": {"chapter_number": chapter, "difficulty_label": "标准"},
        "objective": {"purpose_id": purpose_id, "purpose_text": purpose_text},
        "nearby_enemies": enemies or [],
        "world_items": {"nearby_items": items or []},
    }


class TestDiscoveryAndCoverage(unittest.TestCase):
    def test_recorder_persistence_and_cross_session_merge(self) -> None:
        adapter = Re4RemakeAdapter()
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            rec1 = DiscoveryRecorder(out_dir=out_dir, flush_interval_sec=60.0)
            f1 = adapter.transform(
                _make_re4_raw(
                    timestamp="2026-11-28T23:00:00Z",
                    chapter=1,
                    stage_id="40200",
                    stage_name="st40_200",
                    purpose_id=1104,
                    purpose_text="应对袭击",
                    pos=(-100.0, 0.5, -20.0),
                    enemies=[
                        {
                            "kind_id": 200003,
                            "kind_name": "ch1_d1z1",
                            "position": {"x": -95.0, "y": 0.5, "z": -18.0},
                            "distance": 5.4,
                            "health": 2500,
                            "max_health": 2500,
                            "is_dead": False,
                            "is_alert": True,
                        }
                    ],
                    items=[
                        {
                            "item_id": 274995456,
                            "name": "W-870 霰弹枪",
                            "count": 1,
                            "stage_id": 40200,
                            "distance": 12.0,
                            "position": {"x": -96.0, "y": 4.2, "z": -5.0},
                        }
                    ],
                )
            )
            f2 = adapter.transform(
                _make_re4_raw(
                    timestamp="2026-11-28T23:00:02Z",
                    chapter=1,
                    stage_id="40200",
                    stage_name="st40_200",
                    purpose_id=1104,
                    purpose_text="应对袭击",
                    pos=(-98.0, 1.5, -16.0),
                )
            )
            msgs1 = rec1.record(f1)
            self.assertTrue(any("new objective" in m for m in msgs1))
            rec1.record(f2)
            rec1.flush(force=True)

            saved_file = out_dir / "re4_remake.json"
            self.assertTrue(saved_file.exists())
            loaded1 = load_discovery(saved_file)
            self.assertEqual(loaded1["total_frames"], 2)
            self.assertIn("1104", loaded1["objectives"])
            self.assertIn("40200", loaded1["zones"])
            self.assertIn("ch1_d1z1", loaded1["hostiles"])
            self.assertIn("weapon:274995456", loaded1["interactables"])

            # Simulate server restart and merge
            rec2 = DiscoveryRecorder(out_dir=out_dir, flush_interval_sec=60.0)
            f3 = adapter.transform(
                _make_re4_raw(
                    timestamp="2026-11-28T23:05:00Z",
                    chapter=1,
                    stage_id="40200",
                    stage_name="st40_200",
                    purpose_id=1105,
                    purpose_text="前往湖畔",
                    pos=(-90.0, 0.5, -10.0),
                )
            )
            msgs3 = rec2.record(f3)
            self.assertTrue(any("1105" in m for m in msgs3))
            rec2.flush(force=True)

            merged = load_discovery(saved_file)
            self.assertEqual(merged["total_frames"], 3)
            self.assertEqual(merged["objectives"]["1104"]["frames"], 2)
            self.assertEqual(merged["objectives"]["1105"]["frames"], 1)

    def test_coverage_report_rules_and_cli_smoke(self) -> None:
        adapter = Re4RemakeAdapter()
        engine = FileKnowledgeEngine()
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            rec = DiscoveryRecorder(out_dir=tmp)
            frames = [
                # 1) Unmapped objective 9999 @ 40200 ch=1
                adapter.transform(
                    _make_re4_raw(
                        timestamp="2026-11-28T23:10:00Z",
                        chapter=1,
                        stage_id="40200",
                        stage_name="st40_200",
                        purpose_id=9999,
                        purpose_text="未知测试目标",
                    )
                ),
                # 2) Zone mismatch: objective 1104 seen in zone 43300 ch=1
                adapter.transform(
                    _make_re4_raw(
                        timestamp="2026-11-28T23:10:01Z",
                        chapter=1,
                        stage_id="43300",
                        stage_name="st43_300",
                        purpose_id=1104,
                        purpose_text="应对袭击",
                    )
                ),
                # 3) Correctly mapped post-siege 1105 @ 40200 ch=1 (must NOT trigger objective_issues)
                # + weapon far from existing POIs at (500, 0, 500) -> missing_pois
                adapter.transform(
                    _make_re4_raw(
                        timestamp="2026-11-28T23:10:02Z",
                        chapter=1,
                        stage_id="40200",
                        stage_name="st40_200",
                        purpose_id=1105,
                        purpose_text="前往湖畔",
                        items=[
                            {
                                "item_id": 274995456,
                                "name": "W-870 霰弹枪",
                                "count": 1,
                                "stage_id": 40200,
                                "distance": 600.0,
                                "position": {"x": 500.0, "y": 0.0, "z": 500.0},
                            }
                        ],
                    )
                ),
                # 4a) Unmapped elite ch1_zz99 (max_hp=5000) in ch=3
                adapter.transform(
                    _make_re4_raw(
                        timestamp="2026-11-28T23:10:03Z",
                        chapter=3,
                        stage_id="40200",
                        stage_name="st40_200",
                        purpose_id=1301,
                        purpose_text="前往教堂",
                        enemies=[
                            {
                                "kind_id": 209999,
                                "kind_name": "ch1_zz99",
                                "position": {"x": -90.0, "y": 0.5, "z": -15.0},
                                "distance": 10.0,
                                "health": 5000,
                                "max_health": 5000,
                                "is_dead": False,
                                "is_alert": True,
                            }
                        ],
                    )
                ),
                # 4b/4c) Mendez valid ch1_f4z1 AND chapter-gated ch1_f2z0 (Krauser ch11) in ch=6 @47410
                adapter.transform(
                    _make_re4_raw(
                        timestamp="2026-11-28T23:10:04Z",
                        chapter=6,
                        stage_id="47410",
                        stage_name="st47_410",
                        purpose_id=2304,
                        purpose_text="逃离屠宰场",
                        enemies=[
                            {
                                "kind_id": 200020,
                                "kind_name": "ch1_f4z1",
                                "position": {"x": 115.0, "y": 5.0, "z": -305.0},
                                "distance": 10.0,
                                "health": 10000,
                                "max_health": 11000,
                                "is_dead": False,
                                "is_alert": True,
                            },
                            {
                                "kind_id": 200025,
                                "kind_name": "ch1_f2z0",
                                "position": {"x": 116.0, "y": 5.0, "z": -306.0},
                                "distance": 11.0,
                                "health": 9000,
                                "max_health": 9000,
                                "is_dead": False,
                                "is_alert": True,
                            },
                        ],
                    )
                ),
            ]
            for fr in frames:
                rec.record(fr)
            rec.flush(force=True)

            corrections_file = tmp / "corrections.jsonl"
            corr_lines = [
                json.dumps(
                    {
                        "timestamp": f"2026-11-28T23:10:0{i}Z",
                        "game_id": "re4_remake",
                        "player_correction": f"纠偏样本 {i}",
                        "telemetry_region": {"chapter": 1, "zone_id": "40200"},
                        "telemetry_objective": {"current_id": 1105},
                    },
                    ensure_ascii=False,
                )
                for i in range(3)
            ] + [
                json.dumps(
                    {
                        "timestamp": "2026-11-28T23:10:09Z",
                        "game_id": "re4_remake",
                        "player_correction": "单次纠偏",
                        "telemetry_region": {"chapter": 6, "zone_id": "47410"},
                        "telemetry_objective": {"current_id": 2304},
                    },
                    ensure_ascii=False,
                )
            ]
            corrections_file.write_text("\n".join(corr_lines) + "\n", encoding="utf-8")

            disc_file = tmp / "re4_remake.json"
            report = build_coverage_report(engine, load_discovery(disc_file), corrections_path=corrections_file)

            # Unmapped 9999 + stub preferred_zone_ids includes "40200"
            unmapped_by_id = {row["objective_id"]: row for row in report["unmapped_objectives"]}
            self.assertIn("9999", unmapped_by_id)
            self.assertIn("40200", unmapped_by_id["9999"]["stub"]["preferred_zone_ids"])

            # 1104 @ 43300 triggers zone_mismatch / objective_not_bound; 1105 @ 40200 does NOT appear
            obj_issue_pairs = {(r["objective_id"], r["zone"]): r["issue"] for r in report["objective_issues"]}
            self.assertIn(obj_issue_pairs.get(("1104", "43300")), ("zone_mismatch", "objective_not_bound"))
            self.assertNotIn(("1105", "40200"), obj_issue_pairs)

            # Hostiles: ch1_zz99 => unmapped_elite; ch1_f4z1 => no issue; ch1_f2z0 => gated_mapping (re4_boss_krauser)
            hostiles_by_kind = {r["kind"]: r for r in report["hostile_issues"]}
            self.assertIn("ch1_zz99", hostiles_by_kind)
            self.assertEqual(hostiles_by_kind["ch1_zz99"]["issue"], "unmapped_elite")
            self.assertNotIn("ch1_f4z1", hostiles_by_kind)
            self.assertIn("ch1_f2z0", hostiles_by_kind)
            self.assertEqual(hostiles_by_kind["ch1_f2z0"]["issue"], "gated_mapping")
            self.assertIn("re4_boss_krauser", hostiles_by_kind["ch1_f2z0"]["candidate_enemy_ids"])

            # Missing POI for weapon 274995456 at (500, 0, 500)
            missing_ids = {r["id"]: r for r in report["missing_pois"]}
            self.assertIn("274995456", missing_ids)
            self.assertEqual(missing_ids["274995456"]["kind"], "weapon")

            # Correction hotspot #1 is (1, "40200", "1105") with count 3
            hotspots = report["correction_hotspots"]
            self.assertGreaterEqual(len(hotspots), 1)
            self.assertEqual((hotspots[0]["chapter"], hotspots[0]["zone_id"], hotspots[0]["objective_id"]), (1, "40200", "1105"))
            self.assertEqual(hotspots[0]["count"], 3)

            # CLI smoke test
            repo_root = Path(__file__).resolve().parents[1]
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "core.coverage",
                    "--game",
                    "re4_remake",
                    "--discovery",
                    str(disc_file),
                    "--out-dir",
                    str(tmp),
                    "--corrections",
                    str(corrections_file),
                ],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue((tmp / "coverage_re4_remake.md").exists())
            self.assertTrue((tmp / "coverage_re4_remake.json").exists())
            self.assertTrue((tmp / "coverage_re4_remake_stubs.json").exists())

    def test_open_world_zone_agnostic_nodes_and_across_zones_pois(self) -> None:
        engine = FileKnowledgeEngine()
        discovery = {
            "game_id": "gta5",
            "updated_at": "2026-12-22T12:00:00Z",
            "total_frames": 100,
            "objectives": {
                "armenian3:stealth_house": {
                    "text": "节外生枝",
                    "chapters": [1],
                    "zones": {"ROCKF": 80},
                    "frames": 80,
                    "last_seen": "2026-12-22T12:00:00Z",
                }
            },
            "zones": {
                "ROCKF": {"zone_name": "罗克福德山", "chapters": [1], "objective_ids": ["armenian3:stealth_house"], "frames": 80},
                "DAVIS": {"zone_name": "戴维斯", "chapters": [1], "objective_ids": [], "frames": 20},
            },
            "hostiles": {},
            "interactables": {},
        }
        report = build_coverage_report(engine, discovery)
        self.assertEqual(report["objective_issues"], [])
        self.assertEqual(report["zone_issues"], [])


class TestDiscoveryServerEndpoint(AioHTTPTestCase):
    async def get_application(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        return create_app(discovery_dir=Path(self._tmp_dir.name))

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self._tmp_dir.cleanup()

    async def test_discovery_endpoint_enabled_and_disabled(self) -> None:
        frame = Re4RemakeAdapter().transform(
            _make_re4_raw(
                timestamp="2026-11-28T23:12:00Z",
                chapter=1,
                stage_id="40200",
                stage_name="st40_200",
                purpose_id=1105,
                purpose_text="前往湖畔",
            )
        )
        post_resp = await self.client.post("/api/v1/telemetry", json=frame.model_dump(mode="json"))
        self.assertEqual(post_resp.status, 200)

        get_resp = await self.client.get("/api/v1/discovery/re4_remake")
        self.assertEqual(get_resp.status, 200)
        data = await get_resp.json()
        self.assertIn("1105", data.get("objectives") or {})

        # Verify default app without discovery_dir returns 404
        disabled_app = create_app()
        async with TestClient(TestServer(disabled_app)) as disabled_client:
            resp_disabled = await disabled_client.get("/api/v1/discovery/re4_remake")
            self.assertEqual(resp_disabled.status, 404)


if __name__ == "__main__":
    unittest.main()
