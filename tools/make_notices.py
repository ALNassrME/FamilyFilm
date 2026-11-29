"""Write THIRD-PARTY-NOTICES.txt: the licenses of the third-party code inside FamilyFilm.exe.

    .venv\\Scripts\\python.exe tools\\make_notices.py       after tools\\build_exe.py (reads its build folder)

What the exe contains comes from the tables of contents PyInstaller wrote for the last build
(build\\FamilyFilm\\PYZ-00.toc and PKG-00.toc). Every file listed there is traced to the installed
distribution that owns it (importlib.metadata, RECORD), so run this with the Python of the build venv.
Build tools that never reach the exe (pip, altgraph, pefile, pywin32-ctypes ...) are not in those tables,
so they are not listed. Of PyInstaller only the part every PyInstaller program carries (bootloader and
run-time hooks) is in the exe; it gets the licensing terms of that part.

For each bundled distribution the notices give its name, version, license and the license files it ships
(and vendored license files next to bundled code, or in the .dist-info folder of a distribution vendored
inside it, such as setuptools/_vendor/tomli-2.4.0.dist-info, when that one's code is bundled); then
CPython's own LICENSE.txt from the base interpreter (PSF license, plus OpenSSL, libffi, bzip2 ... of the
Windows build) and the notices of the software incorporated in Python (from Doc\\html\\license.html of the
base interpreter, plus HACL*), the license of the Microsoft WebView2 SDK files pywebview carries, and a note
on ffmpeg, which is downloaded on first start, not bundled.
Nothing is installed or downloaded. tools\\FamilyFilm.spec packs the file into the exe, so after a
dependency update: build, run this, then build again.
"""
from __future__ import annotations

import argparse
import ast
import os
import platform
import re
import sys
import textwrap
from html.parser import HTMLParser
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build" / "FamilyFilm"
OUT = ROOT / "THIRD-PARTY-NOTICES.txt"
TOCS = ("PYZ-00.toc", "PKG-00.toc")
LICENSE_FILE = re.compile(r"^(licen[cs]e|copying|notice|authors)", re.I)
WEBVIEW2_FILE = re.compile(r"^(microsoft\.web\.webview2\.[\w.]+\.dll|webview2loader\.dll)$", re.I)
PYINSTALLER = "pyinstaller"
WIDTH = 100
RULE = "=" * WIDTH

# The WebView2 files come from Microsoft's NuGet package Microsoft.Web.WebView2; the pywebview wheel carries
# the DLLs but not this text (it is the LICENSE.txt of that package).
WEBVIEW2_SDK_LICENSE = """\
Copyright (C) Microsoft Corporation. All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are
met:

   * Redistributions of source code must retain the above copyright
notice, this list of conditions and the following disclaimer.
   * Redistributions in binary form must reproduce the above
copyright notice, this list of conditions and the following disclaimer
in the documentation and/or other materials provided with the
distribution.
   * The name of Microsoft Corporation, or the names of its contributors
may not be used to endorse or promote products derived from this
software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
"AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
"""

# Python's own license page (Doc\html\license.html of the base interpreter): its chapter on the software
# incorporated in Python. Parts whose text the Windows LICENSE.txt already holds are not repeated.
INCORPORATED = "licenses-and-acknowledgements-for-incorporated-software"
IN_LICENSE_TXT = {"openssl", "libffi"}

# HACL* (the hash functions of these modules, built into the Python DLL of the Windows build) is not on that
# page; this is the notice at the head of its sources in CPython (Modules/_hacl).
HACL_MODULES = ("_md5", "_sha1", "_sha2", "_sha3", "_blake2", "_hmac")
HACL_NOTICE = """\
MIT License

Copyright (c) 2016-2022 INRIA, CMU and Microsoft Corporation
Copyright (c) 2022-2023 HACL* Contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""

# Keep in step with familyfilter/deps.py (FFMPEG_SOURCES, the WebView2 and Claude Code installers).
NOT_BUNDLED = """\
ffmpeg (ffmpeg.exe and ffprobe.exe) is not part of FamilyFilm.exe. On the first start the program
downloads a build from gyan.dev ("release essentials") or, when that fails, from BtbN/FFmpeg-Builds on
GitHub, checks it against the published SHA-256 and keeps only ffmpeg.exe and ffprobe.exe in
%LOCALAPPDATA%\\FamilyFilm\\tools\\ffmpeg. FFmpeg is free software under the GNU LGPL / GPL; these builds
are published by their providers under the GNU GPL. See https://ffmpeg.org/legal.html and the
provider's page (https://www.gyan.dev/ffmpeg/builds/, https://github.com/BtbN/FFmpeg-Builds).

