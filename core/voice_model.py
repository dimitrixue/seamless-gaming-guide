"""Install the optional local Chinese ASR pack, or decode PCM from the HUD."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request


RATE = 16000
MAX_SECONDS = 20
MAX_BYTES = RATE * 2 * MAX_SECONDS
MIN_PEAK = 100
RUNTIME = Path(__file__).resolve().parents[1] / "data" / "runtime"
PACK = RUNTIME / "voice-pack"
NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{NAME}.tar.bz2"
SHA256 = "7305f7905bfcf77fa0b39388a313f3da35c68d971661a65475b56fb2162c8e63"
FILES = {"model.int8.onnx": 237115547, "tokens.txt": 315894}


def ready() -> bool:
    try:
        return (PACK / "sherpa_onnx").is_dir() and all(
            (PACK / NAME / name).stat().st_size == size for name, size in FILES.items()
        )
    except OSError:
        return False


def _install_model(archive: Path) -> None:
    digest = hashlib.sha256()
    with archive.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != SHA256:
        raise ValueError("语音包校验失败，请重新下载")
    folder = PACK / NAME
    folder.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r|bz2") as bundle:
        for item in bundle:
            filename = Path(item.name).name
            if filename in FILES and item.name == f"{NAME}/{filename}" and item.isfile():
                target = folder / filename
                tmp = target.with_suffix(".part")
                with bundle.extractfile(item) as src, tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                tmp.replace(target)


def install() -> None:
    PACK.mkdir(parents=True, exist_ok=True)
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--only-binary=:all:", "--upgrade",
        "--target", str(PACK), "sherpa-onnx==2.0.4",
    ], check=True)
    if not ready():
        print("正在下载中文语音模型（约 166 MB）…", flush=True)
        with tempfile.TemporaryDirectory(dir=PACK) as tmp:
            archive = Path(tmp) / "voice.tar.bz2"
            with urllib.request.urlopen(URL, timeout=60) as src, archive.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            _install_model(archive)
    load_recognizer()
    print("本地中文语音识别已就绪。")


def load_recognizer():
    sys.path.insert(0, str(PACK))
    import sherpa_onnx

    return sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(PACK / NAME / "model.int8.onnx"),
        tokens=str(PACK / NAME / "tokens.txt"),
        language="zh", use_itn=True, num_threads=2,
    )


def transcribe(recognizer, pcm: bytes) -> str:
    stream = recognizer.create_stream()
    # Give speech right at either recording boundary 100 ms of context.
    padding = bytes(RATE // 10 * 2)
    samples = memoryview(padding + pcm + padding).cast("h")
    stream.accept_waveform(RATE, [v / 32768.0 for v in samples])
    recognizer.decode_stream(stream)
    return stream.result.text.strip()


if __name__ == "__main__":
    if sys.argv[1:] == ["--decode"]:
        recognizer = load_recognizer()
        audio = sys.stdin.buffer.read(MAX_BYTES)
        result = transcribe(recognizer, audio)
        sys.stdout.buffer.write(result.encode("utf-8"))
    elif len(sys.argv) == 1:
        install()
    else:
        raise SystemExit("Usage: python -m core.voice_model")
