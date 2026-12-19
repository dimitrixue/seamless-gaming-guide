"""Install the official small Chinese streaming ASR model (explicit setup only)."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import tarfile
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
NAME = "sherpa-onnx-streaming-zipformer-zh-14M-2023-02-23"
URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{NAME}.tar.bz2"


def setup(proxy=None):
    folder = ROOT / "data/runtime/voice"
    folder.mkdir(parents=True, exist_ok=True)
    archive = folder / (NAME + ".tar.bz2")
    download = archive.with_suffix(".download")
    opener = build_opener(ProxyHandler({"https": proxy}) if proxy else ProxyHandler())
    if not archive.exists():
        with opener.open(Request(URL, headers={"User-Agent": "YinLuRen"}), timeout=45) as source, download.open("wb") as dest:
            while block := source.read(1024 * 1024):
                dest.write(block)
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