The Microsoft Edge WebView2 Runtime and Claude Code are not bundled either: when one is missing, the
program runs the official installer of Microsoft or Anthropic, under that vendor's own terms.
"""


def norm(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def clean_text(text: str) -> str:
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip("\n")


def read_text(path) -> str:
    return clean_text(Path(path).read_text(encoding="utf-8", errors="replace"))


def load_toc(build: Path) -> list[tuple[str, str]]:
    """(name inside the exe, source path) of every entry of the build's tables of contents."""
    entries = []
    for name in TOCS:
        path = build / name
        if not path.is_file():
            sys.exit(f"{path} is missing: build the exe first (tools\\build_exe.py)")
        data = ast.literal_eval(path.read_text(encoding="utf-8"))
        # PYZ-00.toc is (archive, [entries]); PKG-00.toc is (archive, {flags}, [entries])
        items = next((x for x in data[1:] if isinstance(x, list)), [])
        for item in items:
            # a namespace package has no file (source '-'): never resolve such a source against the current folder
            if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], str) and os.path.isabs(item[1]):
                entries.append((str(item[0]), item[1]))
    return entries


def classify(entries):
    """({canonical name: (distribution, [bundled source paths], [names inside the exe])},
    [names inside the exe that come from the base interpreter], [sources nobody owns])."""
    owners: dict[str, metadata.Distribution] = {}
    for dist in metadata.distributions():
        for f in dist.files or ():
            owners.setdefault(norm(dist.locate_file(f)), dist)
    base, venv, root = (norm(p) + os.sep for p in (sys.base_prefix, sys.prefix, ROOT))
    dists: dict[str, tuple] = {}
    python, unknown = [], []
    for dest, src in entries:
        key = norm(src)
        dist = owners.get(key)
        if dist is not None:
            item = dists.setdefault(canonical(dist.metadata["Name"]), (dist, [], []))
            item[1].append(key)
            item[2].append(dest)
        elif key.startswith(base):
            python.append(dest)
        elif key.startswith(venv) or not key.startswith(root):   # an unowned package file, or from elsewhere
            unknown.append(src)
        # else: Family Film's own code and static files, or PyInstaller's work files in build\
    return dists, python, unknown


def vendored_dists(dist, bundled: list[str]) -> dict[tuple, metadata.Distribution]:
    """{parts of the folder: distribution} of the .dist-info folders of distributions vendored inside
    ``dist`` (such as setuptools/_vendor/tomli-2.4.0.dist-info) whose code is bundled, by that folder's
    RECORD; a vendored folder without a RECORD counts as bundled."""
    keys, seen, out = set(bundled), set(), {}
    for f in dist.files or ():
        info = next((f.parts[:i + 1] for i in range(1, len(f.parts) - 1) if f.parts[i].endswith(".dist-info")), None)
        if info is None or info in seen:
            continue
        seen.add(info)
        inner = metadata.Distribution.at(dist.locate_file("/".join(info)))
        files = inner.files
        if files is None or any(norm(inner.locate_file(g)) in keys for g in files):
            out[info] = inner
    return out


def license_files(dist, bundled: list[str]) -> list[tuple[str, str]]:
    """(file, text) of the license files of ``dist``: those of its .dist-info folder, vendored ones
    that sit in a folder whose code is bundled, and those of the .dist-info folders of bundled
    distributions vendored inside it (vendored_dists)."""
    folders = {os.path.dirname(p) for p in bundled}
    inner = vendored_dists(dist, bundled)
    out = []
    for f in dist.files or ():
        if not LICENSE_FILE.match(f.name) or f.suffix in (".py", ".pyc"):
            continue
        path = dist.locate_file(f)
        if not f.parts[0].endswith(".dist-info") and not any(f.parts[:len(info)] == info for info in inner):
            here = norm(Path(path).parent)
            if not any(d == here or d.startswith(here + os.sep) for d in folders):
                continue                                    # a vendored package that is not in the exe
        try:
            out.append((str(f), read_text(path)))
        except OSError as exc:
            sys.exit(f"cannot read {path}: {exc}")
    return out


