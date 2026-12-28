"""One push-to-talk turn on the guide server. Only text enters this channel."""

from __future__ import annotations
import asyncio
from contextlib import aclosing, suppress
from hashlib import sha256
import os
import tempfile
import time
from pathlib import Path
import re
from typing import Literal

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.runtime_paths import ROOT
from core.guide_agent import GuideAnswer, LlmGuideAgent, NEED_SCREEN
from core.interfaces import GuideRequest
from core.models import TelemetryFrame
from core.state_hub import StateHub

RUNTIME = ROOT / "data" / "runtime"
SETTINGS = RUNTIME / "voice.json"
VoiceId = Literal[
    "auto",
    "warm_friend",
    "tactical_coach",
    "banter_buddy",
    "concise_wiki",
    "stella",
    "tide",
    "local",
]


class VoiceSettings(BaseModel):
    voice_id: VoiceId = "auto"
    duck_percent: int = Field(default=35, ge=0, le=100)
    auto_screen: bool = True
    reminders: bool = False

    @classmethod
    def load(cls):
        try:
            return cls.model_validate_json(SETTINGS.read_bytes())
        except (OSError, ValidationError):
            return cls()

    def save(self):
        from core.companion_config import atomic_text
        atomic_text(SETTINGS, self.model_dump_json(indent=2))


class VoiceTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    game_id: str = Field(pattern=r"^[a-z0-9_-]+$", max_length=100)
    question: str = Field(min_length=1, max_length=512)
    voice_id: VoiceId = "auto"
    auto_screen: bool = False
    reminder: bool = False
    speak_text: str | None = Field(default=None, max_length=160)
    recent_hud_hint: str | None = Field(default=None, max_length=320)
    prompt_id: str | None = Field(default=None, max_length=512)
    prompt_context: str | None = Field(default=None, max_length=512)

    def request(self) -> GuideRequest:
        q = self.question
        req = GuideRequest(
            game_id=self.game_id,
            question=q,
            hint_level="approach",
            voice=True,
            session_id=f"voice:{self.game_id}",
            screen_mode="auto" if self.auto_screen else "never",
            recent_hud_hint=self.recent_hud_hint,
        )
        if re.match(r"^(纠正|更正|纠偏|不对|你说错了|我已经|我刚刚完成)", q):
            req.player_correction = q
        if re.search(r"直接告诉|直接说答案|具体步骤|一步一步|完整解法", q):
            req.hint_level = "walkthrough"
        elif re.search(r"只给方向|只要方向|大概方向|别剧透", q):
            req.hint_level = "direction"
        return req


def fresh_frame(hub: StateHub, gid: str) -> TelemetryFrame | None:
    frame = hub.latest_frames.get(gid)
    status = hub.health_snapshot()["connected_games"].get(gid)
    if frame and status:
        age = (frame.meta.source_age_sec if frame.meta else None) or 0
        if age + status["last_seen_age_sec"] <= 5 and not (frame.meta and frame.meta.error):
            return frame
    return None


CACHE_DIR = Path(os.getenv("VOICE_CACHE_DIR") or RUNTIME / "voice_cache")
BRIDGE = "我看下画面。"
REMINDER = "注意，生命值偏低。"
STATIC = {BRIDGE, REMINDER, "暂时无法回答，请稍后再试。"}
MAX_PCM = 48000 * 10


class SentenceSplitter:
    def __init__(self):
        self.buffer = ""
        self.used = 0
        self.placeholder = ""

    def feed(self, delta, final=False):
        for ch in delta:
            if self.used >= 160:
                break
            if self.placeholder:
                if self.placeholder == "{" and ch != "{":
                    self.placeholder = ""
                else:
                    self.placeholder = (self.placeholder + ch)[-2:]
                    if self.placeholder == "}}":
                        self.placeholder = ""
                    continue
            if ch == "{":
                self.placeholder = ch
                continue
            if self.used + len(self.buffer) >= 160:
                end = max(self.buffer.rfind(c) for c in "，、。！？；\n")
                if end >= 0:
                    self.buffer = self.buffer[:end + 1]
                elif len(self.buffer) <= 3 and self.used:
                    # Drop only a dangling fragment after a complete sentence.
                    self.buffer = ""
                else:
                    self.buffer = self.buffer[:-1] + "。" if len(self.buffer) > 1 else self.buffer
                self.used = 160
                break
            self.buffer += ch
            n = len(self.buffer)
            split = ((n >= 8 and ch in "，。！？；、\n") or n >= 18) if not self.used else (
                ch in "。！？；\n" or (n >= 28 and ch == "，"))
            if split:
                text, self.buffer = self.buffer.strip(), ""
                if re.search(r"\w", text):
                    self.used += len(text)
                    yield text
        if final and self.buffer:
            text, self.buffer = self.buffer.strip(), ""
            if re.search(r"\w", text):
                yield text


