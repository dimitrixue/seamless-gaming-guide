"""Full-duplex real-time voice co-pilot server endpoint and TTS pipeline (game-agnostic)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from core.guide_agent import LlmGuideAgent
from core.interfaces import GuideRequest, guide_scope, safe_print
from core.models import TelemetryFrame
from core.state_hub import StateHub


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_VOICE_SETTINGS_PATH = REPO_ROOT / "data" / "runtime" / "voice.json"
DEFAULT_VOICE_CACHE_DIR = REPO_ROOT / "data" / "runtime" / "voice_cache"

BRIDGE = "我看下画面。"
REMINDER_PHRASES: dict[str, str] = {
    "low_health": "注意，生命值偏低。",
}
STATIC_PHRASES: set[str] = {BRIDGE, *REMINDER_PHRASES.values()}

_LOC_TAG_RE = re.compile(r"\{\{loc:[^}]+\}\}")
_FIRST_SPLIT_RE = re.compile(r"[，。！？；、\n]")
_LATER_SPLIT_RE = re.compile(r"[。！？；\n]")
_ANY_COMMA_RE = re.compile(r"[，、]")

_PCM_CHUNK_BYTES = 1920  # 40ms @ 24kHz mono int16 LE
_MAX_CACHE_FILES = 64


class VoiceSettings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    voice_id: str = "stella"
    duck_percent: int = Field(default=35, ge=0, le=90)
    auto_screen: bool = True
    reminders: bool = True


def load_voice_settings(path: Path | None = None) -> VoiceSettings:
    target = path or DEFAULT_VOICE_SETTINGS_PATH
    if not target.is_file():
        return VoiceSettings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        return VoiceSettings.model_validate(raw)
    except Exception:
        return VoiceSettings()


def save_voice_settings(settings: VoiceSettings, path: Path | None = None) -> Path:
    target = path or DEFAULT_VOICE_SETTINGS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(settings.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(target)
    return target


class VoiceTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    game_id: str = Field(min_length=1)
    question: str = ""
    voice_id: str = "stella"
    auto_screen: bool = True
    reminder: bool = False
    reminder_type: str | None = None
    reminder_text: str | None = None
    recent_hud_hint: str | None = None
    guide_scope: str | None = None


def fresh_frame(hub: StateHub, game_id: str, max_age_sec: float = 5.0) -> TelemetryFrame | None:
    """Return latest frame only when fresh (<= max_age_sec) and without stale marker."""
    frame = hub.latest_frames.get(game_id)
    if frame is None:
        return None
    if not hub.frame_is_recent(game_id, max_age_sec=max_age_sec):
        return None
    ext = frame.extensions or {}
    if ext.get("telemetry_stale") is True:
        return None
    return frame


class SentenceSplitter:
    """Incrementally split streamed text into low-latency spoken clauses (capped at max_chars)."""

    def __init__(self, max_chars: int = 160) -> None:
        self.max_chars = max_chars
        self._buf = ""
        self._emitted_total = 0
        self._first_emitted = False

    def feed(self, delta: str) -> list[str]:
        if not delta or self._emitted_total >= self.max_chars:
            return []
        cleaned = _LOC_TAG_RE.sub("", delta)
        cleaned = re.sub(r"[*`#]+", "", cleaned)
        if not cleaned:
            return []

        remaining_cap = self.max_chars - self._emitted_total
        self._buf += cleaned
        if len(self._buf) > remaining_cap:
            self._buf = self._buf[:remaining_cap]

        out: list[str] = []
        while self._buf:
            if not self._first_emitted:
                split_at = None
                for m in _FIRST_SPLIT_RE.finditer(self._buf):
                    if m.end() >= 5:
                        split_at = m.end()
                        break
                if split_at is None and len(self._buf) >= 18:
                    split_at = 18
                if split_at is None:
                    break
                piece = self._buf[:split_at].strip()
                self._buf = self._buf[split_at:]
                if piece:
                    out.append(piece)
                    self._emitted_total += len(piece)
                    self._first_emitted = True
            else:
                split_at = None
                m = _LATER_SPLIT_RE.search(self._buf)
                if m:
                    split_at = m.end()
                elif len(self._buf) >= 28:
                    cm = _ANY_COMMA_RE.search(self._buf[16:])
                    if cm:
                        split_at = 16 + cm.end()
                if split_at is None:
                    break
                piece = self._buf[:split_at].strip()
                self._buf = self._buf[split_at:]
                if piece:
                    out.append(piece)
                    self._emitted_total += len(piece)
            if self._emitted_total >= self.max_chars:
                self._buf = ""
                break
        return out

    def flush(self) -> list[str]:
        rem = self._buf.strip()
        self._buf = ""
        if not rem or self._emitted_total >= self.max_chars:
            return []
        cap = self.max_chars - self._emitted_total
        piece = rem[:cap]
        self._emitted_total += len(piece)
        self._first_emitted = True
        return [piece] if piece else []


class SpeechPipeline:
    """Two-slot ordered TTS pipeline with Fail-Fast fallback and static atomic disk cache."""

    def __init__(
        self,
        synthesize_fn: Callable[[str, str], Any],
        send_pcm_fn: Callable[[bytes], Awaitable[None]],
        *,
        voice_id: str = "stella",
        cache_dir: Path | None = None,
    ) -> None:
        self._synthesize_fn = synthesize_fn
        self._send_pcm_fn = send_pcm_fn
        self.voice_id = voice_id
        self.cache_dir = cache_dir or DEFAULT_VOICE_CACHE_DIR
        self._slots = asyncio.Semaphore(2)
        self._order: asyncio.Queue[tuple[asyncio.Future[list[bytes]], bool] | None] = asyncio.Queue(maxsize=2)
        self._tasks: set[asyncio.Task[Any]] = set()
        self.failed = False
        self.error: str | None = None
        self.error_reason: str | None = None
        self.enqueued_count = 0
        self.first_pcm_ms: int | None = None
        self.tts_ttfb_ms: int | None = None
        self.tts_cache_hit = False
        self._start_t0 = time.perf_counter()
        self._consumer: asyncio.Task[None] | None = None

    def _cache_path(self, text: str) -> Path:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        safe_voice = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.voice_id or "default")
        return self.cache_dir / f"{safe_voice}-{digest}.pcm"

    def _read_cache(self, text: str) -> bytes | None:
        path = self._cache_path(text)
        try:
            if path.is_file():
                path.touch(exist_ok=True)
                data = path.read_bytes()
                return data if data else None
        except OSError:
            pass
        return None

    def _write_cache(self, text: str, pcm: bytes) -> None:
        if not pcm:
            return
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            target = self._cache_path(text)
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(pcm)
            tmp.replace(target)
            files = sorted(self.cache_dir.glob("*.pcm"), key=lambda p: p.stat().st_mtime)
            for stale in files[:-_MAX_CACHE_FILES]:
                with suppress(OSError):
                    stale.unlink()
        except OSError:
            pass

    def start(self) -> None:
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._consume_loop())

    async def enqueue(self, text: str, *, static: bool = False) -> None:
        if self.failed or not text.strip():
            return
        self.enqueued_count += 1
        self.start()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[list[bytes]] = loop.create_future()

        async def _produce() -> None:
            try:
                async with self._slots:
                    if self.failed:
                        if not fut.done():
                            fut.set_result([])
                        return
                    is_static = static or (text in STATIC_PHRASES)
                    if is_static:
                        cached = self._read_cache(text)
                        if cached is not None:
                            self.tts_cache_hit = True
                            if self.tts_ttfb_ms is None:
                                self.tts_ttfb_ms = 0
                            chunks = [cached[i : i + _PCM_CHUNK_BYTES] for i in range(0, len(cached), _PCM_CHUNK_BYTES)]
                            if not fut.done():
                                fut.set_result(chunks)
                            return

                    t_req = time.perf_counter()
                    chunks = []
                    buf = bytearray()
                    async for raw_chunk in self._synthesize_fn(text, self.voice_id):
                        if self.failed:
                            break
                        if self.tts_ttfb_ms is None:
                            self.tts_ttfb_ms = round((time.perf_counter() - t_req) * 1000)
                        buf.extend(raw_chunk)
                        while len(buf) >= _PCM_CHUNK_BYTES:
                            chunks.append(bytes(buf[:_PCM_CHUNK_BYTES]))
                            del buf[:_PCM_CHUNK_BYTES]
                    if buf:
                        # Ensure 16-bit sample alignment
                        if len(buf) % 2 == 1:
                            buf.append(0)
                        chunks.append(bytes(buf))
                    if is_static and chunks:
                        self._write_cache(text, b"".join(chunks))
                    if not fut.done():
                        fut.set_result(chunks)
            except asyncio.CancelledError:
                if not fut.done():
                    fut.cancel()
                raise
            except Exception as exc:
                self.failed = True
                self.error_reason = str(exc) or type(exc).__name__
                self.error = f"语音合成不可用，已保留文字提示 ({self.error_reason})"
                if not fut.done():
                    fut.set_result([])

        task = asyncio.create_task(_produce())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await self._order.put((fut, True))

    async def _consume_loop(self) -> None:
        try:
            while True:
                item = await self._order.get()
                if item is None:
                    break
                fut, _ = item
                chunks = await fut
                for chunk in chunks:
                    if not chunk:
                        continue
                    if self.first_pcm_ms is None:
                        self.first_pcm_ms = round((time.perf_counter() - self._start_t0) * 1000)
                    await self._send_pcm_fn(chunk)
        except asyncio.CancelledError:
            raise

    async def finish(self) -> None:
        if self._consumer is None:
            return
        await self._order.put(None)
        await self._consumer

    async def cancel(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._consumer is not None:
            self._consumer.cancel()
            with suppress(asyncio.CancelledError):
                await self._consumer
        for task in list(self._tasks):
            with suppress(asyncio.CancelledError):
                await task


def _apply_tts_diagnostics(
    metrics: dict[str, Any],
    pipe: SpeechPipeline,
    *,
    expected_audio: bool,
) -> None:
    if pipe.failed:
        metrics["code"] = "tts_failed"
        metrics["tts_diagnosis"] = "known"
        metrics["error"] = pipe.error or "语音合成失败，已保留文字提示"
        if pipe.error_reason:
            metrics["error_reason"] = pipe.error_reason
    elif expected_audio and pipe.enqueued_count > 0 and pipe.first_pcm_ms is None:
        metrics["code"] = "tts_no_audio"
        metrics["tts_diagnosis"] = "unknown"
        metrics["error"] = "未收到首包语音音频（原因未知：合成接口未返回有效 PCM 数据），已保留文字提示"
    else:
        metrics["tts_diagnosis"] = "ok"


async def voice_socket(request: web.Request) -> web.WebSocketResponse:
    """WebSocket `/ws/voice`: localhost-only, Origin-free full-duplex voice endpoint."""
    if request.headers.get("Origin"):
        raise web.HTTPForbidden(text="Origin header not allowed on /ws/voice")
    remote = request.remote or ""
    if remote and remote not in ("127.0.0.1", "::1", "localhost"):
        raise web.HTTPForbidden(text="Localhost connections only")

    state_hub: StateHub | None = None
    guide_agent: LlmGuideAgent | None = None
    for k, v in request.app.items():
        key_name = getattr(k, "_name", "") or ""
        if isinstance(v, StateHub) or key_name == "hub" or key_name.endswith(".hub"):
            state_hub = v
        elif isinstance(v, LlmGuideAgent) or key_name == "guide_agent" or key_name.endswith(".guide_agent"):
            guide_agent = v

    ws = web.WebSocketResponse(max_msg_size=4096)
    await ws.prepare(request)

    if state_hub is None or guide_agent is None:
        await ws.send_json({"code": "server_uninitialized", "error": "Voice dependencies not initialized"})
        await ws.close()
        return ws

    try:
        first_msg = await asyncio.wait_for(ws.receive(), timeout=10.0)
    except asyncio.TimeoutError:
        await ws.close()
        return ws

    if first_msg.type != WSMsgType.TEXT:
        await ws.send_json({"code": "invalid_message", "error": "Expected JSON text turn payload"})
        await ws.close()
        return ws

    if len(first_msg.data.encode("utf-8")) > 4096:
        await ws.send_json({"code": "payload_too_large", "error": "Payload exceeds 4096 bytes"})
        await ws.close()
        return ws

    try:
        turn = VoiceTurn.model_validate_json(first_msg.data)
    except (ValidationError, ValueError) as exc:
        await ws.send_json({"code": "invalid_turn", "error": str(exc)})
        await ws.close()
        return ws

    frame = fresh_frame(state_hub, turn.game_id, max_age_sec=5.0)
    if turn.reminder:
        if frame is not None and frame.session and (frame.session.in_cutscene or frame.session.in_menu or frame.session.paused):
            await ws.send_json({
                "metrics": {
                    "skipped": True,
                    "skip_reason": "session_suppressed",
                    "tts_diagnosis": "skipped",
                    "first_pcm_ms": None,
                }
            })
            await ws.close()
            return ws
        phrase = (turn.reminder_text or "").strip() or REMINDER_PHRASES.get(turn.reminder_type or "", "")
        if not phrase:
            await ws.send_json({
                "metrics": {
                    "skipped": True,
                    "skip_reason": "empty_reminder",
                    "tts_diagnosis": "skipped",
                    "first_pcm_ms": None,
                }
            })
            await ws.close()
            return ws
        pipe = SpeechPipeline(
            guide_agent.llm_client.synthesize,
            ws.send_bytes,
            voice_id=turn.voice_id,
        )
        await ws.send_json({"text_delta": phrase})
        await pipe.enqueue(phrase, static=True)
        await pipe.finish()
        metrics: dict[str, Any] = {
            "first_pcm_ms": pipe.first_pcm_ms,
            "tts_ttfb_ms": pipe.tts_ttfb_ms,
            "tts_cache_hit": pipe.tts_cache_hit,
        }
        _apply_tts_diagnostics(metrics, pipe, expected_audio=True)
        if metrics.get("code"):
            safe_print(
                f"[voice] reminder game={turn.game_id} code={metrics.get('code')} "
                f"diagnosis={metrics.get('tts_diagnosis')} error={metrics.get('error')}",
                flush=True,
            )
        await ws.send_json({"metrics": metrics})
        await ws.close()
        return ws

    if not turn.question.strip():
        await ws.send_json({"code": "empty_question", "error": "Question cannot be empty"})
        await ws.close()
        return ws

    def _latest_frame() -> TelemetryFrame | None:
        return fresh_frame(state_hub, turn.game_id, max_age_sec=5.0)

    has_nonempty_scope = isinstance(turn.guide_scope, str) and bool(turn.guide_scope.strip())
    if has_nonempty_scope and turn.guide_scope != guide_scope(frame):
        await ws.send_json({"code": "guide_context_changed", "error": "游戏进度或会话已变化，本次语音指令已取消。"})
        await ws.close()
        return ws

    pipeline = SpeechPipeline(
        guide_agent.llm_client.synthesize,
        ws.send_bytes,
        voice_id=turn.voice_id,
    )
    splitter = SentenceSplitter(max_chars=160)
    req = GuideRequest(
        game_id=turn.game_id,
        question=turn.question.strip(),
        hint_level="approach",
        voice=True,
        recent_hud_hint=turn.recent_hud_hint,
        expected_guide_scope=turn.guide_scope,
    )

    async def _run_reply() -> None:
        t0 = time.perf_counter()
        first_sentence_ms: int | None = None
        final_metrics: dict[str, Any] = {}
        try:
            live_frame = _latest_frame()
            if has_nonempty_scope and turn.guide_scope != guide_scope(live_frame):
                await pipeline.cancel()
                await ws.send_json({
                    "code": "guide_context_changed",
                    "error": "游戏进度或会话已变化，本次语音指令已取消。",
                })
                return
            async for event in guide_agent.ask_voice_stream(
                req,
                live_frame,
                auto_screen=turn.auto_screen,
                frame_provider=_latest_frame,
            ):
                if event.get("code") == "guide_context_changed":
                    await pipeline.cancel()
                    await ws.send_json({
                        "code": "guide_context_changed",
                        "error": str(event.get("error") or "游戏进度或会话已变化，本次语音指令已取消。"),
                    })
                    return
                if event.get("need_screen"):
                    await pipeline.enqueue(BRIDGE, static=True)
                    continue
                if "text_delta" in event:
                    delta = str(event["text_delta"])
                    await ws.send_json({"text_delta": delta})
                    for sentence in splitter.feed(delta):
                        if first_sentence_ms is None:
                            first_sentence_ms = round((time.perf_counter() - t0) * 1000)
                        await pipeline.enqueue(sentence)
                    continue
                if "answer" in event:
                    for sentence in splitter.flush():
                        if first_sentence_ms is None:
                            first_sentence_ms = round((time.perf_counter() - t0) * 1000)
                        await pipeline.enqueue(sentence)
                    final_metrics = dict(event.get("metrics") or {})
                    await ws.send_json({"answer": event["answer"]})
            await pipeline.finish()
            metrics_out: dict[str, Any] = {
                **final_metrics,
                "first_sentence_ms": first_sentence_ms,
                "first_pcm_ms": pipeline.first_pcm_ms,
                "tts_ttfb_ms": pipeline.tts_ttfb_ms,
                "tts_cache_hit": pipeline.tts_cache_hit,
                "text_ready_ms": round((time.perf_counter() - t0) * 1000),
            }
            _apply_tts_diagnostics(metrics_out, pipeline, expected_audio=True)
            diag_tail = (
                f" code={metrics_out.get('code')} diagnosis={metrics_out.get('tts_diagnosis')} error={metrics_out.get('error')}"
                if metrics_out.get("code")
                else ""
            )
            safe_print(
                f"[voice] game={turn.game_id} text_ms={metrics_out.get('text_ready_ms')} "
                f"first_pcm_ms={metrics_out.get('first_pcm_ms')} tts_ttfb_ms={metrics_out.get('tts_ttfb_ms')}{diag_tail}",
                flush=True,
            )
            await ws.send_json({"metrics": metrics_out})
        except asyncio.CancelledError:
            await pipeline.cancel()
            raise
        except Exception as exc:
            await pipeline.cancel()
            with suppress(Exception):
                await ws.send_json({"code": "turn_failed", "error": str(exc)})

    async def _wait_disconnect() -> None:
        async for msg in ws:
            if msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                break

    reply_task = asyncio.create_task(_run_reply())
    disc_task = asyncio.create_task(_wait_disconnect())
    done, pending = await asyncio.wait(
        {reply_task, disc_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for task in pending:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    if not ws.closed:
        await ws.close()
    return ws