def license_name(dist, files) -> str:
    meta = dist.metadata
    expr = (meta.get("License-Expression") or "").strip()
    if expr:
        return expr
    text = (meta.get("License") or "").strip()
    first = text.splitlines()[0].strip() if text else ""
    if first and len(first) <= 60 and first.upper() != "UNKNOWN":
        return first
    classifiers = [c.split(" :: ")[-1] for c in meta.get_all("Classifier") or () if c.startswith("License :: ")]
    if classifiers:
        return ", ".join(classifiers)
    for _, body in files:
        head = body.strip().splitlines()[0].strip() if body.strip() else ""
        if "license" in head.lower() and len(head) <= 60:
            return head
    return "see the text below"


def home_page(dist) -> str:
    meta = dist.metadata
    urls = {}
    for value in meta.get_all("Project-URL") or ():
        label, _, url = value.partition(",")
        urls.setdefault(label.strip().lower(), url.strip())
    for label in ("homepage", "home", "source", "source code", "repository", "github", "code"):
        if urls.get(label):
            return urls[label]
    return (meta.get("Home-page") or "").strip() or next(iter(urls.values()), "")


def copyright_lines(bundled: list[str]) -> list[str]:
    """Copyright / license lines from the head of the bundled sources (for a package without a license file)."""
    found = []
    for src in bundled:
        if not src.endswith(".py"):
            continue
        try:
            head = Path(src).read_text(encoding="utf-8", errors="replace").splitlines()[:40]
        except OSError:
            continue
        for line in head:
            line = line.strip().lstrip("#").strip()
            if re.search(r"copyright|:license:", line, re.I) and line not in found:
                found.append(line)
    return found[:6]


def pyinstaller_terms(dist) -> str:
    """The part of PyInstaller's COPYING.txt about the files every PyInstaller program contains."""
    for f in dist.files or ():
        if f.name.lower().startswith("copying"):
            text = read_text(dist.locate_file(f))
            cut = text.find("The PyInstaller.isolated submodule")
            return clean_text(text[:cut]) if cut > 0 else text
    return "GPL-2.0-or-later WITH Bootloader-exception; run-time hooks: Apache-2.0."


def cpython_license_texts(text: str) -> list[tuple[str, str]]:
    """CPython's LICENSE.txt in parts, so that its Apache License 2.0 (the license of OpenSSL 3, which the
    Windows build appends without a heading) is labelled."""
    m = re.search(r"^[ \t]*Apache License[ \t]*\n.*?^[ \t]*END OF TERMS AND CONDITIONS[ \t]*$", text, re.M | re.S)
    if not m:
        return [("LICENSE.txt of the Python installation", text)]
    parts = [("LICENSE.txt of the Python installation", text[:m.start()].rstrip("\n")),
             ("LICENSE.txt, continued: the license of OpenSSL 3 (libcrypto-3.dll, libssl-3.dll)",
              m.group(0).strip("\n"))]
    rest = text[m.end():].strip("\n")
    return parts + ([("LICENSE.txt, continued", rest)] if rest else [])


class IncorporatedSoftware(HTMLParser):
    """The chapter INCORPORATED of CPython's Doc/html/license.html: ``parts`` = [(id, title, [blocks])],
    a block being a paragraph (wrapped) or a preformatted text (as it is)."""

    def __init__(self):
        super().__init__()
        self.depth = 0                      # <section> depth inside the chapter (0: outside it)
        self.parts: list[tuple[str, str, list[str]]] = []
        self.mode = None                    # "h3", "p" or "pre" while inside one of them
        self.buf: list[str] = []
        self.skip = 0                       # inside the "¶" link of a heading

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "section":
            if self.depth:
                self.depth += 1
                if self.depth == 2:
                    self.parts.append((attrs.get("id") or "", "", []))
            elif attrs.get("id") == INCORPORATED:
                self.depth = 1
        elif self.depth >= 2:
            if tag == "a" and "headerlink" in (attrs.get("class") or ""):
                self.skip += 1
            elif tag in ("h3", "p", "pre") and self.mode is None:
                self.mode, self.buf = tag, []

    def handle_endtag(self, tag):
        if tag == "section":
            self.depth = max(0, self.depth - 1)
        elif self.depth >= 2:
            if tag == "a" and self.skip:
                self.skip -= 1
            elif tag == self.mode:
                text, (ident, title, blocks) = "".join(self.buf), self.parts[-1]
                if tag == "h3":
                    self.parts[-1] = (ident, " ".join(text.split()), blocks)
                elif tag == "p":
                    blocks.append(textwrap.fill(" ".join(text.split()), WIDTH))
                else:
                    blocks.append(clean_text(text))
                self.mode = None

    def handle_data(self, data):
        if self.mode and not self.skip:
            self.buf.append(data)


