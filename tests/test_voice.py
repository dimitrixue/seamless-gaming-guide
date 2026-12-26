"""Tests for full-duplex voice assistant (/ws/voice, SpeechPipeline, VoiceAudio, HUD F1/F2)."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from aiohttp.test_utils import AioHTTPTestCase
from PyQt6.QtWidgets import QApplication

from core.hotkeys import HotkeyBindings
from core.hud_overlay import HudAppController
from core.server import GUIDE_AGENT_KEY, HUB_KEY, create_app
from core.voice import (
    BRIDGE,
    REMINDER_PHRASES,
    SentenceSplitter,
    SpeechPipeline,
    VoiceSettings,
    fresh_frame,
    load_voice_settings,
    save_voice_settings,
)
from core.voice_audio import VoiceAudio


def _pcm_tone(amplitude: int, samples: int = 640) -> bytes:
    return struct.pack(f"<{samples}h", *([amplitude] * samples))


class SentenceSplitterAndPipelineTest(unittest.IsolatedAsyncioTestCase):
    def test_sentence_splitter_rules_and_cap(self) -> None:
        s = SentenceSplitter(max_chars=160)
        out = s.feed("先往北侧{{loc:gate_01}}，然后进入教堂！")
        self.assertEqual(out, ["先往北侧，", "然后进入教堂！"])
        self.assertEqual(s.flush(), [])

        s_first = SentenceSplitter(max_chars=160)
        self.assertEqual(s_first.feed("一二三四五六七八九十一二三四五六七八九十"), ["一二三四五六七八九十一二三四五六七八"])
        self.assertEqual(s_first.flush(), ["九十"])

        s_cap = SentenceSplitter(max_chars=25)
        chunks = s_cap.feed("这里有一段很长的语音说明内容，需要被严格截断到二十五个字以内才行。")
        flushed = s_cap.flush()
        total_len = sum(len(x) for x in [*chunks, *flushed])
        self.assertLessEqual(total_len, 25)

    async def test_speech_pipeline_order_cache_and_fail_fast(self) -> None:
        sent: list[bytes] = []
        calls: list[str] = []

        async def synth(text: str, voice_id: str):
            calls.append(text)
            if "第一句" in text:
                await asyncio.sleep(0.02)
            yield text.encode("utf-8")

        async def send_pcm(chunk: bytes) -> None:
            sent.append(chunk)

        with tempfile.TemporaryDirectory() as tmp:
            pipe = SpeechPipeline(synth, send_pcm, cache_dir=Path(tmp))
            await pipe.enqueue("第一句。")
            await pipe.enqueue("第二句。")
            await pipe.enqueue(BRIDGE, static=True)
            await pipe.finish()
            self.assertEqual(b"".join(sent), ("第一句。第二句。" + BRIDGE).encode("utf-8"))
            self.assertFalse(pipe.failed)

            # Second static BRIDGE hits disk cache with 0ms TTFB and no synthesize call
            calls.clear()
            sent.clear()
            pipe2 = SpeechPipeline(synth, send_pcm, cache_dir=Path(tmp))
            await pipe2.enqueue(BRIDGE, static=True)
            await pipe2.finish()
            self.assertEqual(calls, [])
            self.assertTrue(pipe2.tts_cache_hit)
            self.assertEqual(pipe2.tts_ttfb_ms, 0)
            self.assertEqual(b"".join(sent), BRIDGE.encode("utf-8"))

            # Fail-Fast skips subsequent TTS without raising
            async def broken_synth(text: str, voice_id: str):
                raise RuntimeError("tts down")
                yield b""

            pipe3 = SpeechPipeline(broken_synth, send_pcm, cache_dir=Path(tmp))
            await pipe3.enqueue("第一句。")
            await pipe3.enqueue("第二句。")
            await pipe3.finish()
            self.assertTrue(pipe3.failed)
            self.assertIn("语音合成不可用", pipe3.error or "")


class VoiceAudioUnitTest(unittest.TestCase):
    def test_silence_detection_cancel_words_and_settings_roundtrip(self) -> None:
        va = VoiceAudio("http://127.0.0.1:17890")
        fake_rec = MagicMock()
        fake_rec.is_ready.return_value = False
        fake_rec.get_result.return_value = ""
        va._recognizer = fake_rec

        # 1. Silence blocks below peak threshold reject cleanly
        self.assertEqual(va.transcribe(iter([_pcm_tone(20)])), "")
        self.assertIn("音量过低", va.last_error or "")

        # 2. Cancel phrase aborts without submitting
        fake_rec.get_result.return_value = "别说了"
        self.assertEqual(va.transcribe(iter([_pcm_tone(1200)])), "")
        self.assertIn("已取消", va.last_error or "")

        # 3. Normal spoken question passes through
        fake_rec.get_result.side_effect = ["最近藏身点", "最近藏身点在哪"]
        partials = []
        self.assertEqual(va.transcribe(iter([_pcm_tone(1200)]), partials.append), "最近藏身点在哪")
        self.assertEqual(partials, ["最近藏身点"])

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "voice.json"
            s = VoiceSettings(voice_id="tide", duck_percent=25, auto_screen=False, reminders=False)
            save_voice_settings(s, cfg)
            self.assertEqual(load_voice_settings(cfg), s)


class VoiceServerEndpointTest(AioHTTPTestCase):
    async def get_application(self):
        return create_app()

    async def test_origin_rejected_and_local_fast_paths_plus_shelter_nav(self) -> None:
        hub = self.app[HUB_KEY]
        session = "0123456789abcdef0123456789abcdef"

        # 1. Cross-origin websocket requests MUST be rejected
        async with self.client.get("/ws/voice", headers={"Origin": "https://evil.example"}) as resp:
            self.assertEqual(resp.status, 403)

        # 2. Push fresh GTA V telemetry in The Long Stretch
        raw = {
            "timestamp": 1796990500000,
            "source_session": session,
            "waypoint_ready": True,
            "is_mission_active": True,
            "active_mission_script": "lamar1",
            "protagonist": "Franklin",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "location": {"x": -590.0, "y": -1640.0, "z": 26.8, "heading": 90.0, "zone_name": "La Puerta"},
            "player_status": {
                "hp": 75, "max_hp": 100, "armor": 50, "money": 1200, "wanted_level": 3,
                "in_combat": True, "in_police_sight": True, "stars_flashing": False,
                "vehicle": "Buffalo (HP: 900/1000)",
            },
            "nearby_police": [{"kind": "cruiser", "x": -520.0, "y": -1580.0, "z": 27.0, "dist": 92.0}],
            "active_objectives": [],
        }
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
            self.assertEqual(reply.status, 200)

        agent = self.app[GUIDE_AGENT_KEY]
        agent.llm_client.config.api_key = "test-key"

        async def mock_synth(text: str, voice_id: str):
            yield _pcm_tone(100, 960)

        agent.llm_client.synthesize = mock_synth

        async def ask_ws(question: str, *, guide_scope_val: str | None = None) -> tuple[str, dict, int]:
            text_out: list[str] = []
            ans_out: dict = {}
            pcm_bytes = 0
            async with self.client.ws_connect("/ws/voice") as ws:
                payload: dict = {"game_id": "gta5", "question": question, "auto_screen": False}
                if guide_scope_val is not None:
                    payload["guide_scope"] = guide_scope_val
                await ws.send_json(payload)
                async for msg in ws:
                    if msg.type == 1:  # TEXT
                        data = json.loads(msg.data)
                        if "text_delta" in data:
                            text_out.append(data["text_delta"])
                        if "answer" in data:
                            ans_out = data["answer"]
                    elif msg.type == 2:  # BINARY
                        pcm_bytes += len(msg.data)
            return "".join(text_out), ans_out, pcm_bytes

        # Local fast paths (0 LLM calls)
        with patch.object(agent.llm_client, "chat_stream", side_effect=AssertionError("LLM must not run")):
            money_txt, _, pcm1 = await ask_ws("还有多少钱")
            self.assertIn("美元", money_txt)
            self.assertGreater(pcm1, 0)

            hp_txt, _, _ = await ask_ws("我还剩多少血")
            self.assertIn("护甲 50", hp_txt)

            from core.interfaces import guide_scope as _guide_scope

            live_scope = _guide_scope(hub.latest_frames["gta5"])
            wp_path = Path(os.environ.get("TEMP") or "/tmp") / f"sgg-waypoint-{session}.json"
            wp_path.unlink(missing_ok=True)
            try:
                # Read-only shelter inquiry MUST NOT implicitly write a map waypoint
                shelter_txt, shelter_ans, _ = await ask_ws("最近藏身点在哪", guide_scope_val=live_scope)
                self.assertIn("拉普埃尔塔", shelter_txt)
                self.assertFalse(wp_path.exists())
                self.assertEqual(shelter_ans["context_summary"]["source"], "local_adapter")

                # Explicit waypoint-write command with valid guide_scope DOES write authorized waypoint
                nav_txt, nav_ans, _ = await ask_ws("帮我导航到最近藏身点", guide_scope_val=live_scope)
                self.assertIn("拉普埃尔塔", nav_txt)
                self.assertTrue(wp_path.is_file())
                wp_data = json.loads(wp_path.read_text(encoding="utf-8"))
                self.assertTrue(wp_data["allow_mission"])
                self.assertTrue(wp_data["explicit_request"])
                self.assertEqual(nav_ans["context_summary"]["source"], "local_adapter")
            finally:
                wp_path.unlink(missing_ok=True)

        # 3. Stale telemetry (>5s) forces frame=None in fresh_frame()
        hub._metrics["gta5"].last_received_mono -= 10.0
        self.assertIsNone(fresh_frame(hub, "gta5", max_age_sec=5.0))

    async def test_need_screen_two_pass_and_reminder(self) -> None:
        hub = self.app[HUB_KEY]
        agent = self.app[GUIDE_AGENT_KEY]
        agent.llm_client.config.api_key = "test-key"

        async def mock_synth(text: str, voice_id: str):
            yield _pcm_tone(80, 960)

        agent.llm_client.synthesize = mock_synth

        raw = {
            "timestamp": 1796990500000,
            "source_session": "fedcba9876543210fedcba9876543210",
            "is_mission_active": False,
            "active_mission_script": "freeroam",
            "protagonist": "Michael",
            "is_cutscene_active": False,
            "is_player_control_on": True,
            "location": {"x": -813.0, "y": 179.0, "z": 71.0, "heading": 0.0, "zone_name": "Rockford Hills"},
            "player_status": {"hp": 90, "max_hp": 100, "wanted_level": 0},
        }
        async with self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": raw}) as reply:
            self.assertEqual(reply.status, 200)

        from core.screen_capture import CapturedFrame

        cap_calls: list[dict] = []

        def fake_capture(game_id: str, **kwargs):
            cap_calls.append(kwargs)
            return CapturedFrame(
                ok=True,
                source="game_window",
                width=1280,
                height=720,
                mime_type="image/jpeg",
                image_base64="ZmFrZQ==",
                window_title="Grand Theft Auto V",
            )

        agent.screen_capture.capture = fake_capture

        stream_round = 0

        async def mock_stream(messages, **kwargs):
            nonlocal stream_round
            stream_round += 1
            if stream_round == 1:
                yield "[NEED_SCREEN]"
            else:
                yield "前方左侧巷子可以穿过。"

        agent.llm_client.chat_stream = mock_stream

        texts: list[str] = []
        pcm_total = 0
        async with self.client.ws_connect("/ws/voice") as ws:
            await ws.send_json({
                "game_id": "gta5",
                "question": "前面路被堵住了怎么走",
                "auto_screen": True,
                "recent_hud_hint": "[L1 · 洛克福德山] 保持向前行驶",
            })
            async for msg in ws:
                if msg.type == 1:
                    data = json.loads(msg.data)
                    if "text_delta" in data:
                        texts.append(data["text_delta"])
                elif msg.type == 2:
                    pcm_total += len(msg.data)

        self.assertIn("前方左侧巷子可以穿过。", "".join(texts))
        self.assertGreater(pcm_total, 0)
        self.assertEqual(cap_calls, [{"save": False, "game_only": True}])

        # Proactive reminder plays phrase when in gameplay
        rem_texts: list[str] = []
        async with self.client.ws_connect("/ws/voice") as ws:
            await ws.send_json({"game_id": "gta5", "reminder": True, "reminder_type": "low_health"})
            async for msg in ws:
                if msg.type == 1:
                    data = json.loads(msg.data)
                    if "text_delta" in data:
                        rem_texts.append(data["text_delta"])
        self.assertEqual("".join(rem_texts), REMINDER_PHRASES["low_health"])


class VoiceHudControllerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_f1_ptt_f2_fade_and_altg_local_lock(self) -> None:
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(self.app, "http://127.0.0.1:17899", "gta5", pinned=False)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)
        self.addCleanup(ctrl.quick_ask.hide)

        self.assertEqual(HotkeyBindings().voice_ask, "F1")
        self.assertEqual(HotkeyBindings().fade_hud, "F2")

        frame_with_advisory = {
            "schema_version": "1.0",
            "game_id": "gta5",
            "timestamp": "2026-12-15T00:00:00Z",
            "region": {"chapter": 1, "zone_id": "ROCKF", "zone_name": "洛克福德山"},
            "extensions": {
                "guide_scope": "s1",
                "guidance_has_evidence": True,
                "local_advisory": {
                    "title": "节外生枝 · 翻墙",
                    "direction": "从矮墙翻入园中",
                    "approach": "潜行绕到园丁背后",
                    "walkthrough": "1. 翻墙。\n2. 击昏园丁。",
                },
            },
        }
        ctrl._on_telemetry(frame_with_advisory)

        # Alt+G locks local L1->L2->L3 at 0ms without sending HTTP /progressive
        with patch.object(ctrl, "_send_guide") as send_mock:
            ctrl._handle_hotkey_action("progressive_guide")
            send_mock.assert_not_called()
            self.assertIn("从矮墙翻入园中", ctrl.hud._body_label.text())
            self.assertIn("从矮墙翻入园中", ctrl._last_altg_hint or "")

            ctrl._handle_hotkey_action("progressive_guide")
            send_mock.assert_not_called()
            self.assertIn("潜行绕到园丁背后", ctrl.hud._body_label.text())

        # F2 triggers main HUD fade without interrupting active voice playback
        with patch.object(ctrl._voice_audio, "cancel") as cancel_mock:
            ctrl._handle_hotkey_action("fade_hud")
            cancel_mock.assert_not_called()

        # F1 starts capture without opening popup; re-pressing during playback cancels
        ctrl._handle_hotkey_action("voice_ask")
        self.assertTrue(ctrl._voice_active)
        self.assertFalse(ctrl.quick_ask.isVisible())
        ctrl._handle_hotkey_action("voice_ask")  # release stop
        self.assertTrue(ctrl._voice_release.is_set())

        with patch.object(ctrl._voice_audio, "cancel") as cancel_mock:
            ctrl._voice_active = True
            ctrl._handle_hotkey_action("voice_ask")
            cancel_mock.assert_called_once()
            self.assertFalse(ctrl._voice_active)

    def test_requires_request_nav_stays_hidden_until_hotkey_or_voice(self) -> None:
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(self.app, "http://127.0.0.1:17899", "re4_remake", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)
        self.addCleanup(ctrl.quick_ask.hide)

        gated_nav = {
            "label": "翻墙入口",
            "sub": "翻墙进院潜行",
            "bearing_deg": 25.0,
            "distance_m": 12.0,
            "vertical": "",
            "tone": "accent",
            "requires_request": True,
        }
        normal_nav = {
            "label": "正常任务目标",
            "sub": "直接前往",
            "bearing_deg": 0.0,
            "distance_m": 50.0,
            "vertical": "",
            "tone": "accent",
        }

        def make_frame(session: str, nav: dict) -> dict:
            return {
                "schema_version": "1.0",
                "game_id": "re4_remake",
                "timestamp": "2026-12-15T00:00:00Z",
                "region": {"chapter": 1, "zone_id": "43300", "zone_name": "Yard"},
                "extensions": {"guide_scope": session, "hud_objective_nav": nav},
            }

        with patch.object(ctrl, "_hud_options", return_value={"objective_nav_extension": "hud_objective_nav"}), \
                patch.object(ctrl.hud, "set_objective_nav") as set_nav_mock:
            ctrl._on_telemetry(make_frame("s1", gated_nav))
            set_nav_mock.assert_called_with(None)

            set_nav_mock.reset_mock()
            with patch.object(ctrl, "_dispatch_progressive_bundle"):
                ctrl._handle_hotkey_action("progressive_guide")
            set_nav_mock.assert_called_with(gated_nav)

            set_nav_mock.reset_mock()
            ctrl._on_telemetry(make_frame("s2", gated_nav))
            set_nav_mock.assert_called_with(None)

            set_nav_mock.reset_mock()
            ctrl._handle_hotkey_action("voice_ask")
            set_nav_mock.assert_called_with(gated_nav)

            set_nav_mock.reset_mock()
            ctrl._on_telemetry(make_frame("s3", normal_nav))
            set_nav_mock.assert_called_with(normal_nav)

    def test_gta5_voice_context_complete_and_honest_nulls(self) -> None:
        from core.guide_agent import _summarize_frame, _summarize_voice_extensions
        from games.gta5.adapter import Gta5Adapter

        adapter = Gta5Adapter()
        raw_wanted = {
            "timestamp": 1700000000.0,
            "protagonist": "Franklin",
            "is_mission_active": True,
            "active_mission_script": "armenian3",
            "location": {
                "x": -836.0, "y": 165.0, "z": 68.5, "heading": 12.0,
                "zone_code": "ROCKF", "zone_name": "Rockford Hills", "street_name": "Portola Dr",
            },
            "interior_id": 0,
            "is_in_vehicle": True,
            "player_status": {
                "hp": 185, "max_hp": 200, "armor": 50, "wanted_level": 3,
                "in_combat": True, "is_in_cover": False, "is_shooting": False,
                "stars_flashing": False, "in_police_sight": True, "money": 5000,
                "current_weapon": "CarbineRifle",
                "current_weapon_detail": {"name": "卡宾步枪", "ammo_loaded": 30, "ammo_max": 240},
                "weapons": [{"name": "卡宾步枪", "ammo_loaded": 30}],
                "vehicle": "Buffalo (HP: 950/1000)", "vehicle_model": "BUFFALO",
            },
            "nearby_police": [{"x": -810.0, "y": 170.0, "z": 68.5, "dist": 26.5, "kind": "cruiser", "in_sight": True}],
            "active_objectives": [{"x": -816.0, "y": 178.0, "z": 70.6, "role": "destination_route", "label": "前往麦克家"}],
        }
        frame = adapter.transform(raw_wanted)
        summary = _summarize_frame(frame)
        ext_summary = _summarize_voice_extensions(frame.extensions)
        self.assertEqual(summary["session"]["in_combat"], True)
        self.assertEqual(summary["region"]["zone_id"], "ROCKF")
        self.assertEqual(summary["objective"]["current_text"], "节外生枝")
        self.assertEqual(ext_summary["wanted_level"], 3)
        self.assertTrue(ext_summary.get("evasion_phase"))
        self.assertEqual(ext_summary["vehicle_model"], "BUFFALO")
        self.assertEqual(ext_summary["current_weapon"]["name"], "卡宾步枪")

        raw_missing = {
            "timestamp": 1700000005.0,
            "protagonist": "Franklin",
            "is_mission_active": False,
            "active_mission_script": "freeroam",
            "location": {"x": 0.0, "y": 0.0, "z": 70.0, "heading": 0.0},
            "player_status": {"hp": 200, "max_hp": 200},
        }
        frame_missing = adapter.transform(raw_missing)
        self.assertIsNone(frame_missing.session.in_combat)
        self.assertIsNone((frame_missing.extensions or {}).get("current_weapon"))

    def test_hud_voice_diagnostics_distinguish_known_and_unknown_no_audio(self) -> None:
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True)
        self.addCleanup(ctrl.hud.hide)
        self.addCleanup(ctrl.collectibles_hud.hide)

        # Case 1: Known TTS synthesis failure -> visible banner with 已查明原因
        ctrl._voice_issue_shown = False
        ctrl._on_voice_event({
            "kind": "metrics",
            "metrics": {
                "code": "tts_failed",
                "tts_diagnosis": "known",
                "first_pcm_ms": None,
                "error": "语音合成不可用，已保留文字提示 (TTS HTTP 404)",
            },
        })
        self.assertTrue(ctrl._voice_issue_shown)
        self.assertIn("已查明原因", ctrl.hud._voice_banner.text())
        self.assertIn("TTS HTTP 404", ctrl.hud._voice_banner.text())

        # Case 2: Missing first PCM packet without known exception -> visible banner with 原因未知
        ctrl._on_voice_event({"kind": "question_final", "text": "怎么甩掉警察"})
        self.assertFalse(ctrl._voice_issue_shown)
        ctrl._on_voice_event({
            "kind": "metrics",
            "metrics": {
                "code": "tts_no_audio",
                "tts_diagnosis": "unknown",
                "first_pcm_ms": None,
                "error": "未收到首包语音音频（原因未知：合成接口未返回有效 PCM 数据），已保留文字提示",
            },
        })
        self.assertTrue(ctrl._voice_issue_shown)
        self.assertIn("原因未知", ctrl.hud._voice_banner.text())

        # Case 3: Client-side playback device error -> known playback failure overrides banner
        ctrl._on_voice_event({
            "kind": "tts_warning",
            "code": "playback_failed",
            "diagnosis": "known",
            "error": "本地音频播放设备不可用（OSError: no output device），已保留文字提示",
        })
        self.assertIn("已查明原因", ctrl.hud._voice_banner.text())
        self.assertIn("no output device", ctrl.hud._voice_banner.text())


        # Case 4: Legitimately skipped reminder metrics MUST NOT trigger error banner
        ctrl._voice_issue_shown = False
        ctrl._on_voice_event({
            "kind": "metrics",
            "metrics": {"skipped": True, "skip_reason": "session_suppressed", "tts_diagnosis": "skipped", "first_pcm_ms": None},
        })
        self.assertFalse(ctrl._voice_issue_shown)


class VoiceDiagnosticsEndToEndTest(AioHTTPTestCase):
    async def get_application(self):
        app = create_app()
        self.llm = MagicMock()
        self.llm.is_configured = True
        self.llm.synthesize = self._synth_empty
        app[GUIDE_AGENT_KEY].llm_client = self.llm
        return app

    async def _synth_empty(self, _text: str, _voice_id: str):
        if False:
            yield b""

    async def _synth_fail(self, _text: str, _voice_id: str):
        raise RuntimeError("TTS HTTP 503 upstream down")
        yield b""

    async def _synth_pcm(self, _text: str, _voice_id: str):
        yield b"\x01\x00" * 960

    async def test_server_and_client_distinguish_known_tts_failure_unknown_empty_pcm_and_playback_error(self) -> None:
        from core.voice_audio import VoiceAudio

        # Post a fresh GTA5 frame so local fast-path answers immediately
        await self.client.post("/api/v1/telemetry", json={
            "schema_version": "1.0",
            "game_id": "gta5",
            "timestamp": "2026-12-24T00:00:00Z",
            "capabilities": {"vitals": True},
            "vitals": {"health": 80, "max_health": 100, "health_ratio": 0.8},
        })
        base_url = str(self.server.make_url("")).rstrip("/")

        # 1) Unknown cause: TTS yields 0 PCM bytes without raising
        self.llm.synthesize = self._synth_empty
        audio1 = VoiceAudio(base_url)
        events1: list[dict] = []
        with patch.object(audio1, "_open_playback", return_value=None):
            await audio1._stream_turn(
                payload={"game_id": "gta5", "question": "我现在剩多少血", "voice_id": "stella", "auto_screen": False},
                process_names=[],
                duck_percent=0,
                on_event=events1.append,
                emit_text_deltas=True,
            )
        audio1.shutdown()
        warnings1 = [e for e in events1 if e.get("kind") == "tts_warning"]
        self.assertTrue(warnings1)
        self.assertEqual(warnings1[0]["code"], "tts_no_audio")
        self.assertEqual(warnings1[0]["diagnosis"], "unknown")

        # 2) Known cause: TTS raises explicit exception
        self.llm.synthesize = self._synth_fail
        audio2 = VoiceAudio(base_url)
        events2: list[dict] = []
        with patch.object(audio2, "_open_playback", return_value=None):
            await audio2._stream_turn(
                payload={"game_id": "gta5", "question": "我现在剩多少血", "voice_id": "stella", "auto_screen": False},
                process_names=[],
                duck_percent=0,
                on_event=events2.append,
                emit_text_deltas=True,
            )
        audio2.shutdown()
        warnings2 = [e for e in events2 if e.get("kind") == "tts_warning"]
        self.assertTrue(warnings2)
        self.assertEqual(warnings2[0]["code"], "tts_failed")
        self.assertEqual(warnings2[0]["diagnosis"], "known")
        self.assertIn("503", warnings2[0]["error"])

        # 3) Known client playback error: server sends PCM, but local playback fails to open
        self.llm.synthesize = self._synth_pcm
        audio3 = VoiceAudio(base_url)
        events3: list[dict] = []

        def _fake_fail_open(_stack):
            audio3._playback_error = "OSError: audio device busy"
            return None

        with patch.object(audio3, "_open_playback", side_effect=_fake_fail_open):
            await audio3._stream_turn(
                payload={"game_id": "gta5", "question": "我现在剩多少血", "voice_id": "stella", "auto_screen": False},
                process_names=[],
                duck_percent=0,
                on_event=events3.append,
                emit_text_deltas=True,
            )
        audio3.shutdown()
        warnings3 = [e for e in events3 if e.get("kind") == "tts_warning"]
        self.assertTrue(warnings3)
        self.assertEqual(warnings3[0]["code"], "playback_failed")
        self.assertEqual(warnings3[0]["diagnosis"], "known")
        self.assertIn("audio device busy", warnings3[0]["error"])

    async def test_skipped_reminders_do_not_warn_while_real_reminder_failure_still_warns(self) -> None:
        from core.voice_audio import VoiceAudio

        base_url = str(self.server.make_url("")).rstrip("/")

        # 1) Cutscene-suppressed reminder -> server reports skipped=True, client emits NO tts_warning
        await self.client.post("/api/v1/telemetry", json={
            "schema_version": "1.0",
            "game_id": "gta5",
            "timestamp": "2026-12-24T00:00:00Z",
            "session": {"mode": "mission", "in_cutscene": True},
        })
        audio_skip = VoiceAudio(base_url)
        ev_skip: list[dict] = []
        with patch.object(audio_skip, "_open_playback", return_value=None):
            await audio_skip.play_reminder(
                game_id="gta5",
                voice_id="stella",
                process_names=[],
                duck_percent=0,
                reminder_type="low_health",
                on_event=ev_skip.append,
            )
        audio_skip.shutdown()
        self.assertEqual([e for e in ev_skip if e.get("kind") == "tts_warning"], [])
        self.assertTrue(any(e.get("kind") == "metrics" and e["metrics"].get("skipped") is True for e in ev_skip))

        # 2) Unknown/empty reminder phrase -> skipped=True, NO tts_warning
        await self.client.post("/api/v1/telemetry", json={
            "schema_version": "1.0",
            "game_id": "gta5",
            "timestamp": "2026-12-24T00:00:01Z",
            "session": {"mode": "freeroam", "in_cutscene": False},
        })
        audio_empty = VoiceAudio(base_url)
        ev_empty: list[dict] = []
        with patch.object(audio_empty, "_open_playback", return_value=None):
            await audio_empty.play_reminder(
                game_id="gta5",
                voice_id="stella",
                process_names=[],
                duck_percent=0,
                reminder_type="unknown_type",
                reminder_text="",
                on_event=ev_empty.append,
            )
        audio_empty.shutdown()
        self.assertEqual([e for e in ev_empty if e.get("kind") == "tts_warning"], [])

        # 3) Active reminder whose TTS actually fails -> STILL emits tts_warning (known)
        self.llm.synthesize = self._synth_fail
        audio_fail = VoiceAudio(base_url)
        ev_fail: list[dict] = []
        with patch.object(audio_fail, "_open_playback", return_value=None):
            await audio_fail.play_reminder(
                game_id="gta5",
                voice_id="stella",
                process_names=[],
                duck_percent=0,
                reminder_text="注意，测试未缓存提醒合成失败。",
                on_event=ev_fail.append,
            )
        audio_fail.shutdown()
        fail_warnings = [e for e in ev_fail if e.get("kind") == "tts_warning"]
        self.assertTrue(fail_warnings)
        self.assertEqual(fail_warnings[0]["code"], "tts_failed")
        self.assertEqual(fail_warnings[0]["diagnosis"], "known")

    async def test_round3_voice_rejects_stale_guide_scope_before_side_effects(self) -> None:
        from core.interfaces import GuideRequest, guide_scope

        s_a = "11111111111111111111111111111111"
        s_b = "22222222222222222222222222222222"
        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            adapter = self.app[GUIDE_AGENT_KEY].adapters["gta5"]
            old_wp_dir = adapter._waypoint_dir
            adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, adapter, "_waypoint_dir", old_wp_dir)

            def mk_raw(sid: str) -> dict:
                return {
                    "timestamp": 1796992000000,
                    "source_session": sid,
                    "waypoint_ready": True,
                    "is_mission_active": False,
                    "active_mission_script": "freeroam",
                    "protagonist": "Franklin",
                    "is_cutscene_active": False,
                    "is_player_control_on": True,
                    "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                    "player_status": {"hp": 100, "max_hp": 100, "wanted_level": 3, "vehicle": "Buffalo (HP: 900/1000)"},
                    "nearby_police": [],
                    "active_objectives": [],
                }

            await self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": mk_raw(s_a)})
            scope_a = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])
            self.assertIsNotNone(scope_a)

            # Game switches to Session B before voice turn recorded in Session A reaches /ws/voice
            await self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": mk_raw(s_b)})
            scope_b = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])
            self.assertNotEqual(scope_a, scope_b)

            ws = await self.client.ws_connect("/ws/voice")
            await ws.send_json({
                "game_id": "gta5",
                "question": "帮我找最近的藏身点",
                "voice_id": "stella",
                "auto_screen": False,
                "guide_scope": scope_a,
            })
            msg = await ws.receive_json()
            await ws.close()
            self.assertEqual(msg.get("code"), "guide_context_changed")
            self.assertFalse((wp_dir / f"sgg-waypoint-{s_b}.json").exists())

            # Direct guide_agent.ask_voice_stream check: stale expected_guide_scope blocks side effect
            events = []
            req = GuideRequest(
                game_id="gta5",
                question="帮我找最近的藏身点",
                hint_level="approach",
                voice=True,
                expected_guide_scope=scope_a,
            )
            async for ev in self.app[GUIDE_AGENT_KEY].ask_voice_stream(
                req,
                self.app[HUB_KEY].latest_frames["gta5"],
                auto_screen=False,
            ):
                events.append(ev)
            self.assertTrue(any(ev.get("code") == "guide_context_changed" for ev in events))
            self.assertFalse((wp_dir / f"sgg-waypoint-{s_b}.json").exists())

    async def test_round4_recording_start_binding_schedule_switch_and_empty_scope(self) -> None:
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from core.interfaces import GuideRequest, guide_scope
        from games.gta5.adapter import Gta5Adapter
        from games.gta5.demo_routes import read_control_state

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        s_a = "11111111111111111111111111111111"
        s_b = "22222222222222222222222222222222"

        def mk_raw(sid: str) -> dict:
            return {
                "timestamp": 1796996000000,
                "source_session": sid,
                "waypoint_ready": True,
                "is_mission_active": False,
                "active_mission_script": "freeroam",
                "protagonist": "Franklin",
                "is_cutscene_active": False,
                "is_player_control_on": True,
                "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                "player_status": {
                    "hp": 100,
                    "max_hp": 100,
                    "money": 12345,
                    "wanted_level": 3,
                    "vehicle": "Buffalo (HP: 900/1000)",
                },
                "nearby_police": [],
                "active_objectives": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            state_path = Path(tmp) / "escape_state.json"
            route_path = Path(tmp) / "route.json"

            # (A) Recording starts in Session A, game switches to Session B before ASR returns "启动撤离"
            local_adapter = Gta5Adapter(
                escape_route_path=route_path,
                escape_state_path=state_path,
                waypoint_dir=wp_dir,
            )
            frame_a = local_adapter.transform(mk_raw(s_a)).model_dump(mode="json")
            frame_b = local_adapter.transform(mk_raw(s_b)).model_dump(mode="json")
            scope_a = frame_a["extensions"]["guide_scope"]

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), \
                    patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True, auto_analysis=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)
            ctrl._auto._escape_state_path = state_path
            ctrl._auto._escape_route_path = route_path
            ctrl._on_telemetry(frame_a)
            ctrl._auto._latest_frame = frame_a

            captured_events: list[dict] = []
            ctrl.voice_event.connect(captured_events.append)
            rec_entered = threading.Event()
            rec_release = threading.Event()

            def record_switch_to_b(release_event, on_partial=None):
                rec_entered.set()
                rec_release.wait(timeout=3.0)
                return "启动撤离"

            fake_loop = MagicMock()
            fake_loop.is_running.return_value = True
            ctrl._loop = fake_loop
            with patch.object(ctrl._voice_audio, "record", side_effect=record_switch_to_b), \
                    patch.object(ctrl._voice_audio, "_stream_turn", new_callable=AsyncMock), \
                    patch("core.hud_overlay.asyncio.run_coroutine_threadsafe") as mock_submit:
                ctrl._start_voice_capture()
                mock_submit.assert_called_once()
                submitted_coro = mock_submit.call_args.args[0]
                turn_task = asyncio.create_task(submitted_coro)
                while not rec_entered.is_set():
                    await asyncio.sleep(0.01)
                # Session switches to B on main Qt thread while recording is in flight!
                ctrl._on_telemetry(frame_b)
                ctrl._auto._latest_frame = frame_b
                app.processEvents()
                rec_release.set()
                await turn_task
                app.processEvents()

            self.assertFalse(read_control_state(state_path).get("active"))
            self.assertTrue(any(ev.get("kind") == "error" for ev in captured_events))
            self.assertFalse(any(ev.get("kind") == "command_handled" for ev in captured_events))

            # Direct HUD hook & AutoAnalyzer.command re-check before execution
            ctrl._on_telemetry(frame_b)
            ctrl._auto._latest_frame = frame_b
            hook_res = ctrl._voice_command_hook("启动撤离", expected_scope=scope_a, expected_session=s_a)
            self.assertTrue(isinstance(hook_res, dict) and hook_res.get("blocked") is True)
            self.assertFalse(read_control_state(state_path).get("active"))

            auto_res = ctrl._auto.command("启动撤离", expected_scope=scope_a, expected_session=s_a)
            self.assertIn("取消", auto_res.title)
            self.assertFalse(read_control_state(state_path).get("active"))

            # (B) Session switches BETWEEN scheduling and execution in /ws/voice & guide_agent
            agent = self.app[GUIDE_AGENT_KEY]
            server_adapter = agent.adapters["gta5"]
            old_wp_dir = server_adapter._waypoint_dir
            server_adapter._waypoint_dir = wp_dir
            self.addCleanup(setattr, server_adapter, "_waypoint_dir", old_wp_dir)
            agent.llm_client.config.api_key = "test-key"

            async def mock_synth(text: str, voice_id: str):
                yield _pcm_tone(80, 960)

            agent.llm_client.synthesize = mock_synth

            await self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": mk_raw(s_a)})
            live_scope_a = guide_scope(self.app[HUB_KEY].latest_frames["gta5"])

            entered = asyncio.Event()
            release = asyncio.Event()
            orig_ask_stream = agent.ask_voice_stream

            async def paused_ask_stream(req, frame, **kwargs):
                entered.set()
                await release.wait()
                async for ev in orig_ask_stream(req, frame, **kwargs):
                    yield ev

            with patch.object(agent, "ask_voice_stream", side_effect=paused_ask_stream):
                ws = await self.client.ws_connect("/ws/voice")
                await ws.send_json({
                    "game_id": "gta5",
                    "question": "帮我导航到最近藏身点",
                    "voice_id": "stella",
                    "auto_screen": False,
                    "guide_scope": live_scope_a,
                })
                await asyncio.wait_for(entered.wait(), timeout=3.0)
                # Switch to Session B AFTER /ws/voice scheduled _run_reply() and BEFORE execution!
                await self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": mk_raw(s_b)})
                release.set()
                msgs = []
                async for msg in ws:
                    if msg.type == 1:
                        msgs.append(json.loads(msg.data))
                await ws.close()

            self.assertTrue(any(m.get("code") == "guide_context_changed" for m in msgs), f"got={msgs}")
            self.assertFalse((wp_dir / f"sgg-waypoint-{s_a}.json").exists())
            self.assertFalse((wp_dir / f"sgg-waypoint-{s_b}.json").exists())

            # (C) Missing / empty guide_scope blocks ALL waypoint writes while preserving read-only Q&A
            wp_b = wp_dir / f"sgg-waypoint-{s_b}.json"
            wp_b.unlink(missing_ok=True)
            for empty_scope in (None, ""):
                with self.subTest(channel="ws_voice", empty_scope=empty_scope):
                    # Write command with empty/missing scope -> MUST NOT write waypoint
                    ws = await self.client.ws_connect("/ws/voice")
                    payload: dict = {"game_id": "gta5", "question": "帮我导航到最近藏身点", "auto_screen": False}
                    if empty_scope is not None:
                        payload["guide_scope"] = empty_scope
                    await ws.send_json(payload)
                    async for _ in ws:
                        pass
                    await ws.close()
                    self.assertFalse(wp_b.exists())

                    # Read-only Q&A with empty/missing scope -> MUST still succeed
                    ws_ro = await self.client.ws_connect("/ws/voice")
                    ro_payload: dict = {"game_id": "gta5", "question": "还有多少钱", "auto_screen": False}
                    if empty_scope is not None:
                        ro_payload["guide_scope"] = empty_scope
                    await ws_ro.send_json(ro_payload)
                    ro_texts: list[str] = []
                    async for msg in ws_ro:
                        if msg.type == 1:
                            d = json.loads(msg.data)
                            if "text_delta" in d:
                                ro_texts.append(d["text_delta"])
                    await ws_ro.close()
                    self.assertIn("美元", "".join(ro_texts))

                with self.subTest(channel="http_guide_ask", empty_scope=empty_scope):
                    ask_payload: dict = {"game_id": "gta5", "question": "帮我导航到最近藏身点", "screen_mode": "never"}
                    if empty_scope is not None:
                        ask_payload["guide_scope"] = empty_scope
                    async with self.client.post("/api/v1/guide/ask", json=ask_payload) as resp:
                        self.assertEqual(resp.status, 200)
                    self.assertFalse(wp_b.exists())

                    ro_ask: dict = {"game_id": "gta5", "question": "最近藏身点在哪", "screen_mode": "never"}
                    if empty_scope is not None:
                        ro_ask["guide_scope"] = empty_scope
                    async with self.client.post("/api/v1/guide/ask", json=ro_ask) as resp:
                        self.assertEqual(resp.status, 200)
                        ro_data = await resp.json()
                    self.assertIn("藏身点", ro_data["hud_hint"]["title"])
                    self.assertFalse(wp_b.exists())

    async def test_round5_timeout_and_missing_scope_block_local_escape_but_preserve_readonly_qa(self) -> None:
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController
        from games.gta5.adapter import Gta5Adapter
        from games.gta5.demo_routes import read_control_state

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])

        s_a = "aaaa1111aaaa1111aaaa1111aaaa1111"

        def mk_raw(sid: str) -> dict:
            return {
                "timestamp": 1796999500000,
                "source_session": sid,
                "waypoint_ready": True,
                "is_mission_active": False,
                "active_mission_script": "freeroam",
                "protagonist": "Franklin",
                "is_cutscene_active": False,
                "is_player_control_on": True,
                "location": {"x": -590.0, "y": -1640.0, "z": 27.0, "heading": 90.0, "zone_name": "La Puerta"},
                "player_status": {
                    "hp": 100,
                    "max_hp": 100,
                    "money": 8888,
                    "wanted_level": 3,
                    "vehicle": "Buffalo (HP: 900/1000)",
                },
                "nearby_police": [],
                "active_objectives": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            wp_dir = Path(tmp) / "wp"
            state_path = Path(tmp) / "escape_state.json"
            route_path = Path(tmp) / "route.json"
            local_adapter = Gta5Adapter(
                escape_route_path=route_path,
                escape_state_path=state_path,
                waypoint_dir=wp_dir,
            )
            frame_a = local_adapter.transform(mk_raw(s_a)).model_dump(mode="json")

            with patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False), \
                    patch("games.gta5.auto_analysis.OpenAICompatibleLlmClient"):
                ctrl = HudAppController(app, "http://127.0.0.1:17899", "gta5", pinned=True, auto_analysis=True)
            self.addCleanup(ctrl.hud.hide)
            self.addCleanup(ctrl.collectibles_hud.hide)
            ctrl._auto._escape_state_path = state_path
            ctrl._auto._escape_route_path = route_path
            fake_loop = MagicMock()
            fake_loop.is_running.return_value = True
            ctrl._loop = fake_loop

            # (1a) HUD frame expires BEFORE recording -> _auto._latest_frame cleared & "启动撤离" MUST NOT activate
            ctrl._on_telemetry(frame_a)
            self.assertIsNotNone(ctrl._auto._latest_frame)
            ctrl._expire_frame()
            app.processEvents()
            self.assertIsNone(ctrl._latest_frame)
            self.assertIsNone(ctrl._auto._latest_frame)

            # Even if analyzer still held a stale cached frame, explicit current_frame=None & timeout recording MUST block
            ctrl._auto._latest_frame = frame_a
            res_none_frame = ctrl._auto.command("启动撤离", current_frame=None)
            self.assertIn("无法启动", res_none_frame.title)
            self.assertFalse(read_control_state(state_path).get("active"))

            res_none_scope = ctrl._auto.command("启动撤离", expected_scope=None, expected_session=s_a)
            self.assertIn("取消", res_none_scope.title)
            self.assertFalse(read_control_state(state_path).get("active"))

            events_timeout: list[dict] = []
            ctrl.voice_event.connect(events_timeout.append)
            with patch.object(ctrl._voice_audio, "record", return_value="启动撤离"), \
                    patch.object(ctrl._voice_audio, "_stream_turn", new_callable=AsyncMock) as mock_stream, \
                    patch("core.hud_overlay.asyncio.run_coroutine_threadsafe") as mock_submit:
                ctrl._start_voice_capture()
                mock_submit.assert_called_once()
                await mock_submit.call_args.args[0]
                app.processEvents()
            self.assertFalse(read_control_state(state_path).get("active"))
            self.assertTrue(any(ev.get("kind") == "error" for ev in events_timeout))
            self.assertFalse(any(ev.get("kind") == "command_handled" for ev in events_timeout))
            mock_stream.assert_not_awaited()

            # Read-only Q&A after timeout MUST still forward to /ws/voice with guide_scope=None
            with patch.object(ctrl._voice_audio, "record", return_value="还有多少钱"), \
                    patch.object(ctrl._voice_audio, "_stream_turn", new_callable=AsyncMock) as mock_stream_ro, \
                    patch("core.hud_overlay.asyncio.run_coroutine_threadsafe") as mock_submit_ro:
                ctrl._start_voice_capture()
                mock_submit_ro.assert_called_once()
                await mock_submit_ro.call_args.args[0]
                app.processEvents()
            mock_stream_ro.assert_awaited_once()
            self.assertEqual(mock_stream_ro.call_args.kwargs["payload"]["question"], "还有多少钱")
            self.assertIsNone(mock_stream_ro.call_args.kwargs["payload"]["guide_scope"])

            # (1b) Valid source_session frame with missing or empty guide_scope MUST block local "启动撤离"
            for bad_scope in (None, ""):
                with self.subTest(bad_scope=bad_scope):
                    bad_frame = json.loads(json.dumps(frame_a))
                    if bad_scope is None:
                        bad_frame["extensions"].pop("guide_scope", None)
                    else:
                        bad_frame["extensions"]["guide_scope"] = bad_scope
                    ctrl._on_telemetry(bad_frame)
                    app.processEvents()

                    # Voice recording "启动撤离" MUST NOT activate escape
                    events_bad: list[dict] = []
                    ctrl.voice_event.connect(events_bad.append)
                    with patch.object(ctrl._voice_audio, "record", return_value="启动撤离"), \
                            patch.object(ctrl._voice_audio, "_stream_turn", new_callable=AsyncMock) as mock_stream_bad, \
                            patch("core.hud_overlay.asyncio.run_coroutine_threadsafe") as mock_submit_bad:
                        ctrl._start_voice_capture()
                        mock_submit_bad.assert_called_once()
                        await mock_submit_bad.call_args.args[0]
                        app.processEvents()
                    self.assertFalse(read_control_state(state_path).get("active"))
                    self.assertTrue(any(ev.get("kind") == "error" for ev in events_bad))
                    self.assertFalse(any(ev.get("kind") == "command_handled" for ev in events_bad))
                    mock_stream_bad.assert_not_awaited()

                    # Direct HUD hook, QuickAsk, and AutoAnalyzer.command MUST all refuse
                    hook_bad = ctrl._voice_command_hook("启动撤离")
                    self.assertTrue(isinstance(hook_bad, dict) and hook_bad.get("blocked") is True)
                    self.assertFalse(read_control_state(state_path).get("active"))

                    ctrl._on_quick_ask_submitted("启动撤离", "direction", "", False)
                    self.assertFalse(read_control_state(state_path).get("active"))

                    direct_bad = ctrl._auto.command("启动撤离")
                    self.assertIn("无法启动", direct_bad.title)
                    self.assertFalse(read_control_state(state_path).get("active"))

                    # Read-only Q&A on missing/empty guide_scope frame MUST still forward to /ws/voice
                    with patch.object(ctrl._voice_audio, "record", return_value="还有多少钱"), \
                            patch.object(ctrl._voice_audio, "_stream_turn", new_callable=AsyncMock) as mock_stream_ro2, \
                            patch("core.hud_overlay.asyncio.run_coroutine_threadsafe") as mock_submit_ro2:
                        ctrl._start_voice_capture()
                        mock_submit_ro2.assert_called_once()
                        await mock_submit_ro2.call_args.args[0]
                        app.processEvents()
                    mock_stream_ro2.assert_awaited_once()
                    self.assertEqual(mock_stream_ro2.call_args.kwargs["payload"]["question"], "还有多少钱")
                    self.assertIsNone(mock_stream_ro2.call_args.kwargs["payload"]["guide_scope"])

            # Verify server /ws/voice answers read-only Q&A cleanly when guide_scope is None or ""
            agent = self.app[GUIDE_AGENT_KEY]
            agent.llm_client.config.api_key = "test-key"

            async def mock_synth(text: str, voice_id: str):
                yield _pcm_tone(80, 960)

            agent.llm_client.synthesize = mock_synth
            await self.client.post("/api/v1/telemetry", json={"adapter_game_id": "gta5", "raw": mk_raw(s_a)})
            for empty_sc in (None, ""):
                ws_ro = await self.client.ws_connect("/ws/voice")
                pl: dict = {"game_id": "gta5", "question": "还有多少钱", "auto_screen": False}
                if empty_sc is not None:
                    pl["guide_scope"] = empty_sc
                await ws_ro.send_json(pl)
                texts: list[str] = []
                async for msg in ws_ro:
                    if msg.type == 1:
                        d = json.loads(msg.data)
                        if "text_delta" in d:
                            texts.append(d["text_delta"])
                await ws_ro.close()
                self.assertIn("8888", "".join(texts))


class LocalTtsAndWebSocketTest(AioHTTPTestCase):
    async def get_application(self):
        return create_app()

    async def test_local_voice_uses_windows_pcm_without_remote_call(self) -> None:
        from core.llm_client import LlmConfig, OpenAICompatibleLlmClient

        client = OpenAICompatibleLlmClient(LlmConfig(api_key=None))
        fake_pcm = _pcm_tone(600, 960)
        with patch("core.llm_client._synthesize_windows_pcm", return_value=fake_pcm) as mock_win, \
                patch.object(client, "_synthesize_remote") as mock_remote:
            chunks = [chunk async for chunk in client.synthesize("你好，本地语音。", voice_id="local")]
        mock_remote.assert_not_called()
        mock_win.assert_called_once_with("你好，本地语音。")
        self.assertEqual(b"".join(chunks), fake_pcm)
        self.assertEqual(len(b"".join(chunks)) % 2, 0)
        await client.aclose()

    async def test_remote_tts_failure_falls_back_only_before_streaming(self) -> None:
        from core.llm_client import LlmClientError, LlmConfig, OpenAICompatibleLlmClient

        client = OpenAICompatibleLlmClient(LlmConfig(api_key="test-key", base_url="https://example.invalid/v1"))
        fake_pcm = _pcm_tone(500, 480)

        async def fail_before_audio(_text: str, _voice: str):
            raise LlmClientError("TTS HTTP 404: Not Found")
            yield b""

        with patch("core.llm_client.sys.platform", "win32"), \
                patch("core.llm_client._synthesize_windows_pcm", return_value=fake_pcm) as mock_win, \
                patch.object(client, "_synthesize_remote", side_effect=fail_before_audio):
            chunks = [chunk async for chunk in client.synthesize("测试回退", voice_id="stella")]
        mock_win.assert_called_once_with("测试回退")
        self.assertEqual(b"".join(chunks), fake_pcm)

        async def fail_after_audio(_text: str, _voice: str):
            yield fake_pcm
            raise LlmClientError("TTS connection reset")

        with patch("core.llm_client.sys.platform", "win32"), \
                patch("core.llm_client._synthesize_windows_pcm", return_value=fake_pcm) as mock_win2, \
                patch.object(client, "_synthesize_remote", side_effect=fail_after_audio):
            with self.assertRaises(LlmClientError):
                _ = [chunk async for chunk in client.synthesize("不要重复播报", voice_id="stella")]
        mock_win2.assert_not_called()
        await client.aclose()

    async def test_ws_voice_local_returns_pcm_frames_and_ok_metrics(self) -> None:
        from core.llm_client import LlmConfig, OpenAICompatibleLlmClient

        self.app[GUIDE_AGENT_KEY].llm_client = OpenAICompatibleLlmClient(LlmConfig(api_key=None))
        await self.client.post("/api/v1/telemetry", json={
            "schema_version": "1.0",
            "game_id": "gta5",
            "timestamp": "2026-12-26T00:00:00Z",
            "capabilities": {"vitals": True},
            "vitals": {"health": 80, "max_health": 100, "health_ratio": 0.8},
        })
        fake_pcm = _pcm_tone(700, 1200)
        with patch("core.llm_client._synthesize_windows_pcm", return_value=fake_pcm) as mock_win:
            ws = await self.client.ws_connect("/ws/voice")
            await ws.send_json({
                "game_id": "gta5",
                "question": "我现在剩多少血",
                "voice_id": "local",
                "auto_screen": False,
            })
            pcm_parts: list[bytes] = []
            metrics: dict | None = None
            errors: list[dict] = []
            async for msg in ws:
                if msg.type == 2:
                    pcm_parts.append(bytes(msg.data))
                elif msg.type == 1:
                    data = json.loads(msg.data)
                    if "metrics" in data:
                        metrics = data["metrics"]
                    elif data.get("code") and data.get("error"):
                        errors.append(data)
            await ws.close()

        self.assertTrue(mock_win.called)
        self.assertEqual(errors, [])
        joined = b"".join(pcm_parts)
        self.assertGreater(len(joined), 0)
        self.assertEqual(len(joined) % 2, 0)
        self.assertIsNotNone(metrics)
        self.assertIsNotNone(metrics.get("first_pcm_ms"))
        self.assertEqual(metrics.get("tts_diagnosis"), "ok")
        self.assertNotIn("code", metrics)
        await self.app[GUIDE_AGENT_KEY].llm_client.aclose()
