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
game_data = [(str(p), str(p.relative_to(root).parent))
             for tree in (root / "games", root / "schemas")
             for p in sorted(tree.rglob("*"))
             if p.is_file() and p.suffix in {".py", ".json", ".lua", ".md"}]
a = Analysis(
    [str(root / "packaging/desktop_entry.py")],
    pathex=[str(root)],
    binaries=collect_dynamic_libs("sherpa_onnx") + collect_dynamic_libs("webview"),
    datas=collect_data_files("webview") + game_data + plugin_data,
    hiddenimports=(
        collect_submodules("sherpa_onnx")
        + collect_submodules("webview")
        + [
            "comtypes.client",
            "bs4",
            "core.advisory",
            "core.guide_search",
            "core.desktop_api",
            "core.companion_config",
            "core.process_watch",
            "core.waypoint_picker",
            "core.wiki",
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
