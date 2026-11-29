# PyInstaller spec of FamilyFilm.exe: ONE FILE, windowed (no console). Build with tools\build_exe.py.
# ffmpeg is not bundled: the program downloads and sets it up by itself (familyfilter/deps.py).
# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parent
STATIC = ROOT / "familyfilter" / "web" / "static"          # page, logo, icon, i18n/*.json (25 languages)
NOTICES = ROOT / "THIRD-PARTY-NOTICES.txt"                  # licenses of the bundled code (tools/make_notices.py)

hidden = (collect_submodules("familyfilter") + collect_submodules("anthropic")
          + ["clr", "webview.platforms.edgechromium", "webview.platforms.winforms"])

a = Analysis(
    [str(ROOT / "FamilyFilm.pyw")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[(str(STATIC), "familyfilter/web/static"), (str(NOTICES), ".")],
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "_tkinter", "pytest", "IPython", "matplotlib", "numpy", "PySide6", "PyQt5",
              "PyQt6", "gi", "cefpython3"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="FamilyFilm",
    icon=str(STATIC / "icon.ico"),
    version=str(ROOT / "tools" / "version_info.txt"),
    console=False,
    disable_windowed_traceback=False,
    upx=False,
    runtime_tmpdir=None,
)
