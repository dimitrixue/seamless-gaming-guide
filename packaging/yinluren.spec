from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules, collect_data_files

root = Path(SPECPATH).parent
a = Analysis(
    [str(root / "packaging/desktop_entry.py")],
    pathex=[str(root)],
    binaries=collect_dynamic_libs("sherpa_onnx") + collect_dynamic_libs("webview"),
    datas=collect_data_files("webview"),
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
