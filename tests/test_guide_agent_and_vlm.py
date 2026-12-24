from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

from core.guide_agent import LlmGuideAgent
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmResponse
from core.screen_capture import CapturedFrame, ScreenCaptureService
from core.server import create_app
from games.re4_remake.adapter import Re4RemakeAdapter
from tests.http_case import HttpTestCase

REPO_ROOT = Path(__file__).resolve().parent.parent


def _ch1_village_frame():
    raw = {
        "timestamp": "2026-11-27T15:00:04Z",
        "stage_id": "40200",
        "stage_name": "st40_200",
        "position": {"x": -29.293, "y": 0.028, "z": 7.186},
        "heading_yaw_deg": 123.57,
        "camera": {
            "position": {"x": -30.411, "y": 1.775, "z": 8.357},
            "yaw_deg": -56.15,
            "pitch_deg": -8.85,
            "is_event_camera": False,
        },
        "health": 707,
        "max_health": 1260,
        "health_ratio": 0.561111,
        "money_ptas": 500,
        "spinel_count": 0,
        "campaign": {
            "campaign_mode": "main",
            "chapter_id": 21100,
            "chapter_name": "cp10_chp1_1",
            "chapter_number": 1,
            "difficulty_label": "标准",
            "save_count": 2,
        },
        "objective": {"purpose_id": 1103, "purpose_text": "前往湖畔"},
        "map_state": {"map_scene_name": "MapScene01", "player_floor_id": 0, "location_id": 40000},
        "player_state": {"is_battle": False, "in_safe_room": False},
        "game_state": {"is_combat_state": False, "is_playing_event": False},
    }
    return Re4RemakeAdapter().transform(raw)


class _FakeLlmClient:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []

    @property
    def is_configured(self) -> bool:
        return True

    async def chat(self, messages: list[dict[str, Any]], **_kwargs: Any) -> LlmResponse:
        self.calls.append(messages)
        idx = min(len(self.calls) - 1, len(self._responses) - 1)
        payload = self._responses[idx]
        return LlmResponse(
            content=json.dumps(payload, ensure_ascii=False),
            model="deepseek-flash",
            latency_ms=42,
            prompt_tokens=100,
            completion_tokens=40,
            reasoning_tokens=10,
            total_tokens=140,
        )


class _FakeScreenCapture(ScreenCaptureService):
    def __init__(self, fail: bool = False, captures_dir: Path | None = None) -> None:
        super().__init__(captures_dir=captures_dir)
        self.fail = fail
        self.capture_calls = 0

    def capture(self, game_id: str, **kwargs: Any) -> CapturedFrame:
        self.capture_calls += 1
        if self.fail:
            return CapturedFrame(ok=False, source="unavailable", error="screen grab failed")
        return CapturedFrame(
            ok=True,
            source="game_window",
            width=1280,
            height=720,
            mime_type="image/jpeg",
            image_base64="ZmFrZV9qcGVn",
            saved_path=str((self.captures_dir / f"{game_id}_fake.jpg")),
            window_title="Fake Game Window",
        )


