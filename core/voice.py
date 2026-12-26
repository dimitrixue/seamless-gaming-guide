"""Local WebSocket voice protocol with bounded, ordered speech and cancellation."""
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import time
import tempfile

from aiohttp import WSMsgType, web
from pydantic import BaseModel, ConfigDict, Field

from core.adapter_base import GAMES_DIR, discover_manifests
from core.freshness import frame_age_sec, telemetry_timeout
from core.interfaces import GuideRequest
from core.models import HudHint, MetaInfo

RUNTIME = Path(__file__).resolve().parents[1] / "data/runtime"


class VoiceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    voice_id: str = Field(default="default", min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_ -]+$")
    duck_percent: int = Field(default=30, ge=0, le=100)
    auto_screen: bool = True
    reminders: bool = False


def load_settings(path=None):
    try:
        return VoiceSettings.model_validate_json((path or RUNTIME / "voice.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return VoiceSettings()


def save_settings(settings, path=None):
    path = path or RUNTIME / "voice.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
    temp.replace(path)


class VoiceTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    game_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")
    question: str = Field(min_length=1, max_length=500)
    voice_id: str = Field(default="default", max_length=64, pattern=r"^[a-zA-Z0-9_ -]+$")
    auto_screen: bool = True
    reminder: bool = False
    recent_hud_hint: str | None = Field(default=None, max_length=300)


def fresh_frame(hub, game_id, games_dir=GAMES_DIR):
    frame = hub.latest_frames.get(game_id)
    if frame is None:
        return None
    manifest = (discover_manifests(games_dir).get(game_id) or {}).get("manifest") or {}
    age = frame_age_sec(frame)
    received = hub.health_snapshot().get("connected_games", {}).get(game_id, {}).get("last_seen_age_sec")
    if frame.meta is not None and not isinstance(frame.meta, MetaInfo):
        return None
    source_age = frame.meta.source_age_sec if frame.meta else None
    if source_age is None:
        source_age = 0.0
    if ((frame.meta and frame.meta.error) or age is None or received is None or age < -2
            or not math.isfinite(source_age) or source_age < 0
            or max(age, source_age + received) > min(5, telemetry_timeout(manifest))):
        return None
    return frame


class SentenceSplitter:
    def __init__(self):
        self.pending = ""
        self.total = 0
        self.first = True
        self._loc = False
        self._brace = ""

    def feed(self, text, final=False):
        # Suppress loc tokens even when their braces arrive in separate deltas.
        for char in text:
            if self._loc:
                self._brace = (self._brace + char)[-2:]
                if self._brace == "}}":
                    self._loc, self._brace = False, ""
                continue
            if self._brace == "{":
                self._brace = ""
                if char == "{":
                    self._loc = True
                    continue
                self.pending += "{"
            if char == "{":
                self._brace = "{"
            else:
                self.pending += char
        chunks = []
        while self.pending and self.total < 160:
            cut = None
            for index, char in enumerate(self.pending):
                length = index + 1
                if (char in "。！？；\n" or (self.first and length >= 8 and char in "，、")
                        or (self.first and length >= 18) or (length >= 28 and char == "，")
                        or length >= 60):
                    cut = length
                    break
            if cut is None:
                cut = len(self.pending) if final else None
            if cut is None:
                break
            sentence = self.pending[:cut][:160 - self.total]
            self.pending = self.pending[cut:]
            self.total += len(sentence)
            self.first = False
            if sentence.strip():
                chunks.append(sentence)
        return chunks


STATIC = {"我看下画面。", "注意，生命值偏低。"}
class SpeechPipeline:
    def __init__(self, client, voice_id, send, cache_dir=None):
        self.client, self.voice_id, self.send = client, voice_id, send
        self.cache_dir = cache_dir or RUNTIME / "voice_cache"
        self.queue = asyncio.Queue(maxsize=2)
        self.slots = asyncio.Semaphore(2)
        self.tasks = set()
        self.failed = False
        self.started = time.monotonic()
        self.first_pcm_ms = None
        self.consumer = asyncio.create_task(self._consume())

    async def _synthesize(self, text, chunks):
        try:
            async with self.slots:
                cached = self.cache_dir / f"{self.voice_id}-{sha256(text.encode()).hexdigest()}.pcm"
                data = None
                if text in STATIC and cached.is_file():
                    data = await asyncio.to_thread(cached.read_bytes)
                pieces = []
                if data is not None:
                    for i in range(0, len(data), 1920):
                        await chunks.put(data[i:i + 1920])
                else:
                    async for block in self.client.synthesize(text, self.voice_id):
                        if self.failed:
                            break
                        await chunks.put(block)
                        if text in STATIC:
                            pieces.append(block)
                    if pieces and not self.failed:
                        await asyncio.to_thread(self._cache, cached, b"".join(pieces))
        except asyncio.CancelledError:
            raise
        except Exception:
            self.failed = True
        finally:
            # A disconnected caller cancels the consumer and all producers.
            if not asyncio.current_task().cancelling():
                await chunks.put(None)

    def _cache(self, path, data):
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.cache_dir, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        files = sorted(self.cache_dir.glob("*.pcm"), key=lambda f: f.stat().st_mtime)
        for file in files[:-64]:
            file.unlink(missing_ok=True)

    async def put(self, sentence):
        if self.failed:
            return
        chunks = asyncio.Queue(maxsize=8)
        await self.queue.put(chunks)
        task = asyncio.create_task(self._synthesize(sentence, chunks))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _consume(self):
        while True:
            chunks = await self.queue.get()
            if chunks is None:
                return
            while True:
                block = await chunks.get()
                if block is None:
                    break
                if self.first_pcm_ms is None:
                    self.first_pcm_ms = round((time.monotonic() - self.started) * 1000)
                await self.send(block)

    async def finish(self):
        await self.queue.put(None)
        await self.consumer

    async def close(self):
        self.consumer.cancel()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(self.consumer, *list(self.tasks), return_exceptions=True)


async def voice_socket(request, hub, agent, games_dir=GAMES_DIR):
    if request.remote not in {"127.0.0.1", "::1"} or "Origin" in request.headers:
        raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=4096)
    await ws.prepare(request)
    pipeline = None
    reply = disconnect = None
    try:
        msg = await asyncio.wait_for(ws.receive(), 15)
        if msg.type != WSMsgType.TEXT:
            return ws
        turn = VoiceTurn.model_validate_json(msg.data)
        frame = fresh_frame(hub, turn.game_id, games_dir)
        pipeline = SpeechPipeline(agent.llm_client, turn.voice_id, ws.send_bytes)
        async def respond():
            text = ""
            splitter = SentenceSplitter()
            started = time.monotonic()
            if turn.reminder:
                if not frame or not frame.capabilities.vitals or not frame.vitals or frame.vitals.health_ratio is None or frame.vitals.health_ratio > .3:
                    return
                if frame.session and (frame.session.in_menu or frame.session.in_cutscene or frame.session.paused):
                    return
                events = _reminder_events()
            else:
                req = GuideRequest(game_id=turn.game_id, question=turn.question, voice=True,
                                   session_id=f"voice:{turn.game_id}",
                                   recent_hud_hint=turn.recent_hud_hint if frame else None,
                                   screen_mode="auto" if turn.auto_screen and frame else "never")
                events = agent.ask_voice_stream(req, frame)
            metadata = {}
            async for event in events:
                if "bridge" in event:
                    await pipeline.put(event["bridge"])
                if "complete" in event:
                    metadata = event["complete"]
                delta = event.get("text_delta")
                if delta and len(text) < 160:
                    delta = delta[:160 - len(text)]
                    text += delta
                    await ws.send_json({"text_delta": delta})
                    for sentence in splitter.feed(delta):
                        await pipeline.put(sentence)
            for sentence in splitter.feed("", final=True):
                await pipeline.put(sentence)
            level = metadata.get("hint_level", "approach")
            hint = HudHint(game_id=turn.game_id, hint_level=level, title="语音指引",
                           body=metadata.get("display_text") or text or "暂无可用指引。",
                           source_ref=metadata.get("source_ref"), ttl_sec=20 if metadata.get("display_text") else 6)
            answer = {"game_id": turn.game_id, "hud_hint": hint.model_dump(mode="json"),
                      "used_screen": bool(metadata.get("used_screen"))}
            await ws.send_json({"answer": answer})
            if not turn.reminder and frame and text:
                agent._record_turn(f"voice:{turn.game_id}", turn.question, text)
            text_ready_ms = round((time.monotonic() - started) * 1000)
            await pipeline.finish()
            metrics = {"text_ready_ms": text_ready_ms,
                       "first_pcm_ms": pipeline.first_pcm_ms}
            if pipeline.failed:
                metrics.update(code="tts_failed", error="语音合成不可用，已保留文字提示")
            await ws.send_json({"metrics": metrics})
        async def monitor():
            async for msg in ws:
                # Cancel or any extra client message ends this single-turn socket.
                break
        reply = asyncio.create_task(respond())
        disconnect = asyncio.create_task(monitor())
        await asyncio.wait((reply, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if reply.done():
            await reply
    except asyncio.CancelledError:
        raise
    except Exception:
        if not ws.closed:
            await ws.send_json({"code": "turn_failed", "error": "语音请求失败，可按 F9 使用文字提问。"})
    finally:
        for task in (reply, disconnect):
            if task:
                task.cancel()
        await asyncio.gather(*(task for task in (reply, disconnect) if task), return_exceptions=True)
        if pipeline:
            await pipeline.close()
        await ws.close()
    return ws


async def _reminder_events():
    yield {"text_delta": "注意，生命值偏低。"}