def cpython_incorporated(python_dll: str) -> list[tuple[str, str]]:
    """(heading, text) of the notices of the software incorporated in Python: the chapter INCORPORATED
    of the base interpreter's license page (without the parts LICENSE.txt already holds), and HACL*."""
    page = Path(sys.base_prefix) / "Doc" / "html" / "license.html"
    if not page.is_file():
        sys.exit(f"{page} is missing: it holds the notices of the software incorporated in Python "
                 "(install Python with its documentation)")
    parser = IncorporatedSoftware()
    parser.feed(page.read_text(encoding="utf-8", errors="replace"))
    parser.close()
    out = [(f"{title} (from the license page of Python's documentation)", "\n\n".join(blocks))
           for ident, title, blocks in parser.parts if ident not in IN_LICENSE_TXT and title and blocks]
    if not out:
        sys.exit(f"{page}: the chapter {INCORPORATED!r} was not found")
    hacl = [m for m in HACL_MODULES if m in sys.builtin_module_names]
    if hacl:
        out.append((f"HACL* (the hash functions of {', '.join(hacl)}, built into {python_dll})",
                    "From the head of its sources in CPython (Modules/_hacl):\n\n" + clean_text(HACL_NOTICE)))
    return out


def section(title: str, lines: list[str], texts: list[tuple[str, str]]) -> list[str]:
    out = [RULE, title, RULE, *lines, ""]
    for name, body in texts:
        if name:
            out += [f"--- {name} ---", ""]
        out += [body, ""]
    return out


