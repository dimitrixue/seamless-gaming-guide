"""No microphone, real screenshots, system volume changes or paid requests."""

import asyncio
import ctypes
import importlib.util
import wave
from contextlib import nullcontext
import json
import os
import sys
import threading
import tempfile
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from aiohttp import web, WSMsgType
from PIL import Image

from core.guide_agent import LlmGuideAgent
from core.hotkeys import HotkeyBindings
from core.knowledge import FileKnowledgeEngine
from core.llm_client import LlmConfig, OpenAICompatibleLlmClient
from core.models import MetaInfo, TelemetryFrame
from core.screen_capture import CapturedFrame, ScreenCaptureService, WindowMatch
from core.server import create_app
from core.state_hub import StateHub
from core.voice import BRIDGE, SentenceSplitter, SpeechPipeline, VoiceSettings, VoiceTurn, fresh_frame
from core.voice_audio import VoiceAudio, duck_game
from tests.http_case import HttpTestCase

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


class VoiceServerTests(HttpTestCase):
    async def get_application(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch("core.voice.CACHE_DIR", Path(self.temp.name)))
        self.calls = []
        self.tokens = ["沿路", "向前走。"]
        self.reject_thinking = False
        self.hold = None
        self.hub = StateHub()
        self.capture = Mock()
        self.capture.capture.return_value = CapturedFrame(ok=True, source="game_window", image_base64="YQ==")
        from core.voice_tts import TtsConfig
        llm = OpenAICompatibleLlmClient(
            LlmConfig(api_key="test", base_url="http://127.0.0.1:0"), TtsConfig(provider="legacy")
        )
        self.agent = LlmGuideAgent(FileKnowledgeEngine(), llm, self.capture)
        app = create_app(hub=self.hub, screen_capture=self.capture, guide_agent=self.agent)

        async def chat(request):
            self.calls.append(await request.json())
            payload = self.calls[-1]
            if self.reject_thinking and "thinking" in payload:
                raise web.HTTPBadRequest(text="unsupported thinking")
            if payload.get("stream"):
                resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
                await resp.prepare(request)
                tokens = self.tokens
                if isinstance(tokens, dict):
                    tokens = tokens[isinstance(payload["messages"][-1]["content"], list)]
                for token in tokens:
                    event = json.dumps({"choices": [{"delta": {"content": token}}]}, ensure_ascii=False)
                    raw = f"data: {event}\r\n\r\n".encode()
                    await resp.write(raw[:-9])
                    await resp.write(raw[-9:])
                if self.hold:
                    await asyncio.wait_for(self.hold.wait(), 3)
                await resp.write(b"data: [DONE]\n\n")
                return resp
            body = json.dumps({"title": "路线", "body": "沿路向前走。"})
            return web.json_response({"choices": [{"message": {"content": body}}]})

        async def tts(request):
            self.calls.append(await request.json())
            if self.reject_audio:
                raise web.HTTPServiceUnavailable()
            return web.Response(body=b"abcd", content_type="audio/pcm")

        self.reject_audio = False
        app.router.add_post("/v1/chat/completions", chat)
        app.router.add_post("/v1/tools/tts", tts)
        return app

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.url = str(self.client.make_url("/")).rstrip("/")
        self.agent.llm_client.config.base_url = self.url + "/v1"
        self.frame = TelemetryFrame(game_id="re4_remake", timestamp="now", region={"chapter": 1},
                                    capabilities={"objective": True, "region": True, "vitals": True},
                                    objective={"current_text": "前往湖畔", "current_id": 12})
        await self.hub.ingest(self.frame)

    async def connect(self, question, auto=True):
        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json(dict(game_id=self.frame.game_id, question=question, auto_screen=auto, voice_id="tide"))
        return ws

    async def collect(self, ws):
        events, pcm = [], []
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                events.append(msg.json())
            else:
                pcm.append(msg.data)
        return events, pcm

    async def answer(self, ws):
        while True:
            data = await ws.receive_json()
            if "answer" in data:
                return data["answer"]

    async def test_voice_round_trip_real_ws_http_fake_audio(self):
        events = []
        speaker = Mock()
        audio = VoiceAudio()
        self.addCleanup(audio.close)
        self.addAsyncCleanup(audio.aclose)
        with patch("core.voice_audio.record", return_value="帮我看看画面"), \
             patch("core.voice_audio.audio_stream", return_value=nullcontext(speaker)):
            await audio._run(self.url, self.frame.game_id, VoiceSettings(voice_id="tide"), [],
                             lambda *args: events.append(args), threading.Event(), False)
        self.assertEqual([k for k, v in events if k != "metrics"],
                         ["thinking", "text_delta", "text_delta", "answer", "playing", "done"], events)
        self.assertTrue(dict(events)["answer"]["used_screen"])
        metrics = {k for kind, data in events if kind == "metrics" for k in data}
        self.assertTrue({"ws_connect_ms", "llm_ttft_ms", "tts_ttfb_ms", "audio_open_ms",
                         "fast_path", "tts_cache_hit"} <= metrics)
        self.capture.capture.assert_called_once_with("re4_remake", image_path=None, image_base64=None,
                                                     save=False, game_only=True)
        self.assertEqual(self.calls[0]["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", self.calls[0])
        self.assertEqual(self.calls[1], {"text": "沿路向前走。", "format": "pcm", "voice_id": "tide"})
        speaker.write.assert_called_once_with(b"abcd", exception_on_underflow=False)
        speaker.stop_stream.assert_called_once()

    @patch("core.voice_tts._render", side_effect=RuntimeError("SAPI unavailable"))
    async def test_current_objective_skips_llm_and_keeps_text_if_tts_fails(self, _offline_renderer):
        self.reject_audio = True
        ws = await self.connect("我现在的目标是什么")
        self.assertIn("湖畔", (await ws.receive_json())["answer"]["hud_hint"]["body"])
        self.assertIn("error", await ws.receive_json())
        self.assertEqual(len(self.calls), 1)
        self.capture.capture.assert_not_called()
        await ws.close()

    async def test_correction_is_ephemeral_and_context_scoped(self):
        with patch.object(self.agent, "_log_correction") as log:
            ws = await self.connect("纠正一下我已经到湖畔了")
            self.assertTrue((await self.answer(ws))["correction_applied"])
            await ws.close()
            log.assert_not_called()
        self.frame.region.chapter = 2
        ws = await self.connect("看看画面", False)
        self.assertFalse((await self.answer(ws))["correction_applied"])
        self.capture.capture.assert_not_called()
        await ws.close()

    async def test_stale_game_never_sends_image_or_old_objective(self):
        self.frame.meta = MetaInfo(source_age_sec=6)
        self.assertIsNone(fresh_frame(self.hub, self.frame.game_id))
        ws = await self.connect("帮我看看画面")
        await ws.receive_json()
        self.assertNotIn("湖畔", str(self.calls[0]))
        self.capture.capture.assert_not_called()
        await ws.close()

    async def test_opt_in_reminder_never_asks_a_model_or_takes_a_picture(self):
        from core.models import VitalsState, SessionState

        self.frame.vitals = VitalsState(health_ratio=0.2)
        for cutscene in (True, False, False):
            self.frame.session = SessionState(in_cutscene=cutscene)
            ws = await self.client.ws_connect("/ws/voice")
            await ws.send_json(dict(game_id=self.frame.game_id, question="提醒", reminder=True))
            msg = await ws.receive()
            self.assertEqual(msg.type, WSMsgType.CLOSE if cutscene else WSMsgType.BINARY)
            if not cutscene:
                await self.collect(ws)
            await ws.close()
        self.assertEqual(len(self.calls), 1)
        self.assertIn("生命值", self.calls[0]["text"])
        self.capture.capture.assert_not_called()

    async def test_interrupt_cancels_inference(self):
        started, stopped = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            try:
                await asyncio.sleep(60)
                yield "late"
            finally:
                stopped.set()

        self.agent.ask_voice_stream = delayed
        ws = await self.connect("怎么走")
        await asyncio.wait_for(started.wait(), 2)
        await ws.close()
        await asyncio.wait_for(stopped.wait(), 2)
        self.assertFalse(self.calls)

    async def test_sse_prefetch_order_before_done(self):
        self.tokens = ["先沿着小路向前走，", "再过桥。"]
        self.hold = asyncio.Event()
        second = asyncio.Event()

        async def synth(text, voice):
            if text == self.tokens[0]:
                await asyncio.wait_for(second.wait(), 2)
                yield b"11"
            else:
                second.set()
                yield b"22"

        self.agent.llm_client.synthesize = synth
        ws = await self.connect("路要怎么走")
        try:
            for delta in self.tokens:
                self.assertEqual(await ws.receive_json(), {"text_delta": delta})
            self.assertEqual(await ws.receive_bytes(timeout=2), b"11")
            self.assertEqual(await ws.receive_bytes(timeout=2), b"22")
        finally:
            self.hold.set()
        self.assertEqual((await self.answer(ws))["hud_hint"]["body"], "".join(self.tokens))
        await self.collect(ws)
        self.assertTrue(self.calls[0]["stream"])
        self.assertNotIn("response_format", self.calls[0])

    async def test_slow_audio_does_not_hold_sse_or_final_answer(self):
        self.tokens = ["先沿着小路向前走，", "再过桥。", "检查路口。", "进入大厅。", "沿楼梯上楼。"]
        original = web.WebSocketResponse.send_bytes
        started = asyncio.Event()
        calls = []

        async def slow_send(ws, data, *args, **kwargs):
            if not started.is_set():
                started.set()
                await asyncio.sleep(8.2)
            await original(ws, data, *args, **kwargs)

        async def synth(text, voice):
            calls.append(text)
            yield bytes([self.tokens.index(text), 0])

        self.agent.llm_client.synthesize = synth
        with patch.object(web.WebSocketResponse, "send_bytes", slow_send):
            ws = await self.connect("怎么走")
            await asyncio.wait_for(started.wait(), 2)
            answer = await asyncio.wait_for(self.answer(ws), 2)
            self.assertEqual(answer["hud_hint"]["body"], "".join(self.tokens))
            self.assertFalse(answer["fallback_used"])
            self.assertEqual(len(calls), 2)
            events, pcm = await asyncio.wait_for(self.collect(ws), 12)
        self.assertEqual(calls, self.tokens)
        self.assertEqual(pcm, [bytes([i, 0]) for i in range(len(self.tokens))])
        self.assertFalse(any("error" in event for event in events))

    async def test_screen_signal_cache_and_privacy(self):
        self.tokens = {False: [" [NE", "ED_SCREEN]"], True: ["往前走。"]}
        for cached in (False, True):
            events, pcm = await self.collect(await self.connect("这条路能走吗"))
            self.assertEqual(pcm, [b"abcd", b"abcd"])
            self.assertEqual([d["text_delta"] for d in events if "text_delta" in d], ["往前走。"])
            self.assertTrue(next(d["answer"] for d in events if "answer" in d)["used_screen"])
            self.assertEqual(events[-1]["metrics"]["tts_cache_hit"], cached)
        self.assertEqual(sum(d.get("text") == BRIDGE for d in self.calls), 1)
        self.assertEqual(self.capture.capture.call_count, 2)
        await self.collect(await self.connect("这条路能走吗", False))
        self.assertEqual(self.capture.capture.call_count, 2)

    async def test_local_voice_and_missing_data(self):
        from core.models import Capabilities, EconomyState, Pose, VitalsState, EntitiesState

        async def query_with_live_frame(question):
            # This sequence can exceed the production five-second telemetry timeout.
            await self.hub.ingest(self.frame)
            return await self.collect(await self.connect(question))

        self.frame.capabilities = Capabilities(region=True, objective=True, vitals=True, economy=True,
                                               position=True, heading=True, entities=True)
        self.frame.region.zone_name = "河畔"
        self.frame.vitals = VitalsState(health_ratio=0.45)
        self.frame.economy = EconomyState(currencies={"金币": 0})
        self.frame.pose = Pose(position=dict(x=1, y=1, z=1), heading_yaw_deg=0,
                               coord_system=dict(up_axis="y", handedness="right"))
        kind = self.agent.knowledge_engine.load_pack(self.frame.game_id).config.collectible_kinds[0]
        self.frame.entities = EntitiesState(nearby_interactables=[
            dict(kind=kind, name="石头", position=dict(x=1, y=1, z=6))])
        for q, expected, field in [("我在哪", "河畔", "region"), ("我现在的目标是什么", "湖畔", "objective"),
                                   ("附近漏了什么", "5米", "entities"), ("我还剩多少血", "45", "vitals"),
                                   ("还有多少钱", "0金币", "economy")]:
            self.calls.clear()
            events, _ = await query_with_live_frame(q)
            self.assertIn(expected, events[0]["answer"]["hud_hint"]["body"])
            self.assertTrue(events[-1]["metrics"]["fast_path"])
            self.assertFalse(any("messages" in d for d in self.calls))
            setattr(self.frame.capabilities, field, False)
            events, _ = await query_with_live_frame(q)
            self.assertFalse(events[-1]["metrics"]["fast_path"])
            self.assertTrue(any("messages" in d for d in self.calls))
            setattr(self.frame.capabilities, field, True)
        cfg = self.agent.knowledge_engine.load_pack(self.frame.game_id).config
        cfg.currency_names = {"credits": "积分"}
        self.frame.economy = EconomyState(currencies={"credits": 12, "代币": 3})
        self.frame.entities.nearby_interactables = []
        for q, expected in [("还有多少钱", "12积分，3代币"), ("附近漏了什么", "附近暂时没有检测到未收集的物品。")]:
            self.calls.clear()
            events, _ = await query_with_live_frame(q)
            self.assertIn(expected, events[0]["answer"]["hud_hint"]["body"])
            self.assertFalse(any("messages" in d for d in self.calls))
        self.frame.entities.nearby_interactables = None
        self.frame.vitals = None
        for q in ("附近漏了什么", "我还剩多少血", "我现在该干嘛", "下一步去哪", "接下来去哪才能解开谜题"):
            events, _ = await query_with_live_frame(q)
            self.assertFalse(events[-1]["metrics"]["fast_path"])

    async def test_voice_receives_weapons_inventory_poi_and_recent_hud_hint(self):
        from core.models import EntitiesState, Pose, SessionState, VitalsState

        self.frame.region.zone_id = "40200"
        self.frame.region.floor = 1
        self.frame.session = SessionState(in_combat=True)
        self.frame.vitals = VitalsState(health=800, max_health=1200, health_ratio=0.67)
        self.frame.pose = Pose(
            position=dict(x=-96.0, y=4.2, z=-5.0),
            heading_yaw_deg=0.0,
            coord_system=dict(up_axis="y", handedness="right"),
        )
        self.frame.entities = EntitiesState(
            nearby_hostiles=[dict(id=200003, name="ch1_d1z1", distance=6.5, health=2500, max_health=2500, status="alert")],
            nearby_interactables=[dict(id=274999999, name="破片手榴弹", kind="weapon", distance=2.0, position=dict(x=-95.0, y=4.2, z=-5.0))],
        )
        self.frame.extensions = {
            "current_weapon": {"name": "W-870", "ammo_loaded": 4, "ammo_max": 5, "ammo_in_case": 6},
            "weapons": [
                {"name": "W-870", "ammo_loaded": 4, "ammo_in_case": 6},
                {"name": "SG-09 R", "ammo_loaded": 8, "ammo_in_case": 14},
            ],
            "inventory": [
                {"name": "W-870", "count": 1},
                {"name": "急救喷雾", "count": 1},
                {"name": "闪光手榴弹", "count": 2},
            ],
            "low_supply_kinds": ["low_healing"],
            "player_state": {"is_battle": True, "is_crouch": False, "operation_enable": True},
            "debug_path": "C:\\secret\\diag.log",
        }
        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json(
            dict(
                game_id=self.frame.game_id,
                question="我现在该干嘛",
                auto_screen=True,
                recent_hud_hint="[L2 · 村庄广场围攻] 优先上二楼拿霰弹枪并守住楼梯口。",
            )
        )
        events, _ = await self.collect(ws)
        self.assertFalse(events[-1]["metrics"]["fast_path"])
        llm_call = next(c for c in self.calls if "messages" in c)
        sys_msg = llm_call["messages"][0]["content"]
        user_msg = llm_call["messages"][-1]["content"]
        self.assertIn("current_weapon/weapons", sys_msg)
        self.assertIn("35-45", sys_msg)
        self.assertIn("W-870", user_msg)
        self.assertIn("ammo_loaded", user_msg)
        self.assertIn("急救喷雾", user_msg)
        self.assertIn("low_healing", user_msg)
        self.assertIn("is_battle", user_msg)
        self.assertIn("破片手榴弹", user_msg)
        self.assertIn("RECENT HUD GUIDE SHOWN TO PLAYER", user_msg)
        self.assertIn("村庄广场围攻", user_msg)
        self.assertNotIn("C:\\secret\\diag.log", user_msg)

    async def test_voice_medicine_query_forwards_live_healing_items_to_llm(self):
        from core.models import EntitiesState, ObjectiveState, Pose, SessionState, VitalsState

        self.frame.region.zone_id = "40200"
        self.frame.objective = ObjectiveState(current_id=1104, current_text="抵御围攻")
        self.frame.session = SessionState(in_combat=True)
        self.frame.vitals = VitalsState(health=880, max_health=1260, health_ratio=0.70)
        self.frame.pose = Pose(
            position=dict(x=4.5, y=0.0, z=-0.9),
            heading_yaw_deg=81.9,
            coord_system=dict(up_axis="y", handedness="right"),
        )
        closer_drops = [
            dict(
                id=112800000 + i,
                name=f"手枪弹药{i}",
                kind="ammo",
                stage_id=40200,
                distance=3.0 + i * 0.5,
                position=dict(x=5.0 + i * 0.2, y=0.0, z=2.0),
            )
            for i in range(13)
        ]
        self.frame.entities = EntitiesState(
            nearby_interactables=[
                *closer_drops,
                dict(id=114401600, name="红色草药", kind="healing", count=1, stage_id=40200, distance=16.6, position=dict(x=3.8, y=2.0, z=15.6)),
                dict(id=114416000, name="急救喷雾", kind="healing", count=1, stage_id=40210, distance=19.9, position=dict(x=5.6, y=0.6, z=-20.7)),
                dict(id=114400000, name="绿色草药", kind="healing", count=1, stage_id=40200, distance=20.1, position=dict(x=22.4, y=5.5, z=-8.0)),
            ]
        )
        await self.hub.ingest(self.frame)

        self.calls.clear()
        ws = await self.client.ws_connect("/ws/voice")
        await ws.send_json(dict(game_id=self.frame.game_id, question="哪里有药品", auto_screen=False))
        await self.collect(ws)
        llm_call = next(c for c in self.calls if "messages" in c)
        user_msg = llm_call["messages"][-1]["content"]
        self.assertIn("红色草药", user_msg)
        self.assertIn("急救喷雾", user_msg)
        self.assertIn("绿色草药", user_msg)
        self.assertIn("位于村庄双层屋", user_msg)

        # Non-supply questions still keep ordinary herbs out of the prompt
        self.calls.clear()
        await self.hub.ingest(self.frame)
        ws2 = await self.client.ws_connect("/ws/voice")
        await ws2.send_json(dict(game_id=self.frame.game_id, question="我现在该干嘛", auto_screen=False))
        await self.collect(ws2)
        llm_call2 = next(c for c in self.calls if "messages" in c)
        user_msg2 = llm_call2["messages"][-1]["content"]
        self.assertNotIn("红色草药", user_msg2)
        self.assertNotIn("急救喷雾", user_msg2)

    @patch("core.voice_tts._render", side_effect=RuntimeError("SAPI unavailable"))
    async def test_failed_tts_skips_later_sentences(self, _offline_renderer):
        self.reject_audio = True
        pipeline = SpeechPipeline(Mock(), self.agent.llm_client, "tide", {"tts_cache_hit": False})
        await pipeline.enqueue("第一句。")
        await asyncio.gather(*pipeline.tasks)
        self.assertTrue(pipeline.failed)
        await pipeline.enqueue("第二句。")
        await pipeline.order.put(None)
        await pipeline.drain()
        self.assertEqual(len(self.calls), 1)

    async def test_connect_failure_collects_preparation_error(self):
        import gc

        audio = VoiceAudio()
        self.addCleanup(audio.close)
        loop = asyncio.get_running_loop()
        errors = []
        previous = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, info: errors.append(info))
        try:
            session = Mock(closed=False)
            session.ws_connect.side_effect = OSError("offline")
            notify = Mock()
            with patch("core.voice_audio.client_session", return_value=session), \
                 patch("core.voice_audio.game_sessions", side_effect=RuntimeError("prepare")) as prepare:
                await audio._run(self.url, self.frame.game_id, VoiceSettings(), [], notify, threading.Event(), True)
            prepare.assert_called_once()
            self.assertIn("error", [call.args[0] for call in notify.call_args_list])
            session.closed = True
            gc.collect()
            await asyncio.sleep(0)
            self.assertEqual(errors, [])
        finally:
            loop.set_exception_handler(previous)

    async def test_cancel_all_producers(self):
        active, stopped = set(), set()
        ready = asyncio.Event()

        async def wait(name):
            active.add(name)
            if len(active) == 3:
                ready.set()
            try:
                await asyncio.sleep(30)
            finally:
                stopped.add(name)

        async def chat(messages):
            yield "先沿着小路向前走，再过桥。"
            await wait("chat")

        async def synth(text, voice):
            yield b"aa"
            await wait(text)

        self.agent.llm_client.chat_stream = chat
        self.agent.llm_client.synthesize = synth
        ws = await self.connect("怎么走")
        await asyncio.wait_for(ready.wait(), 2)
        await ws.close()
        async with asyncio.timeout(2):
            while stopped != active:
                await asyncio.sleep(0.01)
        self.assertEqual(len(stopped), 3)

    async def test_pool_retry_cleanup(self):
        self.reject_thinking = True
        client = self.agent.llm_client
        await client.chat([], fast=True)
        session = client._session
        with patch.object(session, "post", wraps=session.post) as post:
            self.assertEqual([x async for x in client.chat_stream([])], self.tokens)
            for call in post.call_args_list:
                timeout = call.kwargs["timeout"]
                self.assertEqual((timeout.total, timeout.sock_read), (20, 8))
        self.assertEqual([x async for x in client.synthesize("测试", "tide")], [b"abcd"])
        self.assertEqual(["thinking" in d for d in self.calls[:4]], [True, False, True, False])
        self.assertIs(session, client._session)
        await self.client.close()
        self.assertTrue(session.closed)
        self.assertIsNone(client._session)

    async def test_placeholders_skip_synthesis(self):
        self.tokens = ["{{poi", ":x}}"]
        _, pcm = await self.collect(await self.connect("怎么走"))
        self.assertEqual(pcm, [])
        self.assertEqual(len(self.calls), 1)

    async def test_audio_pool_no_idle_input_and_small_writes(self):
        audio = VoiceAudio()
        self.addCleanup(audio.close)
        self.addAsyncCleanup(audio.aclose)
        driver = Mock()
        speaker = driver.PyAudio.return_value.open.return_value
        with patch.dict(sys.modules, {"pyaudio": driver}), patch("core.voice_audio.record", return_value="现在干嘛"):
            for index in range(2):
                await audio._run(self.url, self.frame.game_id, VoiceSettings(), [], Mock(), threading.Event(), False)
                if index == 0:
                    first = audio.session
            self.assertIs(first, audio.session)
            self.assertFalse(first.closed)
            driver.PyAudio.assert_called_once()
            self.assertEqual(speaker.write.call_count, 2)
            for call in driver.PyAudio.return_value.open.call_args_list:
                self.assertFalse(call.kwargs["input"])
            await audio.aclose()
            self.assertTrue(first.closed)
            self.assertIsNone(audio.session)
            audio.close()
            driver.PyAudio.return_value.terminate.assert_called_once()

    async def test_interrupt_large_pcm_stops_at_block_boundary(self):
        audio = VoiceAudio()
        self.addCleanup(audio.close)
        speaker = Mock()
        speaker.write.side_effect = lambda *a, **kw: audio.cancel()
        ws = Mock()

        async def receive(**kwargs):
            return Mock(type=WSMsgType.BINARY, data=b"ab" * 16000)

        ws.receive = receive
        duck = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        with patch("core.voice_audio.audio_stream", return_value=nullcontext(speaker)), \
             patch("core.voice_audio.duck_game", return_value=duck):
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(audio._play(ws, [], 30, Mock()), 2)
        speaker.write.assert_called_once_with(b"ab" * 960, exception_on_underflow=False)
        duck.__exit__.assert_called_once()

    async def test_bridge_plays_during_capture(self):
        self.tokens = {False: ["[NEED_SCREEN]"], True: ["走吧。"]}
        unblock = threading.Event()
        started = threading.Event()
        picture = self.capture.capture.return_value

        def capture(*args, **kwargs):
            started.set()
            unblock.wait(3)
            return picture

        self.capture.capture.side_effect = capture
        ws = await self.connect("这条路能走吗")
        try:
            self.assertEqual(await ws.receive_bytes(timeout=2), b"abcd")
            self.assertTrue(started.is_set())
            self.assertEqual(sum("messages" in c for c in self.calls), 1)
        finally:
            unblock.set()
        events, _ = await self.collect(ws)
        self.assertTrue(next(e["answer"] for e in events if "answer" in e)["used_screen"])

    async def test_cancel_playback_restores_audio(self):
        audio = VoiceAudio()
        self.addCleanup(audio.close)
        self.addAsyncCleanup(audio.aclose)
        speaker = Mock()
        ws = Mock()
        pause = asyncio.Event()

        async def receive(**kwargs):
            if speaker.write.called:
                pause.set()
                await asyncio.sleep(30)
            return Mock(type=WSMsgType.BINARY, data=b"ab")

        ws.receive = receive
        duck = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        with patch("core.voice_audio.audio_stream", return_value=nullcontext(speaker)), \
             patch("core.voice_audio.duck_game", return_value=duck):
            task = asyncio.create_task(audio._play(ws, ["game.exe"], 30, Mock()))
            await asyncio.wait_for(pause.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        duck.__exit__.assert_called_once()


class VoicePolicyTests(unittest.TestCase):
    def test_input_stream_only_while_held(self):
        from core.voice_audio import record

        audio = VoiceAudio()
        self.addCleanup(audio.close)
        driver = Mock()
        release = audio.release
        mic = driver.PyAudio.return_value.open.return_value

        def read(*args, **kwargs):
            release.set()
            return b"ab"

        mic.read.side_effect = read
        with patch.dict(sys.modules, {"pyaudio": driver}), patch("core.voice_audio.recognizer"), \
             patch("core.voice_audio.transcribe", side_effect=lambda blocks, partial: list(blocks)):
            release.set()
            self.assertEqual(record(release, Mock(), audio), "")
            driver.PyAudio.assert_not_called()
            release.clear()
            self.assertEqual(record(release, Mock(), audio), [b"ab"])
            self.assertTrue(driver.PyAudio.return_value.open.call_args.kwargs["input"])
            mic.close.assert_called_once()
            self.assertEqual(record(release, Mock(), audio), "")
            driver.PyAudio.return_value.open.assert_called_once()

    def test_sentence_edges(self):
        splitter = SentenceSplitter()
        self.assertEqual(list(splitter.feed("走，先往前走")), [])
        self.assertEqual(list(splitter.feed("两步，继续。")), ["走，先往前走两步，", "继续。"])
        parts = list(SentenceSplitter().feed("字" * 18 + "继续前进。" * 50, final=True))
        self.assertEqual(len(parts[0]), 18)
        self.assertLessEqual(len("".join(parts)), 160)
        self.assertTrue(parts[-1].endswith("。"))
        splitter = SentenceSplitter()
        parts = list(splitter.feed("字" * 120)) + list(splitter.feed("字" * 60, final=True))
        self.assertEqual(len("".join(parts)), 160)
        self.assertTrue(parts[-1].endswith("。"))

    def test_bundled_sample_streams_locally_when_installed(self):
        from core.voice_audio import MODEL, transcribe

        sample = MODEL / "0.wav"
        if not sample.is_file() or not importlib.util.find_spec("sherpa_onnx"):
            self.skipTest("Optional local model and audio fixture unavailable")
        partial = []
        with wave.open(str(sample)) as wav:
            text = transcribe(iter(lambda: wav.readframes(640), b""), partial.append)
        self.assertGreater(len(partial), 1)
        self.assertIn("感兴趣", text)
        self.assertTrue(text.endswith("感兴趣呢"), text)

    def test_legacy_bindings_and_settings(self):
        old = HotkeyBindings(screen_analyze="Ctrl+Y", quick_ask="F7")
        self.assertEqual((old.voice_assistant, old.fade_hint), ("Ctrl+Y", "F7"))
        self.assertEqual((HotkeyBindings().voice_assistant, HotkeyBindings().fade_hint), ("F1", "F2"))
        self.assertFalse(VoiceSettings().reminders)
        self.assertEqual(VoiceTurn(game_id="g", question="接下来怎么打").request().hint_level, "approach")
        self.assertEqual(VoiceTurn(game_id="g", question="只给方向别剧透").request().hint_level, "direction")
        self.assertEqual(VoiceTurn(game_id="g", question="直接告诉我具体步骤").request().hint_level, "walkthrough")

    @unittest.skipUnless(sys.platform == "win32", "Windows hotkey dispatcher")
    def test_thread_hotkeys(self):
        import ctypes.wintypes as wt
        from core.hotkeys import WM_HOTKEY, Win32HotkeyManager

        actions = []
        manager = Win32HotkeyManager(actions.append)
        manager._registered_ids[42] = "voice_assistant"
        msg = wt.MSG(message=WM_HOTKEY, wParam=42)
        self.assertTrue(manager.nativeEventFilter(b"windows_dispatcher_MSG", ctypes.addressof(msg))[0])
        self.assertEqual(actions, ["voice_assistant"])

    @patch("core.screen_capture.ImageGrab.grab")
    def test_no_desktop_or_file_fallback(self, grab):
        service = ScreenCaptureService()
        with patch("core.screen_capture._find_matching_window_win32", return_value=None):
            result = service.capture("re4_remake", game_only=True, image_base64="YQ==")
        self.assertFalse(result.ok)
        grab.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows game capture")
    def test_foreground_only_without_saving(self):
        win = WindowMatch(hwnd=42, title="game", window_rect=(0, 0, 100, 100), client_rect=(0, 0, 100, 100))
        service = ScreenCaptureService()
        with patch("core.screen_capture._find_matching_window_win32", return_value=win) as find, \
             patch("core.screen_capture.ctypes.windll.user32.GetForegroundWindow", side_effect=[7, 42]), \
             patch("core.screen_capture._capture_hwnd_printwindow_win32", return_value=Image.new("RGB", (100, 100), "red")) as pw, \
             patch("core.screen_capture.ImageGrab.grab") as desktop:
            self.assertFalse(service.capture("re4_remake", game_only=True).ok)
            result = service.capture("re4_remake", game_only=True)
        self.assertTrue(result.ok)
        self.assertIsNone(result.saved_path)
        find.assert_called_with(["re4.exe"], [])
        pw.assert_called_once()
        desktop.assert_not_called()

    def test_duck_only_game_and_restore_on_error(self):
        audio, com = Mock(), Mock()
        game, other = Mock(), Mock()
        game.Process.name.return_value = "GAME.EXE"
        other.Process.name.return_value = "music.exe"
        audio.AudioUtilities.GetAllSessions.return_value = [game, other]
        volume = game.SimpleAudioVolume
        volume.GetMasterVolume.side_effect = [0.8, 0.4]
        with patch.dict(sys.modules, {"comtypes": com, "pycaw.pycaw": audio}):
            with self.assertRaises(RuntimeError), duck_game(["game.exe"], 50):
                volume.SetMasterVolume.assert_called_once_with(0.4, None)
                raise RuntimeError
        volume.SetMasterVolume.assert_called_with(0.8, None)
        other.SimpleAudioVolume.SetMasterVolume.assert_not_called()
        com.CoUninitialize.assert_called_once()


class VoiceHudTests(unittest.TestCase):
    def test_hide_while_listening_and_replay_late_answer(self):
        from PyQt6.QtTest import QTest
        from PyQt6.QtWidgets import QApplication
        from core.hud_overlay import HudAppController

        app = QApplication.instance() or QApplication([])
        with patch("core.hud_overlay.Win32HotkeyManager.reload", return_value={}), \
             patch("core.hud_overlay.QSystemTrayIcon.isSystemTrayAvailable", return_value=False):
            c = HudAppController(app, "http://127.0.0.1", "re4_remake")
        self.addCleanup(c.shutdown)
        with patch.object(c._voice, "start"), patch.object(c._voice, "cancel") as stop, \
             patch("core.hud_overlay.hotkey_held", return_value=True):
            c._loop = Mock()
            c._handle_hotkey_action("toggle_collectibles")
            c._handle_hotkey_action("voice_assistant")
            first = c._turn
            c._on_turn_event(first, "thinking", "怎么走")
            with patch.object(c.hud, "reposition_to_target") as reposition:
                c._on_turn_event(first, "text_delta", "先走")
                reposition.assert_called()
            self.assertEqual(c.hud._title_label.text(), "实时指引")
            c.hud._title_label.setText("自定义标题")
            c._on_turn_event(first, "text_delta", "两步")
            self.assertEqual(c.hud._body_label.text(), "先走两步")
            self.assertEqual(c.hud._title_label.text(), "自定义标题")
            c._handle_hotkey_action("toggle_hud")
            QTest.qWait(420)
            self.assertFalse(c.hud.isVisible())
            self.assertTrue(c.collectibles_hud.isVisible())
            self.assertTrue(c._voice_active)
            stop.assert_called_once()
            answer = {"hud_hint": {"game_id": "re4_remake", "title": "路线", "body": "往前走"}}
            c._on_turn_event(first, "answer", answer)
            self.assertFalse(c.hud.isVisible())
            c._handle_hotkey_action("toggle_hud")
            self.assertEqual(c.hud._title_label.text(), "路线")
            c._handle_hotkey_action("toggle_hud")
            self.assertFalse(c.hud.isVisible())
            c._handle_hotkey_action("voice_assistant")
            c._on_turn_event(first, "answer", answer)
            self.assertNotEqual(c.hud._title_label.text(), "路线")
            self.assertEqual(stop.call_count, 2)
            with patch("core.hud_overlay.hotkey_held", return_value=False):
                c._check_release()
            self.assertTrue(c._voice.release.is_set())
            c._loop = None


class DoubaoAndEdgeTtsTests(HttpTestCase):
    async def get_application(self):
        self.doubao_requests = []
        self.fail_mode = None
        app = web.Application()

        async def doubao_tts(request):
            body = await request.json()
            self.doubao_requests.append((dict(request.headers), body))
            if self.fail_mode == "http_500":
                return web.Response(status=500, text="upstream failed")
            if self.fail_mode == "api_error":
                return web.Response(
                    text=json.dumps({"code": 45000001, "message": "quota exceeded"}) + "\n",
                    content_type="application/json",
                )
            import base64
            resp = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
            await resp.prepare(request)
            frame1 = base64.b64encode(b"\x01\x02" * 1000).decode("ascii")
            await resp.write((json.dumps({"code": 0, "data": frame1}) + "\n").encode("utf-8"))
            if self.fail_mode == "mid_stream_error":
                await resp.write((json.dumps({"code": 50000000, "message": "mid failure"}) + "\n").encode("utf-8"))
                return resp
            frame2 = base64.b64encode(b"\x03\x04" * 200).decode("ascii")
            await resp.write((json.dumps({"code": 0, "data": frame2}) + "\n").encode("utf-8"))
            await resp.write((json.dumps({"code": 20000000, "message": "ok", "data": None}) + "\n").encode("utf-8"))
            return resp

        app.router.add_post("/api/v3/tts/unidirectional", doubao_tts)

        async def openai_tts(request):
            body = await request.json()
            self.doubao_requests.append((dict(request.headers), body))
            if self.fail_mode == "openai_wav":
                import io
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(24000)
                    wf.writeframes(b"\x05\x06" * 600)
                return web.Response(body=buf.getvalue(), content_type="audio/wav")
            return web.Response(body=b"\x07\x08" * 800, content_type="audio/pcm")

        async def deepseek_tts(request):
            body = await request.json()
            self.doubao_requests.append((dict(request.headers), body))
            return web.Response(body=b"\x09\x0a" * 500, content_type="audio/pcm")

        app.router.add_post("/v1/audio/speech", openai_tts)
        app.router.add_post("/v1/tools/tts", deepseek_tts)
        return app

    async def test_doubao_four_persona_voices_stream_pcm(self):
        from core.voice_tts import PERSONA_VOICE_PROFILES, TtsConfig

        endpoint = str(self.client.make_url("/api/v3/tts/unidirectional"))
        cfg = TtsConfig(
            provider="auto",
            doubao_endpoint=endpoint,
            doubao_resource_id="seed-tts-2.0",
            doubao_app_id="app-123",
            doubao_access_token="tok-456",
        )
        client = OpenAICompatibleLlmClient(LlmConfig(), tts_config=cfg)
        self.addAsyncCleanup(client.aclose)

        for pid, expected_profile in PERSONA_VOICE_PROFILES.items():
            chunks = [c async for c in client.synthesize("你好", "auto", persona_id=pid)]
            pcm = b"".join(chunks)
            self.assertEqual(len(pcm), 2400)
            headers, body = self.doubao_requests[-1]
            self.assertEqual(headers["X-Api-App-Id"], "app-123")
            self.assertEqual(headers["X-Api-Access-Key"], "tok-456")
            self.assertEqual(headers["X-Api-Resource-Id"], "seed-tts-2.0")
            self.assertEqual(body["req_params"]["speaker"], expected_profile.doubao_speaker)
            self.assertEqual(body["req_params"]["audio_params"]["format"], "pcm")
            self.assertEqual(body["req_params"]["audio_params"]["sample_rate"], 24000)
            self.assertEqual(body["req_params"]["context_texts"], [expected_profile.doubao_context])

    async def test_doubao_fallback_before_first_byte_and_no_fallback_mid_stream(self):
        from core.voice_tts import TtsConfig, TtsProviderError

        endpoint = str(self.client.make_url("/api/v3/tts/unidirectional"))
        cfg = TtsConfig(
            provider="auto",
            doubao_endpoint=endpoint,
            doubao_api_key="single-key-789",
        )
        client = OpenAICompatibleLlmClient(LlmConfig(), tts_config=cfg)
        self.addAsyncCleanup(client.aclose)

        edge_seen = []

        async def fake_edge(text, profile):
            edge_seen.append((text, profile.edge_voice))
            yield b"\x11\x22" * 400

        # Failure before first byte falls back seamlessly to Edge-TTS with matching persona voice
        self.fail_mode = "api_error"
        with patch("core.voice_tts.synthesize_edge", side_effect=fake_edge):
            pcm = b"".join([c async for c in client.synthesize("测试", "auto", persona_id="banter_buddy")])
        self.assertEqual(len(pcm), 800)
        self.assertEqual(edge_seen, [("测试", "zh-CN-YunxiNeural")])
        self.assertEqual(self.doubao_requests[-1][0]["X-Api-Key"], "single-key-789")

        # Failure AFTER first audio chunk MUST NOT fall back or replay partial speech
        edge_seen.clear()
        self.fail_mode = "mid_stream_error"
        with patch("core.voice_tts.synthesize_edge", side_effect=fake_edge):
            got = []
            with self.assertRaises(TtsProviderError):
                async for c in client.synthesize("测试中断", "auto", persona_id="tactical_coach"):
                    got.append(c)
        self.assertGreater(len(b"".join(got)), 0)
        self.assertEqual(edge_seen, [])

    async def test_speed_first_deepseek_priority_and_openai_compat_custom_voices(self):
        from core.voice_tts import TtsConfig

        base = str(self.client.make_url("/")).rstrip("/")
        # Local mock endpoints require an explicit DeepSeek selection.
        client = OpenAICompatibleLlmClient(
            LlmConfig(api_key="ds-key", base_url=base),
            tts_config=TtsConfig(provider="deepseek"),
        )
        self.addAsyncCleanup(client.aclose)
        with patch("core.voice_tts.synthesize_edge", side_effect=AssertionError("should not call edge")):
            pcm_ace = b"".join([c async for c in client.synthesize("快撤", "auto", persona_id="tactical_coach")])
            pcm_yin = b"".join([c async for c in client.synthesize("慢慢来", "auto", persona_id="warm_friend")])
        self.assertEqual(len(pcm_ace), 1000)
        self.assertEqual(len(pcm_yin), 1000)
        self.assertEqual(self.doubao_requests[-2][1]["voice_id"], "tide")
        self.assertEqual(self.doubao_requests[-1][1]["voice_id"], "stella")

        # 2) Pluggable OpenAI-compat TTS with custom 4-persona voice ID (raw PCM + WAV decode)
        oai_cfg = TtsConfig(
            provider="openai_compat",
            openai_endpoint=f"{base}/v1/audio/speech",
            openai_model="FunAudioLLM/CosyVoice2-0.5B",
            openai_api_key="oai-tts-key",
            voice_banter_buddy="custom-lele-voice",
        )
        client.tts_config = oai_cfg
        pcm_raw = b"".join([c async for c in client.synthesize("冲呀", "auto", persona_id="banter_buddy")])
        self.assertEqual(len(pcm_raw), 1600)
        headers, body = self.doubao_requests[-1]
        self.assertEqual(headers["Authorization"], "Bearer oai-tts-key")
        self.assertEqual(body["model"], "FunAudioLLM/CosyVoice2-0.5B")
        self.assertEqual(body["voice"], "custom-lele-voice")
        self.assertEqual(body["response_format"], "pcm")

        # Encoded WAV response from an OpenAI-compat server decodes cleanly to 24 kHz PCM
        self.fail_mode = "openai_wav"
        pcm_wav = b"".join([c async for c in client.synthesize("稳住", "auto", persona_id="concise_wiki")])
        self.assertEqual(len(pcm_wav), 1200)
        self.assertEqual(self.doubao_requests[-1][1]["voice"], "alloy")
