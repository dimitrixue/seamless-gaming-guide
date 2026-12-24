from pathlib import Path
from PyInstaller.utils.hooks import collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).parent
a = Analysis([str(root / 'packaging/desktop_entry.py')], pathex=[str(root)],
    binaries=collect_dynamic_libs('sherpa_onnx'), datas=[],
    hiddenimports=collect_submodules('sherpa_onnx') + ['comtypes.client', 'core.guide_search'],
    excludes=['tkinter', 'matplotlib', 'scipy', 'pandas', 'torch', 'IPython', 'pytest', 'PySide6'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='引路人',
          console=False, upx=False, icon=str(root / 'assets/yinluren.ico'))
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name='引路人')
