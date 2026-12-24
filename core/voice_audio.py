"""HUD audio worker. PortAudio, ONNX and Windows audio sessions stay off Qt."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, suppress
from functools import lru_cache
import threading
import time

import aiohttp

from core.http_client import client_session
from core.voice import RUNTIME, VoiceSettings, VoiceTurn

MODEL = RUNTIME / "voice"


@lru_cache(maxsize=1)
def recognizer():
    import sherpa_onnx

    files = dict(encoder="encoder.int8.onnx", decoder="decoder.onnx", joiner="joiner.int8.onnx", tokens="tokens.txt")
    if not all((MODEL / name).is_file() for name in files.values()):
        raise FileNotFoundError("voice_model")
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        **{key: str(MODEL / name) for key, name in files.items()}, num_threads=2, provider="cpu",
    )


def transcribe(blocks, partial):
    import numpy as np

    model = recognizer()
    stream = model.create_stream()
    previous = ""
    for block in blocks:
        stream.accept_waveform(16000, np.frombuffer(block, dtype="<i2").astype(np.float32) / 32768)
        while model.is_ready(stream):
            model.decode_stream(stream)
        text = model.get_result(stream).strip()
        if text and text != previous:
            partial(text)
            previous = text
    stream.accept_waveform(16000, np.zeros(4800, dtype=np.float32))
    stream.input_finished()
    while model.is_ready(stream):
        model.decode_stream(stream)
    return model.get_result(stream).strip()


@contextmanager
def audio_stream(record, owner, release=None):
    import pyaudio

    if owner.audio is None:
        owner.audio = pyaudio.PyAudio()
    if record and release.is_set():
        raise InterruptedError
    stream = owner.audio.open(format=pyaudio.paInt16, channels=1, rate=16000 if record else 24000,
                              input=record, output=not record, frames_per_buffer=640 if record else 480)
    try:
        yield stream
    finally:
        stream.close()


def record(release, partial, owner):
    recognizer()
    if release.is_set():
        return ""

    def blocks():
        if release.is_set():
            return
        with audio_stream(True, owner, release) as mic:
            partial("松开提交，再按打断")
            deadline = time.monotonic() + 30
            while not release.is_set():
                if time.monotonic() >= deadline:
                    raise TimeoutError
                yield mic.read(640, exception_on_overflow=False)

    return transcribe(blocks(), partial)


@contextmanager
def game_sessions(processes):
    volumes = []
    with ExitStack() as stack:
        if processes:
            with suppress(Exception):
                import comtypes
                from pycaw.pycaw import AudioUtilities

                comtypes.CoInitialize()
                stack.callback(comtypes.CoUninitialize)
                names = {name.lower() for name in processes}
                for session in AudioUtilities.GetAllSessions():
                    with suppress(Exception):
                        proc = session.Process
                        if proc and proc.name().lower() in names:
                            volumes.append(session.SimpleAudioVolume)
        yield volumes


@contextmanager
def duck_game(processes, percent, prepared=None):
    """Keep player volume changes made while a hint is playing."""
    originals = []
    with ExitStack() as stack:
        if prepared is None:
            prepared = stack.enter_context(game_sessions(processes if percent else []))
        try:
            for volume in prepared:
                with suppress(Exception):
                    before = volume.GetMasterVolume()
                    after = before * (1 - percent / 100)
                    volume.SetMasterVolume(after, None)
                    originals.append((volume, before, after))
            yield
        finally:
            for volume, before, after in originals:
                with suppress(Exception):
                    if abs(volume.GetMasterVolume() - after) < 0.001:
                        volume.SetMasterVolume(before, None)


class VoiceAudio:
    def __init__(self):
        # Keep COM cleanup, playback and the next recording on one serial worker.
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice")
        self.release = threading.Event()
        self.future = None
        self.audio = self.session = self.loop = None
        self.interrupted = threading.Event()
        self.closed = False
        self.turn_lock = asyncio.Lock()

    def cancel(self):
        self.release.set()
        self.interrupted.set()
        if self.future:
            self.future.cancel()
            self.future = None

    async def aclose(self):
        if self.session is not None:
            await self.session.close()
            self.session = None

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.cancel()

        def terminate():
            if self.audio is not None:
                self.audio.terminate()
                self.audio = None

        async def shutdown():
            async with self.turn_lock:
                await self.aclose()
                await asyncio.get_running_loop().run_in_executor(self.worker, terminate)
                self.worker.shutdown(wait=False)

        if self.loop and self.loop.is_running() and (self.turn_lock.locked() or
                                                    (self.session and not self.session.closed)):
            asyncio.run_coroutine_threadsafe(shutdown(), self.loop)
        else:
            self.worker.submit(terminate)
            self.worker.shutdown(wait=True)

    def start(self, loop, url, gid, settings: VoiceSettings, processes, notify, reminder=False, recent_hud_hint=None):
        if self.closed:
            return
        self.cancel()
        self.release = threading.Event()
        self.interrupted = threading.Event()
        task = self._serial_turn(
            url, gid, settings, processes, notify, self.release, reminder, self.interrupted, recent_hud_hint,
        )
        self.future = asyncio.run_coroutine_threadsafe(task, loop)

    async def _serial_turn(self, *args):
        # Finish COM and stream cleanup before the next recording can enter the worker.
        async with self.turn_lock:
            if not self.closed:
                await self._run(*args)

    async def _run(
        self, url, gid, settings, processes, notify, release, reminder, interrupted=None, recent_hud_hint=None,
    ):
        self.loop = loop = asyncio.get_running_loop()
        interrupted = interrupted or self.interrupted
        stack = ExitStack()
        prepared = None
        try:
            question = "低生命值提醒"
            if not reminder:
                try:
                    question = await loop.run_in_executor(
                        self.worker, record, release, lambda text: notify("partial", text), self,
                    )
                except InterruptedError:
                    return notify("cancel", "")
                except (ImportError, FileNotFoundError):
                    return notify("error", "语音组件或中文模型未安装，请使用托盘文字提问")
                except TimeoutError:
                    return notify("error", "单次说话限时 30 秒，请松开再试")
                except Exception:
                    return notify("error", "无法使用麦克风，请检查默认输入设备和权限")
                if not question:
                    return notify("error", "没听清，请按住语音键再说一次")
                if question in {"停止", "别说了", "取消", "停", "算了"}:
                    return notify("cancel", "")
                notify("thinking", question)
            turn = VoiceTurn(
                game_id=gid,
                question=question,
                voice_id=settings.voice_id,
                auto_screen=settings.auto_screen,
                reminder=reminder,
                recent_hud_hint=recent_hud_hint[:320] if isinstance(recent_hud_hint, str) and recent_hud_hint.strip() else None,
            )

            def prepare():
                volumes = stack.enter_context(game_sessions(processes if settings.duck_percent else []))
                if interrupted.is_set():
                    return volumes, None
                start = time.monotonic()
                try:
                    output = stack.enter_context(audio_stream(False, self))
                except Exception:
                    return volumes, None  # Retry when PCM actually arrives.
                notify("metrics", {"audio_open_ms": round(1000 * (time.monotonic() - start))})
                return volumes, output

            prepared = loop.run_in_executor(self.worker, prepare)
            if self.session is None or self.session.closed:
                self.session = client_session(timeout=aiohttp.ClientTimeout(sock_connect=3))
            start = time.monotonic()
            async with self.session.ws_connect(url + "/ws/voice") as ws:
                notify("metrics", {"ws_connect_ms": round(1000 * (time.monotonic() - start))})
                await ws.send_json(turn.model_dump())
                await self._play(ws, processes, settings.duck_percent, notify, interrupted, prepared)
        except Exception:
            notify("error", "语音连接中断，请检查攻略服务或音频设备")
        finally:
            release.set()
            if prepared is not None:
                # Connection failure can bypass the playback consumer entirely.
                await asyncio.gather(prepared, return_exceptions=True)
            await loop.run_in_executor(self.worker, stack.close)
            notify("done", "")

    async def _play(self, ws, processes, percent, notify, interrupted=None, prepared=None):
        interrupted = interrupted or self.interrupted
        loop = asyncio.get_running_loop()
        stack = ExitStack()
        output = None

        def write(chunk):
            nonlocal output
            if interrupted.is_set():
                return
            first = output is None
            if first:
                output = warm_output
                if output is None:
                    start = time.monotonic()
                    output = stack.enter_context(audio_stream(False, self))
                    notify("metrics", {"audio_open_ms": round(1000 * (time.monotonic() - start))})
                stack.enter_context(duck_game(processes, percent, volumes))
            if interrupted.is_set():
                return
            output.write(chunk, exception_on_underflow=False)
            if first:
                notify("playing", time.monotonic())

        volumes = warm_output = None
        queue = asyncio.Queue(maxsize=32)

        async def receive():
            answered = received_pcm = False
            tail = b""
            while True:
                msg = await ws.receive(timeout=45)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = msg.json()
                    if "metrics" in data:
                        notify("metrics", data["metrics"])
                    if "error" in data:
                        notify("error", data["error"])
                        break
                    if "answer" in data:
                        answered = True
                        notify("answer", data["answer"])
                    elif "text_delta" in data:
                        notify("text_delta", data["text_delta"])
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    received_pcm = True
                    pcm = tail + msg.data
                    end = len(pcm) & ~1
                    tail = pcm[end:]
                    for offset in range(0, end, 1920):
                        await queue.put(pcm[offset:min(offset + 1920, end)])
                else:
                    if msg.type != aiohttp.WSMsgType.CLOSE or tail or (
                            not answered and not received_pcm):
                        notify("error", "语音播放未完成")
                    break
            await queue.put(None)

        async def play():
            nonlocal volumes, warm_output
            if prepared is not None:
                volumes, warm_output = await prepared
            while (pcm := await queue.get()) is not None:
                if interrupted.is_set():
                    raise asyncio.CancelledError
                await loop.run_in_executor(self.worker, write, pcm)
            if output and not interrupted.is_set():
                await loop.run_in_executor(self.worker, output.stop_stream)

        tasks = [asyncio.create_task(receive()), asyncio.create_task(play())]
        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            interrupted.set()
            if isinstance(ws, aiohttp.ClientWebSocketResponse):
                with suppress(Exception):
                    await ws.send_json({"cancel": True})
            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await loop.run_in_executor(self.worker, stack.close)
