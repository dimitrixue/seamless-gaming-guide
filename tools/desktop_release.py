"""Assemble a fresh portable release from PyInstaller and reviewed public files only."""
import hashlib
from pathlib import Path
import re
import shutil
import tempfile

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
NAME = "引路人"
# Update these digests only when deliberately replacing the distributed ASR model.
MODELS = {
    "decoder.onnx": "06522ad63cec0fdf6809f4e1db9bb4f7d710c34582e3b35db62ac60eccafac7e",
    "encoder.int8.onnx": "5ac51e27981bb4dab01bb9be4958453ba50c3b61c063ddda0eab23fd3671aa4f",
    "joiner.int8.onnx": "b34584dc6f561089e1d747fedebb3765f2caa72c927ef54d7ca55e5ae40a814b",
    "tokens.txt": "6193c7ea1c96d0d9a1e9652789b40d13a8a913b434a5451e93158f5a09fd6652",
}


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def inventory(root):
    files = set()
    for path in root.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError(f"Unexpected link: {path.name}")
        if path.is_file():
            files.add(path.relative_to(root))
    return files


def sources(root):
    stage = root / "build" / "stage" / NAME
    files = {}
    for rel in inventory(stage):
        if rel != Path(NAME + ".exe") and rel.parts[0] != "_internal":
            raise ValueError(f"Unexpected freezer output: {rel}")
        files[rel] = stage / rel
    if Path(NAME + ".exe") not in files:
        raise ValueError("Missing frozen desktop executable")
    manifest = (root / "packaging/desktop-assets.txt").read_text("utf-8")
    for line in manifest.splitlines():
        rel = Path(line)
        if rel.is_absolute() or ".." in rel.parts or rel in files or not (root / rel).resolve().is_relative_to(root):
            raise ValueError(f"Invalid release asset: {rel}")
        files[rel] = root / rel
    for name in MODELS:
        rel = Path("data/runtime/voice") / name
        if not (root / rel).is_file() or digest(root / rel).hex() != MODELS[name]:
            raise ValueError(f"Missing or changed ASR asset: {name}")
        files[rel] = root / rel
    return files


def configured_credentials(root):
    values = set()
    for path in (root / ".env", root / "dist" / NAME / ".env"):
        if path.is_file():
            for name, value in dotenv_values(path, interpolate=False).items():
                if value and re.search(r"(?i)(key|token|secret|password)$", name):
                    values.add(value.encode("utf-8"))
    return values


def verify(folder, files, credentials=()):
    actual = inventory(folder)
    if actual != set(files):
        raise ValueError(f"Missing or orphaned files: {actual ^ set(files)}")
    for rel, source in files.items():
        target = folder / rel
        if rel.name.lower() in {".env", "hotkeys.json", "companion.json", "voice.json", "desktop-ready.json"} or (
            rel.name.lower().startswith(".env.") and rel != Path(".env.example")
        ) or rel.suffix.lower() in {".log", ".key", ".pfx"}:
            raise ValueError(f"Private file: {rel}")
        if credentials and rel.parts[0] != "_internal" and rel.suffix.lower() not in {".onnx", ".exe"}:
            data = target.read_bytes()
            if any(secret in data for secret in credentials):
                raise ValueError(f"Configured credential found in release asset: {rel}")
        if digest(target) != digest(source):
            raise ValueError(f"File mismatch: {rel}")
    template = (folder / ".env.example").read_text("utf-8-sig")
    if re.search(r"(?im)^\s*\w*(?:key|token|secret|password|app_id)\s*=[ \t]*\S", template):
        raise ValueError("Credential in environment template")


def build(root=ROOT):
    files = sources(root)
    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    out = dist / (NAME + "-release")
    if dist.resolve() != dist or out.resolve() != out:
        raise ValueError("Release path must be a local directory")
    with tempfile.TemporaryDirectory(dir=dist) as scratch:
        fresh = Path(scratch) / "fresh"
        for rel, source in files.items():
            (fresh / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, fresh / rel)
        verify(fresh, files, configured_credentials(root))
        old = Path(scratch) / "previous"
        if out.exists():
            out.rename(old)
        try:
            fresh.rename(out)
        except OSError:
            if old.exists():
                old.rename(out)
            raise
    print(f"Verified {len(files)} release files in {out}")


if __name__ == "__main__":
    build()