def build_notices(build: Path) -> tuple[str, int]:
    dists, python, unknown = classify(load_toc(build))
    if unknown:
        sys.exit("cannot tell which installed package these bundled files come from (rebuild the exe, and "
                 "run this with the build venv's Python):\n  " + "\n  ".join(sorted(set(unknown))[:30]))
    dlls = sorted({Path(d.replace("\\", "/")).name for d in python if d.lower().endswith(".dll")}, key=str.lower)
    if not any(re.fullmatch(r"python3\d*\.dll", d, re.I) for d in dlls):
        sys.exit(f"the build's Python DLL is not under {sys.base_prefix}: run this with the build venv's Python")
    cpython_license = Path(sys.base_prefix) / "LICENSE.txt"
    if not cpython_license.is_file():
        sys.exit(f"{cpython_license} is missing")
    python_dll = next(d for d in dlls if re.fullmatch(r"python3\d*\.dll", d, re.I))

    pyinstaller = dists.pop(PYINSTALLER, None)
    contents, body = [], []

    title = f"Python {platform.python_version()} (CPython)"
    contents.append((title, "PSF-2.0, and others (see its section)"))
    body += section(title, [
        "License: PSF-2.0 (Python Software Foundation License). The LICENSE.txt below also holds the terms",
        "of the libraries of this Windows build (such as bzip2, libffi, Zstandard and OpenSSL 3, whose",
        "license is the Apache License 2.0 in it) and the conditions for the Microsoft C runtime DLLs.",
        "After it come the notices of the software incorporated in Python, from the license page of",
        "Python's documentation (some of those parts are used only on other systems or by Python's own",
        "tests), and the notice of HACL*.",
        "Home page: https://www.python.org/",
        *textwrap.wrap("In the exe: part of the standard library, its extension modules and "
                       + ", ".join(dlls) + ".", WIDTH),
    ], cpython_license_texts(read_text(cpython_license)) + cpython_incorporated(python_dll))

    webview2 = []
    for key in sorted(dists, key=str.lower):
        dist, bundled, names = dists[key]
        files = license_files(dist, bundled)
        inner = sorted(vendored_dists(dist, bundled).values(), key=lambda d: d.metadata["Name"].lower())
        name = f"{dist.metadata['Name']} {dist.version}"
        lic = license_name(dist, files)
        contents.append((name, lic + (", and vendored packages (see its section)" if inner else "")))
        lines = [f"License: {lic}" + ("" if files else " (from the package metadata)")]
        if home_page(dist):
            lines.append(f"Home page: {home_page(dist)}")
        if inner:
            lines += textwrap.wrap("Vendored in it and in the exe too, with their license files below: " + ", ".join(
                f"{d.metadata['Name']} {d.version} ({license_name(d, [])})" for d in inner) + ".", WIDTH)
        texts = files
        if not files:
            found = copyright_lines(bundled)
            lines.append("The installed package carries no license file"
                         + (". Notices in its source code:" if found else "."))
            texts = [("", "\n".join(found))] if found else []
        body += section(name, lines, texts)
        webview2 += [Path(n.replace("\\", "/")).name for n in names if WEBVIEW2_FILE.match(Path(n.replace("\\", "/")).name)]

    if webview2:
        title = "Microsoft Edge WebView2 SDK files (via pywebview)"
        contents.append((title, "BSD-style license of Microsoft"))
        body += section(title, [
            "License: the license of Microsoft's NuGet package Microsoft.Web.WebView2 (below).",
            "Home page: https://developer.microsoft.com/microsoft-edge/webview2/",
            *textwrap.wrap("In the exe: " + ", ".join(sorted(set(webview2), key=str.lower)) + ".", WIDTH),
        ], [("LICENSE.txt of Microsoft.Web.WebView2", clean_text(WEBVIEW2_SDK_LICENSE))])

    if pyinstaller is not None:
        dist = pyinstaller[0]
        title = f"PyInstaller {dist.version} (bootloader and run-time hooks)"
        contents.append((title, "GPL-2.0-or-later WITH Bootloader-exception; Apache-2.0"))
        body += section(title, [
            "FamilyFilm.exe is made with PyInstaller and carries its bootloader and run-time hooks. Their terms",
            "are below; the full text of the Apache License 2.0 appears with other packages in this file.",
            f"Home page: {home_page(dist) or 'https://pyinstaller.org'}",
        ], [("licensing terms from COPYING.txt of PyInstaller", pyinstaller_terms(dist))])

    copyright_line = next((line.strip() for line in read_text(ROOT / "LICENSE").splitlines()
                           if line.strip().lower().startswith("copyright")), "")
    width = max(len(n) for n, _ in contents) + 3
    head = [
        "THIRD-PARTY NOTICES - Family Film (FamilyFilm.exe)",
        "",
        f"Family Film itself: {copyright_line}, MIT License",
        "(the LICENSE file of https://github.com/ALNassrME/FamilyFilm).",
        "",
        "FamilyFilm.exe is a single file made with PyInstaller. Besides Family Film's own code it contains the",
        "third-party software listed below; each part keeps its own license, whose text follows.",
        "This file is generated by tools/make_notices.py from the build and the installed packages.",
        "",
        "Contents",
        "--------",
        *[f"  {n.ljust(width)}{lic}" for n, lic in contents],
        "",
        "Not bundled: ffmpeg, the WebView2 Runtime and Claude Code (see the end of this file).",
        "",
    ]
    tail = section("Not bundled: ffmpeg, the WebView2 Runtime and Claude Code", [NOT_BUNDLED.rstrip()], [])
    return "\n".join(head + body + tail).rstrip() + "\n", len(contents)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Write the third-party license notices of FamilyFilm.exe.")
    ap.add_argument("--build", type=Path, default=BUILD, help="PyInstaller work folder of the last build")
    ap.add_argument("--out", type=Path, default=OUT, help="file to write")
    args = ap.parse_args(argv)
    text, count = build_notices(args.build)
    args.out.write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {args.out} ({count} parts, {len(text.encode('utf-8')) / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
