"""Assemble a fresh portable release from PyInstaller and reviewed public files only."""
import argparse
import hashlib
import json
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


def plugin_sources(root):
    """Publish only the reviewed kit and a DLL tied to its exact source hash."""
    plugin = root / "games/gta5/mod"
    names = ["GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"]
    dll = plugin / "bin/GTAVTelemetryServer.dll"
    if dll.is_file():
        lock = json.loads((plugin / "bin/build-manifest.json").read_text("utf-8-sig"))
        for field, name in (("source_sha256", names[0]), ("artifact_sha256", "bin/GTAVTelemetryServer.dll")):
            if digest(plugin / name).hex() != lock[field]:
                raise ValueError("Plugin DLL/source checksum mismatch; rebuild before packaging")
        names += ["bin/GTAVTelemetryServer.dll", "bin/build-manifest.json"]
    return {Path("plugins/gta5") / name: plugin / name for name in names}


def sources(root, *, stage=None, voice_model_dir=None):
    stage = stage or root / "build" / "stage" / NAME
    kit = plugin_sources(root)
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
    files.update(kit)
    # The spec bundles copies in _internal too. A stale freezer directory
    # must not smuggle a different DLL or additional files into either copy.
    for rel, source in files.items():
        if (rel.is_relative_to("_internal/plugins/gta5")
                or rel.is_relative_to("_internal/games/gta5/mod")):
            public = files.get(rel.relative_to("_internal"))
            if public is None or digest(source) != digest(public):
                raise ValueError(f"Unverified frozen plugin file: {rel}")
    model_dir = voice_model_dir or root / "data/runtime/voice"
    for name in MODELS:
        rel = Path("data/runtime/voice") / name
        source = model_dir / name
        if not source.is_file() or digest(source).hex() != MODELS[name]:
            raise ValueError(f"Missing or changed ASR asset: {name}")
        files[rel] = source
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


def build(root=ROOT, *, stage=None, voice_model_dir=None):
    files = sources(root, stage=stage, voice_model_dir=voice_model_dir)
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, help="Fresh PyInstaller application directory")
    parser.add_argument("--voice-model-directory", type=Path, help="Verified fixed-version ASR model directory")
    args = parser.parse_args()
    build(stage=args.stage, voice_model_dir=args.voice_model_directory)
