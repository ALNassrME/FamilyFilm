"""Build the desktop program: dist\\FamilyFilm.exe - ONE file (PyInstaller one-file, no console).

    .venv\\Scripts\\python.exe tools\\build_exe.py          (or double-click build_exe.bat)

Needs pyinstaller and pywebview in the venv. ffmpeg is not bundled: on first start the program downloads
it and sets it up by itself (familyfilter/deps.py); Claude Code and WebView2 are checked the same way.
Nothing is built when tools\\version_info.txt (the exe's file properties) does not carry the version of
familyfilter.__version__, or when the i18n catalogs have errors.
The exe packs THIRD-PARTY-NOTICES.txt as it is, and tools\\make_notices.py writes that file from the last
build: so after a dependency update, build, run tools\\make_notices.py, then build again.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"
WORK = ROOT / "build"
EXE = DIST / "FamilyFilm.exe"
SPEC = ROOT / "tools" / "FamilyFilm.spec"
STATIC = ROOT / "familyfilter" / "web" / "static"
VERSION_INFO = ROOT / "tools" / "version_info.txt"
sys.path.insert(0, str(ROOT))


def version_problems(text: str, version: str) -> list[str]:
    """What in version_info.txt (``text``) differs from ``version`` such as "1.2.3": the filevers and
    prodvers tuples must be (1, 2, 3, 0), the FileVersion and ProductVersion strings "1.2.3"."""
    parts = [int(m.group()) for p in version.split(".") if (m := re.match(r"\d+", p))][:4]
    want = tuple(parts + [0] * (4 - len(parts)))
    problems = []
    for name in ("filevers", "prodvers"):
        m = re.search(rf"\b{name}\s*=\s*\(([^)]*)\)", text)
        got = tuple(int(x) for x in re.findall(r"\d+", m.group(1))) if m else None
        if got != want:
            problems.append(f"{name} = {got} (expected {want})")
    for name in ("FileVersion", "ProductVersion"):
        m = re.search(rf"StringStruct\(\s*'{name}'\s*,\s*'([^']*)'\s*\)", text)
        got = m.group(1) if m else None
        if got != version:
            problems.append(f"{name} = {got!r} (expected {version!r})")
    return problems


def main() -> int:
    from familyfilter import __version__
    t0 = time.time()
    problems = version_problems(VERSION_INFO.read_text(encoding="utf-8"), __version__)
    if problems:
        print(f"tools\\version_info.txt does not match familyfilter.__version__ {__version__}: "
              + "; ".join(problems))
        return 1
    if not (STATIC / "icon.ico").is_file():
        subprocess.run([sys.executable, str(ROOT / "tools" / "make_icon.py")], check=True)
    # the catalogs (static/i18n/*.json) must be consistent before they are packed
    if subprocess.run([sys.executable, str(ROOT / "tools" / "i18n_build.py"), "--check"]).returncode != 0:
        print("i18n catalogs have errors: run tools\\i18n_build.py first")
        return 1
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
           "--distpath", str(DIST), "--workpath", str(WORK), str(SPEC)]
    print("building:", " ".join(cmd), flush=True)
    rc = subprocess.run(cmd, cwd=str(ROOT)).returncode
    if rc != 0 or not EXE.is_file():
        print("PyInstaller failed", rc)
        return rc or 1
    print(f"done in {time.time() - t0:.0f} s: {EXE} (version {__version__}), "
          f"{EXE.stat().st_size / 1e6:.1f} MB - one file, nothing else is needed next to it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
