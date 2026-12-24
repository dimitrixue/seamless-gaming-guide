"""Optional Windows offline speech rendered to 24 kHz PCM, on one COM worker."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import sys
import threading

_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-tts")


def _render(text, voice_id, cancelled):
    if sys.platform != "win32":
        raise RuntimeError("Local speech requires Windows or a configured TTS service")
    import comtypes
    from comtypes.client import CreateObject
    comtypes.CoInitialize()
    try:
        voice = CreateObject("SAPI.SpVoice", dynamic=True)
        stream = CreateObject("SAPI.SpMemoryStream", dynamic=True)
        stream.Format.Type = 26  # SAFT24kHz16BitMono
        tokens = voice.GetVoices()
        for index in range(tokens.Count):
            token = tokens.Item(index)
            if ((voice_id != "default" and voice_id.lower() in token.GetDescription().lower())
                    or (voice_id == "default" and "804" in token.GetAttribute("Language").lower())):
                voice.Voice = token
                break
        voice.AudioOutputStream = stream
        voice.Speak(text, 1 | 16)  # async, never interpret input as XML
        while not voice.WaitUntilDone(10):
            if cancelled.is_set():
                voice.Speak("", 3)
                return b""
        return bytes(stream.GetData())
    finally:
        comtypes.CoUninitialize()


async def synthesize_local(text, voice_id="default"):
    cancelled = threading.Event()
    try:
        pcm = await asyncio.get_running_loop().run_in_executor(_worker, _render, text, voice_id, cancelled)
        for index in range(0, len(pcm), 1920):
            yield pcm[index:index + 1920]
    finally:
        cancelled.set()