class TestGuideAgentAndVlm(unittest.IsolatedAsyncioTestCase):
    async def test_stale_model_pickup_target_uses_filtered_local_tiers(self):
        frame = _ch1_village_frame()
        frame.objective.current_id = 1105
        frame.extensions["inventory"] = [{"item_id": 274995456, "name": "W-870"}]
        stale = {"target_poi_id": "poi_ch1_w870_house", "direction_deg": 55,
                 "direction": {"title": "拿枪", "body": "先上楼拿W-870。"}}
        agent = LlmGuideAgent(FileKnowledgeEngine(), _FakeLlmClient([stale]), _FakeScreenCapture())
        result = await agent.ask_progressive_bundle(
            GuideRequest(game_id=frame.game_id, question="接下来怎么走？", screen_mode="never"), frame)
        self.assertTrue(result.fallback_used)
        for tier in result.tiers.values():
            self.assertNotIn("W-870", tier.model_dump_json())
            self.assertIn("井", tier.hud_hint.body)

    async def test_inventory_changes_bundle_key_and_reaches_both_prompts(self):
        frame = _ch1_village_frame()
        frame.objective.current_id = 1105
        req = GuideRequest(game_id=frame.game_id, question="接下来怎么走？", screen_mode="never")
        response = {level: {"title": "路线", "body": "检查水井。"}
                    for level in ("direction", "approach", "walkthrough")}
        llm = _FakeLlmClient([response, response, response["direction"]])
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, _FakeScreenCapture())
        await agent.ask_progressive_bundle(req, frame)
        gun = {"name": "W-870", "item_id": 274995456}
        frame.extensions.update(weapons=[gun], current_weapon=gun, inventory=[{"name": "补给"}] * 15 + [gun],
                                owned_item_ids=["274995456"], owned_item_names=["W-870"])
        await agent.ask_progressive_bundle(req, frame)
        cached = await agent.ask_progressive_bundle(req, frame)
        self.assertTrue(cached.llm_metrics["cache_hit"])
        await agent.ask(req, frame)
        self.assertEqual(len(llm.calls), 3)
        for messages in llm.calls[1:]:
            self.assertIn("状态核对规则", messages[0]["content"])
            prompt = messages[-1]["content"]
            summary = json.JSONDecoder().raw_decode(prompt.split("[TELEMETRY SUMMARY]")[1].lstrip())[0]
            ext = summary["extensions_summary"]
            self.assertEqual(ext["inventory"][-1], gun)
            self.assertEqual(ext["current_weapon"], gun)
            self.assertEqual(ext["weapons"], [gun])
            self.assertEqual(ext["owned_item_ids"], ["274995456"])
            self.assertNotIn("poi_ch1_w870_house", prompt)

    def test_core_zero_hardcoding_guard(self) -> None:
        forbidden = ("re4_remake", "gta5", "bannerlord2", "slime_rancher2")
        core_files = [
            REPO_ROOT / "core" / "llm_client.py",
            REPO_ROOT / "core" / "screen_capture.py",
            REPO_ROOT / "core" / "guide_agent.py",
            REPO_ROOT / "core" / "guide_cli.py",
            REPO_ROOT / "core" / "server.py",
            REPO_ROOT / "core" / "discovery.py",
            REPO_ROOT / "core" / "coverage.py",
            REPO_ROOT / "core" / "skeleton.py",
            REPO_ROOT / "core" / "guide_ingestor.py",
        ]
        for path in core_files:
            content = path.read_text(encoding="utf-8").lower()
            for token in forbidden:
                self.assertNotIn(token, content, f"Forbidden game ID '{token}' found in {path.name}")

    async def test_pure_telemetry_single_pass(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "潜入村庄广场",
                    "body": "沿着前方林间小路向村庄广场方向推进。",
                    "direction_deg": None,
                    "need_screen": False,
                    "missables": ["留意打字机存档"],
                }
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        ans = await agent.ask(
            GuideRequest(game_id="re4_remake", question="接下来往哪走？", screen_mode="auto"),
            _ch1_village_frame(),
        )
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(cap.capture_calls, 0)
        self.assertFalse(ans.used_screen)
        self.assertEqual(ans.llm_metrics["passes"], 1)

    async def test_failed_visual_pass_keeps_first_answer(self) -> None:
        llm = _FakeLlmClient([{"title": "初次回答", "body": "保留这条提示", "need_screen": True}, []])
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, _FakeScreenCapture())
        answer = await agent.ask(GuideRequest("re4_remake", "下一步？"), _ch1_village_frame())
        self.assertEqual(len(llm.calls), 2)
        self.assertFalse(answer.fallback_used)
        self.assertEqual(answer.hud_hint.body, "保留这条提示")
        self.assertTrue(answer.need_screen_requested)
        self.assertEqual(answer.llm_metrics["passes"], 1)

    async def test_bundle_cache_eviction_and_reset(self) -> None:
        llm = _FakeLlmClient([{"direction": {"body": "本地测试"}}])
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, _FakeScreenCapture())
        agent._bundle_cache_limit = 2
        frame = _ch1_village_frame()
        for question in ("a", "b", "c", "c", "a"):
            await agent.ask_progressive_bundle(GuideRequest("re4_remake", question, screen_mode="never"), frame)
        self.assertEqual(len(llm.calls), 4)
        self.assertEqual(len(agent._bundle_cache), 2)
        agent.reset_session("re4_remake")
        self.assertFalse(agent._bundle_cache)

    async def test_visual_cue_auto_trigger(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "画面符号辨识",
                    "body": "画面右侧高处挂着蓝色徽章，可用手枪击落。",
                    "direction_deg": 15.0,
                    "need_screen": False,
                }
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        ans = await agent.ask(
            GuideRequest(
                game_id="re4_remake",
                question="帮我看一下眼前画面里的符号是什么？",
                screen_mode="auto",
            ),
            _ch1_village_frame(),
        )
        self.assertEqual(cap.capture_calls, 1)
        self.assertEqual(len(llm.calls), 1)
        self.assertTrue(ans.used_screen)
        self.assertEqual(ans.screen_trigger_reason, "visual_cue")
        last_user = llm.calls[0][-1]["content"]
        self.assertIsInstance(last_user, list)
        self.assertEqual(last_user[1]["type"], "image_url")

    async def test_two_pass_need_screen_escalation(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "需要查看画面",
                    "body": "请让我看一眼当前机关。",
                    "need_screen": True,
                    "screen_reason": "need_visual_puzzle_state",
                },
                {
                    "title": "风车机关解法",
                    "body": "画面中的木质齿轮需要装到一楼转轴并拉下开关。",
                    "need_screen": False,
                },
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        ans = await agent.ask(
            GuideRequest(game_id="re4_remake", question="这个怎么弄？", screen_mode="auto"),
            _ch1_village_frame(),
        )
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(cap.capture_calls, 1)
        self.assertTrue(ans.used_screen)
        self.assertEqual(ans.screen_trigger_reason, "llm_requested")
        self.assertTrue(ans.need_screen_requested)
        self.assertEqual(ans.llm_metrics["passes"], 2)
        self.assertIsInstance(llm.calls[1][-1]["content"], list)

    async def test_graceful_capture_failure_degradation(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "需要查看画面",
                    "body": "无法自动判别细节，建议继续沿当前目标推进。",
                    "need_screen": True,
                    "screen_reason": "inspect_door",
                }
            ]
        )
        cap = _FakeScreenCapture(fail=True)
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        ans = await agent.ask(
            GuideRequest(game_id="re4_remake", question="这道门能开吗？", screen_mode="auto"),
            _ch1_village_frame(),
        )
        self.assertFalse(ans.used_screen)
        self.assertTrue(ans.need_screen_requested)
        self.assertIsNotNone(ans.capture_info)
        self.assertFalse(ans.capture_info["ok"])
        self.assertEqual(ans.capture_info["error"], "screen grab failed")

    async def test_anti_spoiler_and_progressive_source_ref_gate(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "大方向指引",
                    "body": "先进入村庄广场查看动静。",
                    "source_ref": "Should Be Stripped In Direction Level",
                }
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)
        ans = await agent.ask(
            GuideRequest(
                game_id="re4_remake",
                question="剧透一下废弃工厂和第2章商人",
                hint_level="direction",
                screen_mode="never",
            ),
            _ch1_village_frame(),
        )
        self.assertIsNone(ans.hud_hint.source_ref)
        prompt_text = llm.calls[0][-1]["content"]
        unlocked_ctx_text = prompt_text.split("[UNLOCKED ANTI-SPOILER KNOWLEDGE CONTEXT]", 1)[1]
        self.assertNotIn("re4_remake_ch2_factory_stealth_knife", unlocked_ctx_text)
        self.assertNotIn("废弃工厂", unlocked_ctx_text)

    async def test_player_correction_override_and_jsonl_log(self) -> None:
        llm = _FakeLlmClient(
            [
                {
                    "title": "农场风车提示",
                    "body": "从谷仓二楼绕进风车拿取木质齿轮。",
                    "need_screen": False,
                }
            ]
        )
        cap = _FakeScreenCapture()
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = Path(tmpdir) / "corrections.jsonl"
            agent = LlmGuideAgent(
                FileKnowledgeEngine(),
                llm,
                cap,
                corrections_log_path=log_path,
            )
            ans = await agent.ask(
                GuideRequest(
                    game_id="re4_remake",
                    question="风车铁门怎么开？",
                    hint_level="approach",
                    player_correction="我已经到农场风车这里了",
                    screen_mode="never",
                    session_id="s_corr",
                ),
                _ch1_village_frame(),
            )
            self.assertTrue(ans.correction_applied)
            prompt_text = llm.calls[0][-1]["content"]
            self.assertIn("[PLAYER CORRECTION - HIGHEST PRIORITY]", prompt_text)
            self.assertIn("我已经到农场风车这里了", prompt_text)
            self.assertTrue(log_path.is_file())
            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["player_correction"], "我已经到农场风车这里了")

    async def test_multi_turn_memory_and_reset(self) -> None:
        llm = _FakeLlmClient(
            [
                {"title": "提示1", "body": "第一轮回答"},
                {"title": "提示2", "body": "第二轮回答"},
                {"title": "提示3", "body": "重置后回答"},
            ]
        )
        cap = _FakeScreenCapture()
        agent = LlmGuideAgent(FileKnowledgeEngine(), llm, cap)

        await agent.ask(
            GuideRequest(game_id="re4_remake", question="第一问", screen_mode="never", session_id="s1"),
            _ch1_village_frame(),
        )
        await agent.ask(
            GuideRequest(game_id="re4_remake", question="第二问", screen_mode="never", session_id="s1"),
            _ch1_village_frame(),
        )
        # Second call must include system + 2 history msgs + current user = 4 messages
        self.assertEqual(len(llm.calls[1]), 4)
        self.assertEqual(llm.calls[1][1]["content"], "第一问")

        agent.reset_session("s1")
        await agent.ask(
            GuideRequest(game_id="re4_remake", question="第三问", screen_mode="never", session_id="s1"),
            _ch1_village_frame(),
        )
        self.assertEqual(len(llm.calls[2]), 2)

    def test_screen_capture_resize_and_jpeg_save(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_img = tmp / "big.png"
            Image.new("RGB", (2400, 1350), (40, 120, 200)).save(src_img)
            cap_dir = tmp / "captures"
            svc = ScreenCaptureService(captures_dir=cap_dir, max_dim=1280)
            captured = svc.capture("re4_remake", image_path=src_img, save=True)
            self.assertTrue(captured.ok)
            self.assertEqual(captured.source, "override_file")
            self.assertEqual((captured.width, captured.height), (1280, 720))
            self.assertIsNotNone(captured.image_base64)
            self.assertIsNotNone(captured.saved_path)
            self.assertTrue(Path(captured.saved_path).is_file())


class TestGuideServerEndpoints(HttpTestCase):
    async def get_application(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp_path = Path(self._tmp.name)
        self._fake_llm = _FakeLlmClient(
            [
                {
                    "title": "前往双层屋",
                    "body": "冲入广场北侧双层屋拿取楼上武器。",
                    "direction_deg": 12.5,
                    "need_screen": False,
                    "missables": ["二楼床头有手榴弹"],
                }
            ]
        )
        self._fake_cap = _FakeScreenCapture(captures_dir=tmp_path / "caps")
        self._agent = LlmGuideAgent(
            FileKnowledgeEngine(),
            self._fake_llm,
            self._fake_cap,
            corrections_log_path=tmp_path / "corrections.jsonl",
        )
        return create_app(guide_agent=self._agent, screen_capture=self._fake_cap)

    async def asyncTearDown(self) -> None:
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def test_guide_ask_reset_and_screen_capture_endpoints(self) -> None:
        frame_dict = _ch1_village_frame().model_dump(mode="json")
        post_resp = await self.client.post("/api/v1/telemetry", json=frame_dict)
        self.assertEqual(post_resp.status, 200)

        async with self.client.ws_connect("/ws/stream") as ws:
            init_msg = await ws.receive_json()
            self.assertEqual(init_msg["type"], "telemetry")

            ask_resp = await self.client.post(
                "/api/v1/guide/ask",
                json={
                    "game_id": "re4_remake",
                    "question": "霰弹枪在哪拿？",
                    "hint_level": "approach",
                    "screen_mode": "never",
                    "push_to_hud": True,
                    "session_id": "http_s1",
                },
            )
            self.assertEqual(ask_resp.status, 200)
            ask_body = await ask_resp.json()
            self.assertEqual(ask_body["hud_hint"]["title"], "前往双层屋")
            self.assertEqual(ask_body["hud_hint"]["hint_level"], "approach")

            ws_msg = await ws.receive_json()
            self.assertEqual(ws_msg["type"], "hud_hint")
            self.assertEqual(ws_msg["payload"]["title"], "前往双层屋")

        reset_resp = await self.client.post(
            "/api/v1/guide/reset",
            json={"session_id": "http_s1"},
        )
        self.assertEqual(reset_resp.status, 200)
        reset_body = await reset_resp.json()
        self.assertTrue(reset_body["ok"])

        cap_resp = await self.client.post(
            "/api/v1/screen/capture",
            json={"game_id": "re4_remake", "include_base64": False},
        )
        self.assertEqual(cap_resp.status, 200)
        cap_body = await cap_resp.json()
        self.assertTrue(cap_body["ok"])
        self.assertNotIn("image_base64", cap_body)


if __name__ == "__main__":
    unittest.main()
