"""Local-only ASR and serialized audio/COM work for push-to-talk."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
import json
from pathlib import Path
import re
import tempfile
import threading
import time

import aiohttp

from core.voice import RUNTIME


@contextmanager
def duck_game(process_names, percent):
    """Restore only volumes the player has not changed while speech played."""
    from pycaw.pycaw import AudioUtilities
    changed = []
    try:
        targets = {name.lower() for name in process_names}
        for session in AudioUtilities.GetAllSessions():
            try:
                if session.Process and session.Process.name().lower() in targets:
                    volume = session.SimpleAudioVolume
                    before = volume.GetMasterVolume()
                    after = before * (1 - percent / 100)
                    volume.SetMasterVolume(after, None)
                    changed.append((volume, before, after))
            except Exception:
                continue
        yield
    finally:
        for volume, before, after in changed:
            try:
                if abs(volume.GetMasterVolume() - after) < .001:
                    volume.SetMasterVolume(before, None)
            except Exception:
                pass


class _SoundDeviceStream:
    """pyaudio 流的最小兼容包装（sounddevice 后端，Python 3.14 无 PyAudio 轮子时用）。"""

    def __init__(self, raw):
        self.raw = raw

    def read(self, frames, exception_on_overflow=False):
        data, _ = self.raw.read(frames)
        return bytes(data)

    def write(self, data, exception_on_underflow=False):
        import numpy as np
        self.raw.write(np.frombuffer(data, dtype=np.int16))

    def stop_stream(self):
        self.raw.stop()

    def close(self):
        self.raw.close()


class _SoundDeviceShim:
    """pyaudio.PyAudio 的最小兼容包装：open / terminate。"""

    paInt16 = 8

    def open(self, format=None, channels=1, rate=16000, input=False, output=False,
             frames_per_buffer=640):
        import sounddevice as sd
        if input:
            raw = sd.RawInputStream(samplerate=rate, channels=channels, dtype="int16",
                                    blocksize=frames_per_buffer)
        else:
            raw = sd.RawOutputStream(samplerate=rate, channels=channels, dtype="int16",
                                     blocksize=frames_per_buffer)
        raw.start()
        return _SoundDeviceStream(raw)

    def terminate(self):
        return None


class VoiceAudio:
    def __init__(self, model_dir=None):
        self.model_dir = model_dir or RUNTIME / "voice"
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-audio")
        self.recognizer = None
        self.hotwords = ()
        self.corrections = []
        self.lock = None
        self.closing = False
        self.active = 0
        self._audio = None
        self._shutdown_queued = False

    def _backend(self):
        """返回 (audio 工厂, paInt16 常量)；优先 PyAudio，缺轮子时退回 sounddevice。"""
        try:
            import pyaudio
            return pyaudio, pyaudio.paInt16
        except Exception:
            return _SoundDeviceShim(), _SoundDeviceShim.paInt16

    def _device(self):
        audio, _ = self._backend()
        if self._audio is None:
            self._audio = audio.PyAudio() if hasattr(audio, "PyAudio") else audio
        return self._audio

    def _terminate(self):
        if self._audio is not None:
            self._audio.terminate()
            self._audio = None

    def _finish_worker(self):
        if not self._shutdown_queued:
            self._shutdown_queued = True
            self.worker.submit(self._terminate)
            self.worker.shutdown(wait=False)

    def _write(self, data):
        self.output.write(data, exception_on_underflow=False)

    def configure_vocabulary(self, profile):
        """Called on the audio worker between turns when the active game changes."""
        profile = profile if isinstance(profile, dict) else {}
        words = tuple(dict.fromkeys(w for w in profile.get("hotwords", [])
                                   if isinstance(w, str) and 2 <= len(w) <= 32 and w.isalpha()))
        if words != self.hotwords:
            self.hotwords = words
            self.recognizer = None
        self.corrections = [
            (re.compile(r"[\s，,、。]*".join(map(re.escape, variant))), word)
            for variant, word in profile.get("corrections", {}).items()
            if 2 <= len(variant) <= 32 and word in words
        ]

    def normalize(self, text):
        for pattern, word in self.corrections:
            text = pattern.sub(word, text)
        return text

    def warmup(self):
        if self.recognizer is not None:
            return
        import sherpa_onnx
        names = ["encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt"]
        if not all((self.model_dir / name).is_file() for name in names):
            raise RuntimeError("缺少语音识别模型，请运行语音安装工具。")
        phrases = []
        if self.hotwords:
            tokens = {line.split()[0] for line in (self.model_dir / "tokens.txt").read_text(
                encoding="utf8").splitlines() if line.split()}
            phrases = [" ".join(word) for word in self.hotwords if set(word) <= tokens]
        with ExitStack() as stack:
            options = {"decoding_method": "greedy_search"}
            if phrases:
                # The transducer reads the tokenized dictionary at construction only.
                directory = stack.enter_context(tempfile.TemporaryDirectory())
                path = Path(directory) / "words.txt"
                path.write_text("\n".join(phrases) + "\n", encoding="utf8")
                options = dict(decoding_method="modified_beam_search", max_active_paths=8,
                               hotwords_file=str(path), hotwords_score=1.8)
            self.recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=str(self.model_dir / "tokens.txt"),
                encoder=str(self.model_dir / "encoder.int8.onnx"),
                decoder=str(self.model_dir / "decoder.onnx"),
                joiner=str(self.model_dir / "joiner.int8.onnx"),
                num_threads=2, sample_rate=16000, feature_dim=80,
                enable_endpoint_detection=False, **options,
            )

    def transcribe(self, blocks, partial):
        import numpy as np
        self.warmup()
        stream = self.recognizer.create_stream()
        last = ""
        for block in blocks:
            stream.accept_waveform(16000, np.frombuffer(block, dtype=np.int16).astype(np.float32) / 32768)
            while self.recognizer.is_ready(stream):
                self.recognizer.decode_stream(stream)
            text = self.normalize(self.recognizer.get_result(stream))
            if text != last:
                partial(text)
                last = text
        stream.accept_waveform(16000, np.zeros(4800, dtype=np.float32))
        stream.input_finished()
        while self.recognizer.is_ready(stream):
            self.recognizer.decode_stream(stream)
        return self.normalize(self.recognizer.get_result(stream))

    def record(self, release, interrupted, partial, peak=None, ready=None):
        import numpy as np
        _, pa_int16 = self._backend()
        self.warmup()
        audio = self._device()
        stream = None
        try:
            if release.is_set() or interrupted.is_set():
                return ""
            stream = audio.open(format=pa_int16, channels=1, rate=16000,
                                input=True, frames_per_buffer=640)
            if ready and not (release.is_set() or interrupted.is_set()):
                ready()
            deadline = time.monotonic() + 30
            def blocks():
                while not release.is_set() and not interrupted.is_set() and time.monotonic() < deadline:
                    block = stream.read(640, exception_on_overflow=False)
                    if peak and block:
                        samples = np.frombuffer(block, dtype=np.int16).astype(np.int32)
                        peak(float(np.abs(samples).max()) / 32768)
                    yield block
            return self.transcribe(blocks(), partial).strip()
        finally:
            if stream:
                try:
                    stream.stop_stream()
                finally:
                    stream.close()

    def prepare(self):
        import comtypes
        _, pa_int16 = self._backend()
        self.stack = ExitStack()
        try:
            comtypes.CoInitialize()
            self.stack.callback(comtypes.CoUninitialize)
            audio = self._device()
            self.output = audio.open(format=pa_int16, channels=1, rate=24000, output=True,
                                     frames_per_buffer=480)
            self.stack.callback(self.output.close)
            self.stack.callback(self.output.stop_stream)
            return True
        except Exception:
            self.stack.close()
            return False

    def start_duck(self, names, percent):
        try:
            self.stack.enter_context(duck_game(names, percent))
        except Exception:
            pass

    async def run(self, *args):
        self.active += 1
        try:
            if not self.closing:
                await self._run(*args)
        finally:
            self.active -= 1
            if self.closing and not self.active:
                self._finish_worker()

    async def _run(self, server, turn, settings, release, interrupted, emit, process_names):
        # No recordings leave this process. Only the recognized question is sent.
        loop = asyncio.get_running_loop()
        if self.lock is None:
            self.lock = asyncio.Lock()
        async with self.lock:
            if interrupted.is_set():
                return
            try:
                question = await loop.run_in_executor(
                    self.worker, self.record, release, interrupted,
                    lambda text: emit({"kind": "partial", "text": text}),
                    lambda peak: emit({"kind": "peak", "value": peak}),
                    lambda: emit({"kind": "listening", "text": "请说话，松开发送。"}))
                if interrupted.is_set():
                    return
                if not question:
                    emit({"kind": "empty"})
                    return
                if question.strip("，。！？ ") in {"停止", "别说了", "取消", "停", "算了"}:
                    emit({"kind": "cancelled"})
                    return
                emit({"kind": "recognized", "text": question})
                turn = {**turn, "question": question, "voice_id": settings.voice_id,
                        "auto_screen": settings.auto_screen}
                await self.request(server, turn, settings, interrupted, emit, process_names)
            except asyncio.CancelledError:
                raise
            except Exception:
                emit({"kind": "error", "text": "语音输入不可用，请检查麦克风和识别模型，或按 F9 提问。"})

    async def request(self, server, turn, settings, interrupted, emit, process_names):
        loop = asyncio.get_running_loop()
        request_started = time.monotonic()
        ready = loop.run_in_executor(self.worker, self.prepare)
        queue = asyncio.Queue(maxsize=16)
        async def play():
            enabled = await asyncio.shield(ready)
            tail = b""
            started = False
            while True:
                block = await queue.get()
                if block is None or interrupted.is_set():
                    return
                if not enabled:
                    continue
                data = tail + block
                tail = data[len(data) // 2 * 2:]
                data = data[:len(data) // 2 * 2]
                if not data:
                    continue
                if not started:
                    emit({"kind": "speaking"})
                    started = True
                    emit({"kind": "latency", "first_audio_write_ms": round((time.monotonic() - request_started) * 1000)})
                    await loop.run_in_executor(self.worker, self.start_duck, process_names, settings.duck_percent)
                for index in range(0, len(data), 960):
                    if interrupted.is_set():
                        return
                    try:
                        await loop.run_in_executor(self.worker, self._write, data[index:index + 960])
                    except Exception:
                        enabled = False
                        break
        async def receive():
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90), trust_env=False) as client:
                async with client.ws_connect(server.replace("http", "ws", 1) + "/ws/voice", max_msg_size=65536) as ws:
                    await ws.send_json(turn)
                    emit({"kind": "latency", "ws_connect_ms": round((time.monotonic() - request_started) * 1000)})
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            await queue.put(msg.data)
                        elif msg.type == aiohttp.WSMsgType.TEXT:
                            data = json.loads(msg.data)
                            emit({"kind": "reply", **data})
            await queue.put(None)
        async def cancelled():
            while not interrupted.is_set():
                await asyncio.sleep(.015)
        player = asyncio.create_task(play())
        receiver = asyncio.create_task(receive())
        cancel = asyncio.create_task(cancelled())
        async def full():
            await receiver
            await player
        complete = asyncio.create_task(full())
        try:
            await asyncio.wait((complete, cancel), return_when=asyncio.FIRST_COMPLETED)
            if complete.done():
                await complete
        finally:
            for task in (complete, receiver, player, cancel):
                task.cancel()
            await asyncio.gather(complete, receiver, player, cancel, return_exceptions=True)
            # prepare() cannot be interrupted mid COM initialization.
            await asyncio.shield(ready)
            await loop.run_in_executor(self.worker, self.stack.close)

    async def reminder(self, server, turn, settings, interrupted, emit, names):
        if self.lock is None:
            self.lock = asyncio.Lock()
        self.active += 1
        try:
            async with self.lock:
                if not interrupted.is_set() and not self.closing:
                    await self.request(server, turn, settings, interrupted, emit, names)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self.active -= 1
            if self.closing and not self.active:
                self._finish_worker()

    def shutdown(self):
        self.closing = True
        if not self.active:
            self._finish_worker()
