from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules, collect_data_files

root = Path(SPECPATH).parent
plugin_root = root / "games/gta5/mod"
plugin_files = ["GTAVTelemetryServer.cs", "build_gtav_mod.ps1", "DEPLOYMENT.md"]
if (plugin_root / "bin/GTAVTelemetryServer.dll").is_file():
    import hashlib
    import json
    manifest = json.loads((plugin_root / "bin/build-manifest.json").read_text(encoding="utf-8-sig"))
    for field, name in (("source_sha256", "GTAVTelemetryServer.cs"), ("artifact_sha256", "bin/GTAVTelemetryServer.dll")):
        if hashlib.sha256((plugin_root / name).read_bytes()).hexdigest() != manifest[field]:
            raise ValueError("Plugin DLL/source checksum mismatch; rebuild before packaging")
    plugin_files += ["bin/GTAVTelemetryServer.dll", "bin/build-manifest.json"]
plugin_data = [(str(plugin_root / name), str(Path("plugins/gta5") / Path(name).parent))
               for name in plugin_files]
game_data = [(str(root / line), str(Path(line).parent))
             for line in (root / "packaging/desktop-assets.txt").read_text(encoding="utf-8").splitlines()
             if Path(line).parts[0] in {"games", "schemas", "skills"}]

a = Analysis(
    [str(root / "packaging/desktop_entry.py")],
    pathex=[str(root)],
    binaries=collect_dynamic_libs("sherpa_onnx") + collect_dynamic_libs("webview") + collect_dynamic_libs("miniaudio"),
    datas=collect_data_files("webview") + collect_data_files("certifi") + game_data + plugin_data,
    hiddenimports=(
        collect_submodules("sherpa_onnx")
        + collect_submodules("webview")
        + collect_submodules("edge_tts")
        + collect_submodules("miniaudio")
        + [
            "comtypes.client",
            "bs4",
            "certifi",
            "core.advisory",
            "core.guide_search",
            "core.desktop_api",
            "core.companion_config",
            "core.process_watch",
            "core.waypoint_picker",
            "core.wiki",
            "core.voice_tts",
            "core.plugin_packs",
            "pythonnet",
            "clr_loader",
        ]
    ),
    excludes=["tkinter", "matplotlib", "scipy", "pandas", "torch", "IPython", "pytest", "PySide6"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="引路人",
    console=False,
    upx=False,
    icon=str(root / "assets/yinluren.ico"),
)
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="引路人")
