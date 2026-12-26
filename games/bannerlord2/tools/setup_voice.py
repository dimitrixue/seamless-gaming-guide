"""Install the official 2025 Chinese streaming ASR model (explicit setup only)."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import tarfile
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
NAME = "sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{NAME}.tar.bz2"
ARCHIVE_SHA256 = "5a2832047ea1f97dd0dc595b816c230c4bafad65cfc0341fa57517cadc50afd0"


def setup(proxy=None):
    folder = ROOT / "data/runtime/voice"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / (NAME + ".tar.bz2")
    download = archive.with_suffix(".download")
    opener = build_opener(ProxyHandler({"https": proxy}) if proxy else ProxyHandler())
    if not archive.exists():
        digest = sha256()
        with opener.open(Request(URL, headers={"User-Agent": "YinLuRen"}), timeout=120) as source, download.open("wb") as dest:
            while block := source.read(1024 * 1024):
                dest.write(block)
                digest.update(block)
        if digest.hexdigest() != ARCHIVE_SHA256:
            download.unlink(missing_ok=True)
            raise RuntimeError("ASR archive SHA256 mismatch")
        download.replace(archive)
    names = {"encoder.int8.onnx": "encoder", "decoder.onnx": "decoder",
             "joiner.int8.onnx": "joiner", "tokens.txt": "tokens"}
    found = {}
    with tarfile.open(archive, "r:bz2") as tar:
        for member in tar:
            base = Path(member.name).name
            for target, prefix in names.items():
                match = (base == "tokens.txt" if prefix == "tokens" else
                         base.startswith(prefix) and base.endswith(".int8.onnx") if "int8" in target else
                         base.startswith(prefix) and base.endswith(".onnx") and "int8" not in base)
                if member.isfile() and match and target not in found:
                    stream = tar.extractfile(member)
                    data = stream.read()
                    (folder / target).write_bytes(data)
                    found[target] = sha256(data).hexdigest()
    if set(found) != set(names):
        raise RuntimeError(f"Model archive missing expected assets: {set(names) - set(found)}")
    (folder / "source.json").write_text(json.dumps({"url": URL, "sha256": found}, indent=2), encoding="utf-8")
    print("ASR model ready", folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proxy")
    setup(parser.parse_args().proxy)
