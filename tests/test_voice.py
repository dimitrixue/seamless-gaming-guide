from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web, WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from pydantic import ValidationError

from core.guide_agent import LlmGuideAgent
from core.hotkeys import HotkeyBindings, load_hotkey_bindings
from core.interfaces import GuideRequest
from core.knowledge import FileKnowledgeEngine
from core.models import HudHint
from core.screen_capture import ScreenCaptureService
from core.server import create_app
from core.state_hub import StateHub
from core.voice import (SentenceSplitter, SpeechPipeline, VoiceSettings, VoiceTurn, fresh_frame,
                        load_settings, save_settings)
from core.voice_audio import VoiceAudio
from core.voice_context import summarize_extensions
from tests.test_sr2_review import live_frame


class FakeClient:
    is_configured = True
    def __init__(self, texts=None, broken_tts=False):
        self.texts = texts or ["先检查附近的平台。"]
        self.messages = []
        self.broken_tts = broken_tts

    async def chat_stream(self, messages, **kwargs):
        self.messages.append(messages)
        for text in self.texts:
            yield text

    async def synthesize(self, text, voice_id):
        if self.broken_tts:
            raise RuntimeError("tts disabled")
        await asyncio.sleep(.002)
        yield b"\x00\x00" * 960


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_hotkeys_and_settings(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "hotkeys.json"
            path.write_text('{"progressive_guide":"Alt+Q"}')
            bindings = load_hotkey_bindings(path)
            self.assertEqual(bindings.progressive_guide, "Alt+Q")
            self.assertEqual(bindings.voice_ptt, "F1")
            self.assertEqual(bindings.fade_hint, "F2")
            path = Path(folder) / "voice.json"
            settings = VoiceSettings(auto_screen=False, duck_percent=60)
            save_settings(settings, path)
            self.assertEqual(load_settings(path), settings)
        with self.assertRaises(ValidationError):
            VoiceTurn(game_id="safe", question="test", voice_id="../unsafe")

    def test_splitter_bounded_and_no_location_tokens(self):
        split = SentenceSplitter()
        result = []
        for part in ["你好先检查附近，", "发现{", "{loc:hidden", "}}平台后再走。", "字" * 300]:
            result += split.feed(part)
        result += split.feed("", final=True)
        text = "".join(result)
        self.assertNotIn("loc", text)
        self.assertNotIn("hidden", text)
        self.assertLessEqual(len(text), 160)
        self.assertTrue(result[0].endswith("，"))

    async def test_ordered_pcm_and_tts_failure(self):
        class TTS(FakeClient):
            async def synthesize(self, text, voice):
                if text == "1":
                    await asyncio.sleep(.03)
                yield text.encode() * 2
        output = []
        async def send(block):
            output.append(block)
        with TemporaryDirectory() as folder:
            pipe = SpeechPipeline(TTS(), "default", send, Path(folder))
            try:
                await pipe.put("1")
                await pipe.put("2")
                await pipe.finish()
                self.assertEqual(output, [b"11", b"22"])
            finally:
                await pipe.close()
            pipe = SpeechPipeline(FakeClient(broken_tts=True), "default", send, Path(folder))
            try:
                await pipe.put("failure")
                await pipe.finish()
                self.assertTrue(pipe.failed)
            finally:
                await pipe.close()

    async def test_stale_frame_and_capabilities(self):
        hub = StateHub()
        frame = live_frame()
        await hub.ingest(frame)
        self.assertIsNotNone(fresh_frame(hub, frame.game_id))
        frame.meta = {"source_age_sec": 8}
        self.assertIsNone(fresh_frame(hub, frame.game_id))
        frame.meta = None
        frame.timestamp = (datetime.now(timezone.utc) - timedelta(seconds=4)).isoformat()
        self.assertIsNone(fresh_frame(hub, frame.game_id))

    async def test_websocket_text_pcm_and_fallback(self):
        fake = FakeClient(broken_tts=True)
        engine = FileKnowledgeEngine()
        agent = LlmGuideAgent(engine, fake, None)
        app = create_app(guide_agent=agent, screen_capture=SimpleNamespace())
        async with TestClient(TestServer(app)) as client:
            frame = live_frame()
            await client.post("/api/v1/telemetry", json=frame.model_dump(mode="json"))
            async with client.ws_connect("/ws/voice") as ws:
                await ws.send_json({"game_id": frame.game_id, "question": "我现在该干嘛", "auto_screen": False,
                                    "recent_hud_hint": "[L1] 观察平台"})
                messages = [msg.json() async for msg in ws if msg.type == WSMsgType.TEXT]
            self.assertTrue(any("answer" in msg for msg in messages))
            self.assertTrue(any((msg.get("metrics") or {}).get("code") == "tts_failed" for msg in messages))
            self.assertIn("观察平台", json.dumps(fake.messages, ensure_ascii=False))
            fake.broken_tts = False
            async with client.ws_connect("/ws/voice") as ws:
                await ws.send_json({"game_id": frame.game_id, "question": "我在哪"})
                messages = [msg async for msg in ws]
            self.assertTrue(any(msg.type == WSMsgType.BINARY for msg in messages))

    async def test_origin_and_invalid_turn_rejected(self):
        async with TestClient(TestServer(create_app())) as client:
            with self.assertRaises(Exception):
                await client.ws_connect("/ws/voice", headers={"Origin": "https://invalid.example"})
            async with client.ws_connect("/ws/voice") as ws:
                await ws.send_json({"game_id": "test", "question": "hi", "unexpected": True})
                message = await ws.receive_json()
                self.assertEqual(message["code"], "turn_failed")

    async def test_disconnect_cancels_pending_inference(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        class Slow(FakeClient):
            async def chat_stream(self, messages, **kwargs):
                entered.set()
                try:
                    await asyncio.sleep(10)
                    yield "late"
                finally:
                    cancelled.set()
        agent = LlmGuideAgent(FileKnowledgeEngine(), Slow(), None)
        async with TestClient(TestServer(create_app(guide_agent=agent, screen_capture=SimpleNamespace()))) as client:
            frame = live_frame()
            await client.post("/api/v1/telemetry", json=frame.model_dump(mode="json"))
            ws = await client.ws_connect("/ws/voice")
            await ws.send_json({"game_id": frame.game_id, "question": "怎么走", "auto_screen": False})
            await asyncio.wait_for(entered.wait(), 1)
            await ws.close()
            await asyncio.wait_for(cancelled.wait(), .2)

    async def test_privacy_capture_never_falls_back(self):
        service = ScreenCaptureService()
        with patch("core.screen_capture._foreground_game_window", return_value=None), patch(
                "core.screen_capture.ImageGrab.grab") as grab:
            result = service.capture("unconfigured_game", game_only=True, save=True)
            self.assertFalse(result.ok)
            grab.assert_not_called()
            self.assertIsNone(result.saved_path)

    async def test_visual_escalation_uses_safe_capture(self):
        frame = live_frame()
        fake = FakeClient(["[NEED_", "SCREEN]"])
        capture = SimpleNamespace(capture=lambda *args, **kwargs: SimpleNamespace(ok=False))
        agent = LlmGuideAgent(FileKnowledgeEngine(), fake, capture)
        request = GuideRequest(frame.game_id, "这个机关是什么", voice=True, screen_mode="auto")
        with patch.object(capture, "capture", wraps=capture.capture) as take:
            events = [e async for e in agent.ask_voice_stream(request, frame)]
        take.assert_called_once_with(frame.game_id, save=False, game_only=True)
        self.assertTrue(any(e.get("bridge") for e in events))
        fake.messages.clear()
        request.screen_mode = "never"
        events = [e async for e in agent.ask_voice_stream(request, frame)]
        self.assertFalse(any(e.get("bridge") for e in events))

    def test_extension_summary_keeps_inventory_drops_personal_paths(self):
        result = summarize_extensions({"inventory": [{"name": "测试资源", "count": 3}],
                                       "raw_snapshot": {"secret": 1}, "save_key": "private",
                                       "debug_path": "private", "current_weapon": {"name": "工具"}})
        self.assertEqual(result["inventory"][0]["count"], 3)
        self.assertNotIn("save_key", result)
        self.assertNotIn("raw_snapshot", result)
        self.assertNotIn("debug_path", result)

    async def test_cancelled_input_never_uploads_audio_or_text(self):
        audio = VoiceAudio()
        release, interrupted = threading.Event(), threading.Event()
        try:
            for words in ("取消", ""):
                with patch.object(audio, "record", return_value=words), patch.object(audio, "request", new_callable=AsyncMock) as send:
                    await audio.run("http://unused", {}, VoiceSettings(), release, interrupted, lambda e: None, [])
                    send.assert_not_called()
        finally:
            audio.shutdown()

    async def test_pcm_odd_tail_and_user_interruption_restore_audio(self):
        audio = VoiceAudio()
        written, cleaned = [], []
        audio.stack = SimpleNamespace(close=lambda: cleaned.append(True))
        audio.output = SimpleNamespace(write=lambda data: written.append(data))
        interrupted = threading.Event()
        async def endpoint(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive_json()
            await ws.send_bytes(b"1")
            await ws.send_bytes(b"234")
            await ws.close()
            return ws
        app = web.Application()
        app.router.add_get("/ws/voice", endpoint)
        try:
            with patch.object(audio, "prepare", return_value=True), patch.object(audio, "start_duck"):
                async with TestServer(app) as server:
                    await audio.request(str(server.make_url("")).rstrip("/"), {}, VoiceSettings(), interrupted,
                                        lambda e: None, [])
            self.assertEqual(b"".join(written), b"1234")
            self.assertTrue(cleaned)
        finally:
            audio.shutdown()


class HudVoiceTests(unittest.TestCase):
    def setUp(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from core import hud_overlay as ui
        self.app = ui.QApplication.instance() or ui.QApplication([])
        self.enterContext(patch.object(ui.HudAppController, "_setup_tray"))
        self.enterContext(patch.object(ui.Win32HotkeyManager, "reload", return_value={}))
        self.enterContext(patch.object(ui, "_set_win32_clickthrough"))
        self.enterContext(patch.object(ui, "find_game_window_rect", return_value=None))
        self.ctl = ui.HudAppController(self.app, "http://unused", "slime_rancher2")
        self.addCleanup(self.app.removeNativeEventFilter, self.ctl.hotkey_mgr)
        self.addCleanup(self.ctl.shutdown)

    def test_hidden_voice_reply_cached_and_restored(self):
        ctl = self.ctl
        ctl._voice_ui_hidden = True
        answer = {"hud_hint": HudHint(game_id="slime_rancher2", hint_level="approach",
                                     title="语音", body="测试内容").model_dump(mode="json")}
        ctl._on_turn_event({"kind": "reply", "answer": answer}, ctl._voice_seq)
        self.assertFalse(ctl.hud.isVisible())
        ctl._handle_hotkey_action("toggle_hud")
        self.assertTrue(ctl.hud.isVisible())
        self.assertIn("测试内容", ctl.hud._body_label.text())

    def test_fade_does_not_interrupt_voice_but_context_switch_does(self):
        ctl = self.ctl
        frame = live_frame()
        ctl._on_telemetry(frame.model_dump(mode="json"))
        ctl._last_altg_hint = "提示"
        ctl._voice_active = True
        ctl._voice_interrupt = threading.Event()
        ctl.hud.show_status("测试")
        ctl._handle_hotkey_action("fade_hint")
        self.assertFalse(ctl._voice_interrupt.is_set())
        self.assertEqual(ctl._last_altg_hint, "提示")
        ctl._voice_interrupt = threading.Event()
        frame.extensions["context_epoch"] = "other"
        ctl._on_telemetry(frame.model_dump(mode="json"))
        self.assertTrue(ctl._voice_interrupt.is_set())
        self.assertIsNone(ctl._last_altg_hint)

    def test_stale_voice_event_is_ignored(self):
        seq = self.ctl._voice_seq
        self.ctl._cancel_voice()
        self.ctl._on_turn_event({"kind": "reply", "text_delta": "迟到"}, seq)
        self.assertEqual(self.ctl._voice_text, "")
