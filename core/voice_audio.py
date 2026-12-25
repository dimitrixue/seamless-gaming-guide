"""Client-side full-duplex audio worker: 16k ASR, 24k playback, pycaw ducking, /ws/voice."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
import json
from pathlib import Path
import struct
import sys
import threading
import time
from typing import Any, Callable, Iterator

import aiohttp

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STREAM_VOICE_DIR = REPO_ROOT / "data" / "runtime" / "voice"
DEFAULT_LEGACY_VOICE_PACK_DIR = REPO_ROOT / "data" / "runtime" / "voice-pack"

SAMPLE_RATE_IN = 16000
BLOCK_FRAMES_IN = 640  # 40ms @ 16kHz
SAMPLE_RATE_OUT = 24000
BLOCK_FRAMES_OUT = 480  # 20ms @ 24kHz
MAX_RECORD_SEC = 30.0
SILENCE_PEAK_THRESHOLD = 220

CANCEL_PHRASES = {"停止", "别说了", "取消", "停", "算了"}


def _import_sherpa_onnx() -> Any | None:
    try:
        import sherpa_onnx  # type: ignore[import-not-found]
        return sherpa_onnx
    except ImportError:
        if DEFAULT_LEGACY_VOICE_PACK_DIR.is_dir():
            pack_str = str(DEFAULT_LEGACY_VOICE_PACK_DIR)
            if pack_str not in sys.path:
                sys.path.insert(0, pack_str)
            try:
                import sherpa_onnx  # type: ignore[import-not-found]
                return sherpa_onnx
            except ImportError:
                return None
    return None


def _max_pcm_peak(pcm_bytes: bytes) -> int:
    if not pcm_bytes:
        return 0
    if np is not None:
        arr = np.frombuffer(pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)], dtype=np.int16)
        return int(np.max(np.abs(arr))) if arr.size else 0
    count = len(pcm_bytes) // 2
    if not count:
        return 0
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    return max(abs(s) for s in samples)


def _pcm_to_float_list(pcm_bytes: bytes) -> Any:
    trimmed = pcm_bytes[: len(pcm_bytes) - (len(pcm_bytes) % 2)]
    if np is not None:
        return np.frombuffer(trimmed, dtype=np.int16).astype(np.float32) / 32768.0
    count = len(trimmed) // 2
    samples = struct.unpack(f"<{count}h", trimmed)
    return [s / 32768.0 for s in samples]


@contextmanager
def duck_game(process_names: list[str], duck_percent: int) -> Iterator[None]:
    """Windows COM-safe WASAPI per-process ducking; never overwrites user volume changes."""
    if sys.platform != "win32" or not process_names or duck_percent <= 0:
        yield
        return

    targets = {p.strip().lower() for p in process_names if p and p.strip()}
    if not targets:
        yield
        return

    com_inited = False
    saved: list[tuple[Any, float, float]] = []
    try:
        import comtypes  # type: ignore[import-not-found]
        from pycaw.pycaw import AudioUtilities  # type: ignore[import-not-found]

        comtypes.CoInitialize()
        com_inited = True
        factor = max(0.05, min(1.0, 1.0 - float(duck_percent) / 100.0))
        for session in AudioUtilities.GetAllSessions():
            proc = getattr(session, "Process", None)
            if proc is None:
                continue
            try:
                pname = proc.name().lower()
            except Exception:
                continue
            if pname not in targets:
                continue
            vol = getattr(session, "SimpleAudioVolume", None)
            if vol is None:
                continue
            try:
                before = float(vol.GetMasterVolume())
                after = max(0.0, min(1.0, before * factor))
                if abs(after - before) >= 0.002:
                    vol.SetMasterVolume(after, None)
                    saved.append((vol, before, after))
            except Exception:
                continue
    except Exception:
        saved.clear()

    try:
        yield
    finally:
        for vol, before, after in saved:
            try:
                current = float(vol.GetMasterVolume())
                if abs(current - after) < 0.001:
                    vol.SetMasterVolume(before, None)
            except Exception:
                pass
        if com_inited:
            with suppress(Exception):
                import comtypes  # type: ignore[import-not-found]

                comtypes.CoUninitialize()


class VoiceAudio:
    """Single-worker serial audio capture/playback/COM + /ws/voice client."""

    def __init__(
        self,
        server_url: str,
        *,
        stream_dir: Path | None = None,
        legacy_pack_dir: Path | None = None,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.stream_dir = stream_dir or DEFAULT_STREAM_VOICE_DIR
        self.legacy_pack_dir = legacy_pack_dir or DEFAULT_LEGACY_VOICE_PACK_DIR
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice_audio")
        self._turn_locks: dict[int, asyncio.Lock] = {}
        self._recognizer: Any | None = None
        self._recognizer_mode: str = "unloaded"
        self._asr_error: str | None = None
        self._asr_lock = threading.Lock()
        self._interrupted = threading.Event()
        self._active_ws: aiohttp.ClientWebSocketResponse | None = None
        self._active_loop: asyncio.AbstractEventLoop | None = None
        self.last_error: str | None = None
        self._playback_error: str | None = None
        self.is_playing = False
        self.is_recording = False

    def _get_turn_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        key = id(loop)
        lock = self._turn_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[key] = lock
        return lock

    def prewarm_async(self) -> None:
        self.worker.submit(self._ensure_recognizer)

    def _ensure_recognizer(self) -> Any | None:
        with self._asr_lock:
            if self._recognizer is not None or self._asr_error is not None:
                return self._recognizer
            sherpa = _import_sherpa_onnx()
            if sherpa is None:
                self._asr_error = "未检测到 sherpa-onnx，语音识别不可用"
                return None

            enc = self.stream_dir / "encoder.int8.onnx"
            dec = self.stream_dir / "decoder.onnx"
            joi = self.stream_dir / "joiner.int8.onnx"
            tok = self.stream_dir / "tokens.txt"
            if enc.is_file() and dec.is_file() and joi.is_file() and tok.is_file():
                try:
                    self._recognizer = sherpa.OnlineRecognizer.from_transducer(
                        tokens=str(tok),
                        encoder=str(enc),
                        decoder=str(dec),
                        joiner=str(joi),
                        num_threads=2,
                        sample_rate=SAMPLE_RATE_IN,
                        feature_dim=80,
                        enable_endpoint_detection=False,
                    )
                    self._recognizer_mode = "online_transducer"
                    return self._recognizer
                except Exception as exc:
                    self._asr_error = f"流式模型加载失败: {exc}"

            if self.legacy_pack_dir.is_dir():
                for model_dir in sorted(self.legacy_pack_dir.glob("sherpa-onnx-sense-voice*")):
                    model_file = model_dir / "model.int8.onnx"
                    tokens_file = model_dir / "tokens.txt"
                    if model_file.is_file() and tokens_file.is_file():
                        try:
                            self._recognizer = sherpa.OfflineRecognizer.from_sense_voice(
                                model=str(model_file),
                                tokens=str(tokens_file),
                                num_threads=2,
                                use_itn=True,
                                language="zh",
                            )
                            self._recognizer_mode = "offline_sense_voice"
                            self._asr_error = None
                            return self._recognizer
                        except Exception as exc:
                            self._asr_error = f"SenseVoice 模型加载失败: {exc}"
            if self._asr_error is None:
                self._asr_error = "缺少本地 ASR 模型文件（请放入 data/runtime/voice/）"
            return None

    def transcribe(
        self,
        blocks: Iterator[bytes],
        on_partial: Callable[[str], None] | None = None,
    ) -> str:
        recognizer = self._ensure_recognizer()
        if recognizer is None:
            self.last_error = self._asr_error or "语音识别模型未就绪"
            return ""
        self.last_error = None
        peak = 0
        if self._recognizer_mode == "online_transducer":
            stream = recognizer.create_stream()
            last_text = ""
            for block in blocks:
                if not block:
                    continue
                peak = max(peak, _max_pcm_peak(block))
                samples = _pcm_to_float_list(block)
                stream.accept_waveform(SAMPLE_RATE_IN, samples)
                while recognizer.is_ready(stream):
                    recognizer.decode_stream(stream)
                txt = str(recognizer.get_result(stream) or "").strip()
                if txt and txt != last_text:
                    last_text = txt
                    if on_partial:
                        on_partial(txt)
            stream.input_finished()
            while recognizer.is_ready(stream):
                recognizer.decode_stream(stream)
            final_text = str(recognizer.get_result(stream) or "").strip()
        else:
            pcm_buf = bytearray()
            for block in blocks:
                if block:
                    peak = max(peak, _max_pcm_peak(block))
                    pcm_buf.extend(block)
            if peak < SILENCE_PEAK_THRESHOLD:
                self.last_error = "没有听清或音量过低，请靠近麦克风重试"
                return ""
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE_IN, _pcm_to_float_list(bytes(pcm_buf)))
            recognizer.decode_stream(stream)
            final_text = str(getattr(stream.result, "text", "") or "").strip()

        if peak < SILENCE_PEAK_THRESHOLD and not final_text:
            self.last_error = "没有听清或音量过低，请靠近麦克风重试"
            return ""
        cleaned = final_text.strip().rstrip("。！!？?,，")
        if cleaned in CANCEL_PHRASES:
            self.last_error = "已取消语音提问"
            return ""
        return final_text.strip()

    def record(
        self,
        release: threading.Event,
        on_partial: Callable[[str], None] | None = None,
    ) -> str:
        """Record 16kHz PCM until `release` is set (or MAX_RECORD_SEC), running on worker thread."""
        self.last_error = None
        self.is_recording = True
        try:
            try:
                import pyaudio  # type: ignore[import-not-found]
            except ImportError:
                self.last_error = "未安装 PyAudio，无法采集麦克风"
                return ""

            pa = pyaudio.PyAudio()
            stream = None
            try:
                stream = pa.open(
                    format=pyaudio.paInt16,
                    channels=1,
                    rate=SAMPLE_RATE_IN,
                    input=True,
                    frames_per_buffer=BLOCK_FRAMES_IN,
                )
                deadline = time.monotonic() + MAX_RECORD_SEC

                def _iter_blocks() -> Iterator[bytes]:
                    while not release.is_set() and not self._interrupted.is_set() and time.monotonic() < deadline:
                        try:
                            data = stream.read(BLOCK_FRAMES_IN, exception_on_overflow=False)
                        except Exception:
                            break
                        if data:
                            yield data

                return self.transcribe(_iter_blocks(), on_partial=on_partial)
            except Exception as exc:
                self.last_error = f"麦克风不可用: {exc}"
                return ""
            finally:
                if stream is not None:
                    with suppress(Exception):
                        stream.stop_stream()
                    with suppress(Exception):
                        stream.close()
                with suppress(Exception):
                    pa.terminate()
        finally:
            self.is_recording = False

    def _open_playback(self, stack: ExitStack) -> Any | None:
        self._playback_error = None
        try:
            import pyaudio  # type: ignore[import-not-found]

            pa = pyaudio.PyAudio()
            stack.callback(pa.terminate)
            out = pa.open(
                format=pyaudio.paInt16,
                channels=1,
                rate=SAMPLE_RATE_OUT,
                output=True,
                frames_per_buffer=BLOCK_FRAMES_OUT,
            )
            stack.callback(out.close)
            stack.callback(out.stop_stream)
            return out
        except Exception as exc:
            self._playback_error = f"{type(exc).__name__}: {exc}"
            return None

    def cancel(self) -> None:
        """Immediately abort active recording, playback, and server /ws/voice turn (<100ms)."""
        self._interrupted.set()
        ws, loop = self._active_ws, self._active_loop
        if ws is not None and loop is not None and loop.is_running() and not ws.closed:
            loop.call_soon_threadsafe(lambda: asyncio.create_task(ws.close()))

    async def run_voice_turn(
        self,
        *,
        game_id: str,
        release_event: threading.Event,
        process_names: list[str],
        duck_percent: int,
        voice_id: str,
        auto_screen: bool,
        recent_hud_hint: str | None,
        guide_scope_str: str | None,
        on_event: Callable[[dict[str, Any]], None],
        command_handler: Callable[[str], dict[str, Any] | None] | None = None,
        scope_validator: Callable[[], bool] | None = None,
    ) -> None:
        """Full PTT lifecycle: record -> optional client command intercept -> /ws/voice stream."""
        loop = asyncio.get_running_loop()
        self._active_loop = loop
        async with self._get_turn_lock():
            self._interrupted.clear()
            text = await loop.run_in_executor(
                self.worker,
                lambda: self.record(
                    release_event,
                    on_partial=lambda txt: on_event({"kind": "asr_partial", "text": txt}),
                ),
            )
            if self._interrupted.is_set() or not text:
                if self.last_error:
                    on_event({"kind": "error", "error": self.last_error})
                on_event({"kind": "done"})
                return

            if scope_validator is not None and not scope_validator():
                on_event({"kind": "error", "error": "游戏进度或会话已变化，本次语音指令已取消。"})
                on_event({"kind": "done"})
                return

            if command_handler is not None:
                handled = command_handler(text)
                if isinstance(handled, dict):
                    if handled.get("blocked") is True:
                        on_event({
                            "kind": "error",
                            "error": str(handled.get("error") or "游戏进度或会话已变化，本次语音指令已取消。"),
                        })
                        on_event({"kind": "done"})
                        return
                    on_event({"kind": "command_handled", "text": text, "hint": handled})
                    speak_text = str(handled.get("speak") or "").strip()
                    if not speak_text:
                        on_event({"kind": "done"})
                        return
                    payload = {
                        "game_id": game_id,
                        "voice_id": voice_id,
                        "reminder": True,
                        "reminder_text": speak_text,
                    }
                    await self._stream_turn(
                        payload=payload,
                        process_names=process_names,
                        duck_percent=duck_percent,
                        on_event=on_event,
                        emit_text_deltas=False,
                    )
                    return

            if scope_validator is not None and not scope_validator():
                on_event({"kind": "error", "error": "游戏进度或会话已变化，本次语音指令已取消。"})
                on_event({"kind": "done"})
                return

            on_event({"kind": "question_final", "text": text})
            payload = {
                "game_id": game_id,
                "question": text,
                "voice_id": voice_id,
                "auto_screen": auto_screen,
                "recent_hud_hint": recent_hud_hint,
                "guide_scope": guide_scope_str,
            }
            await self._stream_turn(
                payload=payload,
                process_names=process_names,
                duck_percent=duck_percent,
                on_event=on_event,
                emit_text_deltas=True,
            )

    async def play_reminder(
        self,
        *,
        game_id: str,
        voice_id: str,
        process_names: list[str],
        duck_percent: int,
        reminder_type: str | None = None,
        reminder_text: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        async with self._get_turn_lock():
            self._interrupted.clear()
            payload = {
                "game_id": game_id,
                "voice_id": voice_id,
                "reminder": True,
                "reminder_type": reminder_type,
                "reminder_text": reminder_text,
            }
            await self._stream_turn(
                payload=payload,
                process_names=process_names,
                duck_percent=duck_percent,
                on_event=on_event or (lambda _ev: None),
                emit_text_deltas=False,
            )

    async def _stream_turn(
        self,
        *,
        payload: dict[str, Any],
        process_names: list[str],
        duck_percent: int,
        on_event: Callable[[dict[str, Any]], None],
        emit_text_deltas: bool,
    ) -> None:
        ws_url = self.server_url.replace("http://", "ws://").replace("https://", "wss://") + "/ws/voice"
        t_start = time.perf_counter()
        loop = asyncio.get_running_loop()

        audio_fut = loop.run_in_executor(
            self.worker,
            self._playback_worker_init,
            process_names,
            duck_percent,
        )
        stack: ExitStack | None = None
        out_stream: Any | None = None
        tail = b""
        first_write_logged = False
        received_pcm = False
        played_pcm = False
        server_metrics: dict[str, Any] | None = None
        transport_failed = False
        self.is_playing = True
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=45.0)) as client:
                async with client.ws_connect(ws_url, heartbeat=15.0) as ws:
                    self._active_ws = ws
                    self._active_loop = loop
                    await ws.send_json(payload)
                    stack, out_stream = await audio_fut
                    async for msg in ws:
                        if self._interrupted.is_set():
                            break
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            data = json.loads(msg.data)
                            if "text_delta" in data and emit_text_deltas:
                                on_event({"kind": "text_delta", "text": data["text_delta"]})
                            elif "answer" in data:
                                on_event({"kind": "answer", "answer": data["answer"]})
                            elif "metrics" in data:
                                raw_m = data["metrics"] if isinstance(data["metrics"], dict) else {}
                                server_metrics = {
                                    **raw_m,
                                    "client_received_pcm": received_pcm,
                                    "client_played_pcm": played_pcm,
                                }
                                if self._playback_error:
                                    server_metrics["playback_error"] = self._playback_error
                                on_event({"kind": "metrics", "metrics": server_metrics})
                            elif "code" in data and data.get("error"):
                                transport_failed = True
                                on_event({"kind": "error", "error": data["error"]})
                        elif msg.type == aiohttp.WSMsgType.BINARY:
                            chunk = tail + bytes(msg.data)
                            if len(chunk) % 2 == 1:
                                tail = chunk[-1:]
                                chunk = chunk[:-1]
                            else:
                                tail = b""
                            if chunk and not self._interrupted.is_set():
                                received_pcm = True
                                if out_stream is not None:
                                    if not first_write_logged:
                                        first_write_logged = True
                                        first_ms = round((time.perf_counter() - t_start) * 1000)
                                        on_event({"kind": "first_audio_write", "ms": first_ms})
                                    await loop.run_in_executor(self.worker, out_stream.write, chunk)
                                    played_pcm = True
                        elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            transport_failed = True
            on_event({"kind": "error", "error": str(exc)})
        finally:
            self._active_ws = None
            self.is_playing = False
            if stack is None:
                with suppress(Exception):
                    stack, _ = await audio_fut
            if stack is not None:
                await loop.run_in_executor(self.worker, stack.close)
            if not self._interrupted.is_set() and not transport_failed:
                reminder_skipped = bool(
                    server_metrics is not None
                    and (server_metrics.get("skipped") is True or server_metrics.get("tts_diagnosis") == "skipped")
                )
                if reminder_skipped:
                    pass
                elif received_pcm and not played_pcm:
                    known_err = self._playback_error
                    on_event({
                        "kind": "tts_warning",
                        "code": "playback_failed",
                        "diagnosis": "known" if known_err else "unknown",
                        "error": (
                            f"本地音频播放设备不可用（{known_err}），已保留文字提示"
                            if known_err
                            else "已收到语音数据但未能播放（原因未知），已保留文字提示"
                        ),
                    })
                elif server_metrics is not None and server_metrics.get("code") in ("tts_failed", "tts_no_audio"):
                    on_event({
                        "kind": "tts_warning",
                        "code": server_metrics.get("code"),
                        "diagnosis": server_metrics.get("tts_diagnosis")
                        or ("known" if server_metrics.get("code") == "tts_failed" else "unknown"),
                        "error": server_metrics.get("error") or "语音合成未返回音频，已保留文字提示",
                    })
                elif not received_pcm and (
                    server_metrics is None or server_metrics.get("first_pcm_ms") is None
                ):
                    on_event({
                        "kind": "tts_warning",
                        "code": "tts_no_audio",
                        "diagnosis": "unknown",
                        "error": "未收到首包语音音频（原因未知），已保留文字提示",
                    })
            on_event({"kind": "done"})

    def _playback_worker_init(self, process_names: list[str], duck_percent: int) -> tuple[ExitStack, Any | None]:
        stack = ExitStack()
        stack.enter_context(duck_game(process_names, duck_percent))
        out = self._open_playback(stack)
        return stack, out

    def shutdown(self) -> None:
        self.cancel()
        self.worker.shutdown(wait=False)