def _read_pcm(path):
    with suppress(OSError):
        size = path.stat().st_size
        if 0 < size <= MAX_PCM and size % 2 == 0:
            return path.read_bytes()
    return None


def _store_pcm(path, pcm):
    with suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(pcm)
        try:
            tmp.replace(path)
            entries = sorted(path.parent.glob("*.pcm"), key=lambda p: p.stat().st_mtime_ns)
            for old in entries[:-64]:
                old.unlink(missing_ok=True)
        finally:
            tmp.unlink(missing_ok=True)


class SpeechPipeline:
    """Two ordered slots, each holding at most ~320 ms of queued audio."""
    def __init__(self, ws, client, voice, metrics, *, cache_all: bool = False):
        # Snapshot auto once for both slots. A desktop persona change during
        # cache I/O must not write the new voice under the old persona's key.
        if voice == "auto":
            from core.voice_tts import resolve_voice_profile
            voice, _ = resolve_voice_profile(voice)
        self.ws, self.client, self.voice, self.metrics = ws, client, voice, metrics
        self.cache_all = cache_all
        # At most 160 spoken characters plus a bridge and a terminator.
        self.sentences = asyncio.Queue(maxsize=162)
        self.slots = asyncio.Semaphore(2)
        self.order = asyncio.Queue(maxsize=2)
        self.tasks = set()
        self.failed = False
        self.first = True
        self.started = time.monotonic()

    async def schedule(self):
        while (text := await self.sentences.get()) is not None:
            await self.enqueue(text)
        await self.order.put(None)

    async def enqueue(self, text):
        if self.failed:
            return
        await self.slots.acquire()
        if self.failed:  # A previous sentence may have failed while we waited.
            self.slots.release()
            return
        if self.first:
            self.metrics["first_sentence_ms"] = round(1000 * (time.monotonic() - self.started))
        chunks = asyncio.Queue(maxsize=8)
        task = asyncio.create_task(self._produce(text, chunks, self.first))
        self.first = False
        self.tasks.add(task)
        await self.order.put((task, chunks))

    async def _produce(self, text, chunks, first):
        start = time.monotonic()
        from core.llm_client import tts_used_fallback
        try:
            tts_used_fallback.set(False)
            ns_fn = getattr(self.client, "tts_cache_namespace", None)
            cache_ns = ns_fn(self.voice) if callable(ns_fn) else self.voice
            path = CACHE_DIR / f"{cache_ns}-{sha256(text.encode()).hexdigest()}.pcm"
            cacheable = self.cache_all or text in STATIC
            cached = await asyncio.to_thread(_read_pcm, path) if cacheable else None
            self.metrics["tts_cache_hit"] |= bool(cached)
            if cached:
                if first:
                    self.metrics["tts_ttfb_ms"] = round(1000 * (time.monotonic() - start))
                for i in range(0, len(cached), 1920):
                    await chunks.put(cached[i:i + 1920])
            else:
                pcm = bytearray()
                size = 0
                async with aclosing(self.client.synthesize(text, self.voice)) as stream:
                    async for chunk in stream:
                        if not chunk:
                            continue
                        if first and not size:
                            self.metrics["tts_ttfb_ms"] = round(1000 * (time.monotonic() - start))
                        size += len(chunk)
                        if cacheable and size <= MAX_PCM:
                            pcm.extend(chunk)
                        await chunks.put(chunk)
                if not size or size % 2:
                    raise ValueError("invalid PCM length")
                if (cacheable and size <= MAX_PCM and not tts_used_fallback.get()
                        and (not callable(ns_fn) or ns_fn(self.voice) == cache_ns)):
                    await asyncio.to_thread(_store_pcm, path, pcm)
        except Exception as exc:
            self.metrics["tts_error"] = type(exc).__name__
            self.failed = True
        await chunks.put(None)

    async def drain(self):
        while (slot := await self.order.get()) is not None:
            task, chunks = slot
            while (chunk := await chunks.get()) is not None:
                if "first_pcm_ms" not in self.metrics:
                    self.metrics["first_pcm_ms"] = round(1000 * (time.monotonic() - self.started))
                await asyncio.wait_for(self.ws.send_bytes(chunk), timeout=45)
            await task
            self.tasks.remove(task)
            self.slots.release()

    async def cancel(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


async def _send_text(ws, messages):
    while (message := await messages.get()) is not None:
        await asyncio.wait_for(ws.send_json(message), timeout=45)


async def _generate(messages, turn, frame, agent, speech):
    if turn.speak_text:
        splitter = SentenceSplitter()
        for text in splitter.feed(turn.speak_text, final=True):
            speech.sentences.put_nowait(text)
    elif turn.reminder:
        speech.sentences.put_nowait(REMINDER)
    else:
        req = turn.request()
        if not frame:
            req.screen_mode = "never"
        splitter = SentenceSplitter()
        streamed = False
        async with aclosing(agent.ask_voice_stream(req, frame, metrics=speech.metrics)) as events:
            async for event in events:
                if not streamed and event == NEED_SCREEN:
                    speech.sentences.put_nowait(BRIDGE)
                elif isinstance(event, GuideAnswer):
                    data = event.model_dump(mode="json", exclude={"capture_info", "fallback_reason"})
                    if event.fallback_used:
                        data["follow_up_prompt"] = "AI 回答未完成，请稍后重试"
                    elif event.capture_info and not event.used_screen:
                        data["follow_up_prompt"] = "未获取有效游戏画面，已跳过看图"
                    await messages.put({"answer": data})
                    for text in splitter.feed("" if streamed else event.hud_hint.body, final=True):
                        speech.sentences.put_nowait(text)
                else:
                    streamed = True
                    await messages.put({"text_delta": event})
                    for text in splitter.feed(event):
                        speech.sentences.put_nowait(text)
    speech.sentences.put_nowait(None)
    await messages.put(None)


async def respond(ws, turn: VoiceTurn, hub: StateHub, agent: LlmGuideAgent):
    frame = fresh_frame(hub, turn.game_id)
    if turn.speak_text and (turn.prompt_id or turn.prompt_context):
        ext = frame.extensions if frame is not None else {}
        cue = ext.get("proactive_voice_prompt") or {}
        if (not frame or (frame.session and (frame.session.in_cutscene or frame.session.in_menu or frame.session.paused))
                or cue.get("id") != turn.prompt_id or cue.get("context") != turn.prompt_context):
            await ws.send_json({"code": "stale_prompt", "error": "语音提示已失效"})
            return
    if turn.reminder and not turn.speak_text:
        ratio = frame.vitals.health_ratio if frame and frame.vitals else None
        if (ratio is None or not 0 < ratio <= 0.30 or (frame.capabilities and not frame.capabilities.vitals)
                or (frame.session and (frame.session.in_cutscene or frame.session.in_menu or frame.session.paused))):
            return
    metrics = dict(fast_path=bool(turn.reminder or turn.speak_text), tts_cache_hit=False)
    speech = SpeechPipeline(ws, agent.llm_client, turn.voice_id, metrics, cache_all=bool(turn.speak_text))
    # Both frame types share one socket. A blocked writer must not stall the SSE reader.
    messages = asyncio.Queue(maxsize=512)
    tasks = [
        asyncio.create_task(_generate(messages, turn, frame, agent, speech)),
        asyncio.create_task(_send_text(ws, messages)),
        asyncio.create_task(speech.schedule()),
        asyncio.create_task(speech.drain()),
    ]
    try:
        await asyncio.gather(*tasks)
        for source, target in (("llm_ttft_ms","llm_first_ms"), ("tts_ttfb_ms","tts_first_ms")):
            if source in metrics:
                metrics[target] = metrics[source]
        result = {"metrics": metrics}
        if speech.failed:
            result.update(code="tts_failed", error="语音合成不可用，已保留文字提示")
        await ws.send_json(result)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await speech.cancel()
        print("[voice] " + " ".join(f"{k}={v}" for k, v in metrics.items()), flush=True)


async def voice_socket(request: web.Request, hub: StateHub, agent: LlmGuideAgent):
    if request.headers.get("Origin") or request.remote not in {"127.0.0.1", "::1"}:
        raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=4096)
    await ws.prepare(request)
    try:
        turn = VoiceTurn.model_validate(await ws.receive_json(timeout=5))
        # A new key press closes this socket. Cancel inference and TTS immediately.
        reply = asyncio.create_task(respond(ws, turn, hub, agent))
        disconnect = asyncio.create_task(ws.receive())
        try:
            done, _ = await asyncio.wait((reply, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if reply in done:
                await reply
        finally:
            reply.cancel()
            disconnect.cancel()
            await asyncio.gather(reply, disconnect, return_exceptions=True)
    except Exception:
        if not ws.closed:
            with suppress(ConnectionError):
                await ws.send_json({"code": "turn_failed", "error": "语音请求未完成，请重试"})
    finally:
        await ws.close()
    return ws
