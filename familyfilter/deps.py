"""Requirements of the program (docs/I18N.md §4): ffmpeg, Claude Code (subscription engine) and the
Microsoft Edge WebView2 runtime (the program window). Checks them and installs a missing one by itself.

    status() -> {"ffmpeg":     {"ok", "path", "version", "source", "problem", ...},
                 "claude_cli": {"ok", "path", "version", "logged_in": bool|None, "problem"},
                 "webview2":   {"ok", "version"}}
    install(name, progress) -> dict     name "ffmpeg" | "claude_cli" (runs inside a "deps" job)
    webview2_installed() -> bool ; install_webview2(progress=None) -> bool

ffmpeg comes from gyan.dev (release essentials) or, when that fails, from the latest BtbN build. The
archive is streamed into a temporary folder (cancellable, resumed after a dropped connection), checked
against the published SHA-256, and only ``ffmpeg.exe`` / ``ffprobe.exe`` are extracted into
``%LOCALAPPDATA%\\FamilyFilm\\tools\\ffmpeg`` (``config.tools_dir()``); the setting ``ffmpeg_dir`` then
points there. Temporary files are always removed. Messages: ``tr("deps.*")``.

Programs that run are checked first: the WebView2 bootstrapper and the claude.exe the official installer
leaves must carry a valid Authenticode signature of their publisher (``winsec.signer``), downloads
never follow a redirect from https to http, and the WebView2 download only goes to Microsoft hosts.
PowerShell is started by its full path (a ``powershell.exe`` in the current or program folder never runs).
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import deque
from pathlib import Path

from . import __version__, config, util, winsec
from .i18n import tr

log = logging.getLogger("familyfilter.deps")

FFMPEG_SOURCES = [
    {"name": "gyan.dev",
     "url": "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
     "sha256_url": "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"},
    {"name": "BtbN (GitHub)",
     "url": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
     "sha256_url": "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/checksums.sha256"},
]
CLAUDE_INSTALL_CMD = [winsec.system_program("powershell.exe"),          # full path: never one of the cwd
                      "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                      "-Command", "irm https://claude.ai/install.ps1 | iex"]
WEBVIEW2_BOOTSTRAPPER_URL = "https://go.microsoft.com/fwlink/p/?LinkId=2124703"
WEBVIEW2_HOSTS = ("microsoft.com",)            # the bootstrapper's redirects stay on <...>.microsoft.com
WEBVIEW2_PUBLISHERS = ("Microsoft Corporation",)
CLAUDE_PUBLISHERS = ("Anthropic, PBC",)
WEBVIEW2_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_KEYS = (("HKEY_LOCAL_MACHINE", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
                 ("HKEY_LOCAL_MACHINE", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"),
                 ("HKEY_CURRENT_USER", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_GUID}"))
FFMPEG_FILES = ("ffmpeg.exe", "ffprobe.exe")
USER_AGENT = f"FamilyFilm/{__version__}"
CHUNK = 256 * 1024                  # download / extraction block (tests make it small)
TIMEOUT = 60                        # s per network read
RETRIES = 4                         # resumed attempts after a dropped connection
MAX_MEMBER = 800 * 1024 * 1024      # refuse absurd archive members
CLAUDE_TIMEOUT = 15 * 60            # s for the official installer
WEBVIEW2_TIMEOUT = 15 * 60

_busy: set[str] = set()
_busy_lock = threading.Lock()
_cli_versions: dict[tuple, str] = {}


class DepsError(Exception):
    """A failed check or installation; ``message_ar`` (current language) is what the UI shows."""

    def __init__(self, message_ar: str, detail: str = "", *, fatal: bool = False):
        super().__init__(detail or message_ar)
        self.message_ar = message_ar
        self.detail = detail
        self.fatal = fatal              # another download source would not help


# ----------------------------------------------------------------------------- status

def _version_tuple(text) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", str(text or ""))[:4])


def _ffmpeg_check(path) -> dict:
    """edit.cutter.check_ffmpeg (version, >= 7) of one ffmpeg.exe."""
    from .edit import cutter
    return cutter.check_ffmpeg(path)


def _forget_ffmpeg_version(path) -> None:
    """A new ffmpeg.exe at a known path: drop check_ffmpeg's cached answer for it."""
    try:
        from .edit import cutter
        getattr(cutter, "_FF_VERSIONS", {}).pop(str(path), None)
    except Exception:  # noqa: BLE001 - a cache only
        pass


def _same_dir(a, b) -> bool:
    try:
        return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))
    except (TypeError, ValueError):
        return False


def _ffmpeg_source(ff: Path) -> str:
    d = ff.parent
    if _same_dir(d, config.tools_dir() / "ffmpeg"):
        return "managed"
    if any(_same_dir(d, p) for p in (config.app_dir() / "ffmpeg", config.app_dir() / "ffmpeg" / "bin")):
        return "app"
    custom = str(config.get("ffmpeg_dir") or "").strip()
    if custom and _same_dir(d, custom):
        return "config"
    if "\\microsoft\\winget\\" in os.path.normcase(str(d)).replace("/", "\\") + "\\":
        return "winget"
    return "path"


def ffmpeg_status(refresh: bool = True) -> dict:
    t = config.tools(refresh=refresh)
    ff, fp = t.get("ffmpeg"), t.get("ffprobe")
    if not ff or not fp:
        shared = config.untrusted_tool("ffmpeg")
        return {"ok": False, "path": "", "ffprobe": "", "version": "", "major": None, "source": "none",
                "untrusted": str(shared) if shared else "",
                "problem": tr("deps.ffmpeg_untrusted", path=str(shared)) if shared else tr("deps.ffmpeg_missing")}
    check = _ffmpeg_check(ff)
    return {"ok": bool(check.get("ok")), "path": str(ff), "ffprobe": str(fp), "version": check.get("version") or "",
            "major": check.get("major"), "source": _ffmpeg_source(Path(ff)),
            "problem": "" if check.get("ok") else str(check.get("message_ar") or tr("deps.ffmpeg_missing"))}


def _cli_cmd(path: Path) -> list[str]:
    return [str(path)]


def _parse_login(out: str, err: str):
    """``claude auth status`` -> True / False, None when the answer is not understood."""
    for text in (out.strip(), *reversed(out.splitlines())):
        text = text.strip()
        if not text.startswith("{"):
            continue
        try:
            info = json.loads(text)
        except ValueError:
            continue
        if isinstance(info, dict) and "loggedIn" in info:
            return bool(info["loggedIn"])
    low = f"{out} {err}".lower()
    if "not logged in" in low or "not signed in" in low:
        return False
    if "logged in" in low:
        return True
    return None


def _cli_version(path: Path) -> str:
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(path), None, None)
    if key not in _cli_versions:
        rc, out, err = util.run_text([*_cli_cmd(path), "--version"], timeout=60)
        m = re.search(r"\d+\.\d+(?:\.\d+)*", out or err)
        if rc != 0 and not m:
            raise OSError(f"claude --version: rc={rc} {(err or out)[-300:]}")
        _cli_versions[key] = m.group(0) if m else (out or err).strip()[:40]
    return _cli_versions[key]


def claude_status(refresh: bool = True) -> dict:
    path = config.tools(refresh=refresh).get("claude") or config.find_claude()
    if not path:
        return {"ok": False, "path": "", "version": "", "logged_in": None, "problem": tr("deps.claude_missing")}
    path = Path(path)
    try:
        version = _cli_version(path)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Claude Code does not run: %r", exc)
        return {"ok": False, "path": str(path), "version": "", "logged_in": None,
                "problem": tr("deps.claude_broken")}
    try:
        _rc, out, err = util.run_text([*_cli_cmd(path), "auth", "status"], timeout=60)
        logged_in = _parse_login(out, err)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("claude auth status failed: %r", exc)
        logged_in = None
    return {"ok": True, "path": str(path), "version": version, "logged_in": logged_in,
            "problem": tr("deps.claude_login") if logged_in is False else ""}


def _registry_pv(hive: str, path: str) -> str:
    import winreg
    with winreg.OpenKey(getattr(winreg, hive), path) as key:
        value, _kind = winreg.QueryValueEx(key, "pv")
    return str(value or "").strip()


def webview2_version() -> str:
    """Version of the installed WebView2 runtime ("" when none): the registry value ``pv``."""
    if os.name != "nt":
        return ""
    best = ""
    for hive, path in WEBVIEW2_KEYS:
        try:
            pv = _registry_pv(hive, path)
        except (OSError, ImportError):
            continue
        if any(_version_tuple(pv)) and _version_tuple(pv) > _version_tuple(best):
            best = pv
    return best


def webview2_installed() -> bool:
    return bool(webview2_version())


def webview2_status() -> dict:
    v = webview2_version()
    return {"ok": bool(v), "version": v, "problem": "" if v else tr("deps.webview2_missing")}


def status() -> dict:
    """Every requirement (the Claude Code checks run in parallel with the others: they take a second)."""
    box: dict = {}

    def cli():
        try:
            box["claude_cli"] = claude_status(refresh=False)
        except Exception as exc:  # noqa: BLE001 - a status must always answer
            log.warning("Claude Code status failed: %r", exc)
            box["claude_cli"] = {"ok": False, "path": "", "version": "", "logged_in": None,
                                 "problem": tr("deps.claude_broken")}

    config.tools(refresh=True)
    worker = threading.Thread(target=cli, name="ff-deps-cli", daemon=True)
    worker.start()
    out = {"ffmpeg": ffmpeg_status(refresh=False)}
    worker.join(150)
    out["claude_cli"] = box.get("claude_cli") or {"ok": False, "path": "", "version": "", "logged_in": None,
                                                  "problem": tr("deps.claude_broken")}
    out["webview2"] = webview2_status()
    return out


# ----------------------------------------------------------------------------- downloads

class _Redirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to https (when the request was https) and, with ``hosts``, only to
    those hosts or their sub-domains."""

    def __init__(self, https_only: bool, hosts=None):
        super().__init__()
        self.https_only, self.hosts = https_only, tuple(hosts) if hosts else None

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlsplit(newurl)
        host = (parts.hostname or "").lower()
        if (self.https_only and parts.scheme != "https") or (
                self.hosts and not any(host == h or host.endswith("." + h) for h in self.hosts)):
            raise urllib.error.HTTPError(newurl, code, f"redirect refused: {newurl[:200]}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _opener(url: str, hosts=None):
    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):                               # never via a proxy
        return urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects(False))
    return urllib.request.build_opener(_Redirects(parts.scheme == "https", hosts))


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f}"


def _sleep(progress, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        progress.check_cancel()
        time.sleep(0.1)


def _fetch_text(url: str, limit: int = 1 << 20) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with _opener(url).open(req, timeout=TIMEOUT) as resp:
            return resp.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        exc.close()                                       # its body is not needed
        raise


def parse_sha256(text: str, filename: str) -> str:
    """The SHA-256 of ``filename`` in a checksum file (``<hash>`` alone or ``<hash>  <name>`` lines)."""
    entries = []
    for line in str(text or "").splitlines():
        m = re.match(r"\s*([0-9a-fA-F]{64})(?:\s+\*?(.*))?$", line)
        if m:
            entries.append((m.group(1).lower(), (m.group(2) or "").strip()))
    for digest, name in entries:
        if name and name.replace("\\", "/").rsplit("/", 1)[-1] == filename:
            return digest
    if len(entries) == 1:
        return entries[0][0]
    raise DepsError(tr("deps.checksum_unavailable"), f"no SHA-256 for {filename} in {len(entries)} entries")


def download(url: str, dest: Path, progress=None, *, lo: float = 0.0, hi: float = 1.0, label: str = "",
             hosts=None) -> int:
    """Stream ``url`` into ``dest`` (progress ``lo``..``hi``, cancellable). A dropped connection is resumed
    where it stopped (HTTP Range, If-Range) up to RETRIES times. Returns the number of bytes.
    ``hosts``: the only hosts a redirect may lead to (see :class:`_Redirects`)."""
    progress = progress or util.NullProgress()
    dest = Path(dest)
    have, total, validator, attempt, last = 0, None, None, 0, 0.0
    while True:
        progress.check_cancel()
        headers = {"User-Agent": USER_AGENT}
        if have:
            headers["Range"] = f"bytes={have}-"
            if validator:
                headers["If-Range"] = validator
        try:
            with _opener(url, hosts).open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as resp:
                if have and resp.status != 206:              # the server sent everything again
                    have = 0
                if not have:
                    size = resp.headers.get("Content-Length")
                    total = int(size) if size and size.isdigit() and int(size) > 0 else None
                    validator = resp.headers.get("ETag") or resp.headers.get("Last-Modified")
                with open(dest, "ab" if have else "wb") as f:
                    while True:
                        progress.check_cancel()
                        block = resp.read(CHUNK)
                        if not block:
                            break
                        f.write(block)
                        have += len(block)
                        now = time.time()
                        if now - last >= 0.2 or (total and have >= total):
                            last = now
                            frac = lo + (hi - lo) * (min(1.0, have / total) if total else 0.0)
                            msg = (tr("deps.downloading", what=label, done=_mb(have), total=_mb(total)) if total
                                   else tr("deps.downloading_unknown", what=label, done=_mb(have)))
                            progress.set(fraction=frac, message_ar=msg)
            if total is not None and have < total:
                raise http.client.IncompleteRead(b"", total - have)
            return have
        except urllib.error.HTTPError as exc:                 # 404 / 500: this source does not work now
            exc.close()
            raise
        except (OSError, http.client.HTTPException) as exc:   # URLError, reset, timeout, incomplete
            attempt += 1
            if attempt > RETRIES:
                raise
            progress.log(f"download interrupted at {have} bytes ({type(exc).__name__}: {exc}); resuming")
            _sleep(progress, min(5.0, 0.5 * attempt))


def sha256_file(path: Path, progress=None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(max(CHUNK, 1 << 20)), b""):
            if progress is not None:
                progress.check_cancel()
            h.update(block)
    return h.hexdigest()


def _extract_ffmpeg(zip_path: Path, out_dir: Path, progress) -> None:
    """Only bin/ffmpeg.exe and bin/ffprobe.exe of the archive, written under fixed names."""
    try:
        with zipfile.ZipFile(zip_path) as z:
            members: dict[str, tuple[zipfile.ZipInfo, bool]] = {}
            for info in z.infolist():
                parts = info.filename.replace("\\", "/").lower().split("/")
                if info.is_dir() or parts[-1] not in FFMPEG_FILES:
                    continue
                in_bin = "bin" in parts[:-1]                   # prefer <root>/bin/ffmpeg.exe
                if parts[-1] not in members or (in_bin and not members[parts[-1]][1]):
                    members[parts[-1]] = (info, in_bin)
            missing = [n for n in FFMPEG_FILES if n not in members]
            if missing:
                raise DepsError(tr("deps.archive_incomplete"), f"missing in the archive: {missing}")
            out_dir.mkdir(parents=True, exist_ok=True)
            for base, (info, _in_bin) in members.items():
                if info.file_size > MAX_MEMBER:
                    raise DepsError(tr("deps.bad_archive"), f"{info.filename}: {info.file_size} bytes")
                with z.open(info) as src, open(out_dir / base, "wb") as dst:
                    for block in iter(lambda: src.read(CHUNK), b""):
                        progress.check_cancel()
                        dst.write(block)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError) as exc:
        raise DepsError(tr("deps.bad_archive"), f"{type(exc).__name__}: {exc}") from None


def _put_in_place(staged: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name in FFMPEG_FILES:
        try:
            os.replace(staged / name, target / name)
        except PermissionError as exc:
            raise DepsError(tr("deps.ffmpeg_in_use"), f"{exc}", fatal=True) from None
        _forget_ffmpeg_version(target / name)


def _clean_stale_downloads(max_age: float = 6 * 3600) -> None:
    """Temporary folders of an earlier run that was killed during a download."""
    for d in config.tools_dir().glob(".download-*"):
        try:
            if d.is_dir() and time.time() - d.stat().st_mtime > max_age:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def _claim(name: str) -> None:
    with _busy_lock:
        if name in _busy:
            raise DepsError(tr("deps.busy"))
        _busy.add(name)


def _release(name: str) -> None:
    with _busy_lock:
        _busy.discard(name)


def install_ffmpeg(progress=None, sources=None) -> dict:
    """Download, verify and set up ffmpeg/ffprobe (first source that works); saves ``ffmpeg_dir``."""
    progress = progress or util.NullProgress()
    sources = list(FFMPEG_SOURCES if sources is None else sources)
    target = config.tools_dir() / "ffmpeg"
    problems: list[str] = []
    _claim("ffmpeg")
    try:
        _clean_stale_downloads()
        for i, src in enumerate(sources):
            progress.check_cancel()
            work = Path(tempfile.mkdtemp(prefix=".download-", dir=str(config.tools_dir())))
            try:
                progress.set(stage="download", fraction=0.0,
                             message_ar=tr("deps.ffmpeg_fallback" if i else "deps.ffmpeg_connecting",
                                           source=src["name"]))
                zip_name = urllib.parse.urlsplit(src["url"]).path.rsplit("/", 1)[-1] or "ffmpeg.zip"
                expected = parse_sha256(_fetch_text(src["sha256_url"]), zip_name)
                archive = work / zip_name
                size = download(src["url"], archive, progress, lo=0.0, hi=0.85, label="ffmpeg")
                progress.set(stage="verify", fraction=0.87, message_ar=tr("deps.verifying"))
                actual = sha256_file(archive, progress)
                if actual != expected:
                    raise DepsError(tr("deps.checksum_mismatch"), f"sha256 {actual} != {expected} ({size} bytes)")
                progress.set(stage="extract", fraction=0.92, message_ar=tr("deps.extracting"))
                _extract_ffmpeg(archive, work / "out", progress)
                progress.check_cancel()
                _put_in_place(work / "out", target)
            except util.Cancelled:
                raise
            except (DepsError, OSError, http.client.HTTPException, ValueError) as exc:
                if getattr(exc, "fatal", False):
                    raise
                msg = getattr(exc, "message_ar", "") or f"{type(exc).__name__}: {exc}"
                problems.append(f"{src['name']}: {msg} {getattr(exc, 'detail', '')}".strip())
                progress.log(f"ffmpeg from {src['name']} failed: {type(exc).__name__}: {exc}")
                continue
            finally:
                shutil.rmtree(work, ignore_errors=True)
            config.set("ffmpeg_dir", str(target))
            config.tools(refresh=True)
            st = ffmpeg_status(refresh=False)
            progress.log(f"ffmpeg {st.get('version')} installed from {src['name']} into {target}")
            progress.set(stage="done", fraction=1.0,
                         message_ar=tr("deps.ffmpeg_ready", version=st.get("version") or ""))
            return {"ok": True, "name": "ffmpeg", "from": src["name"], "path": st.get("path") or str(target),
                    "version": st.get("version") or "", "status": st}
        raise DepsError(tr("deps.ffmpeg_failed"), "\n".join(problems))
    finally:
        _release("ffmpeg")


# ----------------------------------------------------------------------------- Claude Code

def _signed(path, publishers) -> bool:
    """May this downloaded / installed program run? A valid Authenticode signature (whole chain,
    revocation checked) by one of ``publishers``."""
    who = winsec.signer(path, online=True)
    if who not in publishers:
        log.warning("refusing %s: signer %r is not one of %s", path, who, list(publishers))
        return False
    return True


def _run_hidden(cmd, progress, timeout: float, lines: deque | None = None) -> int:
    """Run ``cmd`` without a window, logging its output; cancellable (the process is ended)."""
    proc = util.popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    tail = lines if lines is not None else deque(maxlen=60)

    def reader():
        for raw in iter(proc.stdout.readline, b""):
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                tail.append(text)
                progress.log(text[-300:])

    t = threading.Thread(target=reader, name="ff-deps-out", daemon=True)
    t.start()
    end = time.time() + timeout
    try:
        while proc.poll() is None:
            if progress.cancelled or time.time() > end:
                proc.kill()
                proc.wait(10)
                progress.check_cancel()
                raise subprocess.TimeoutExpired(cmd, timeout)
            time.sleep(0.2)
    finally:
        t.join(5)
        if proc.stdout:
            proc.stdout.close()
    return proc.returncode


def install_claude_cli(progress=None) -> dict:
    """The official Claude Code installer (hidden PowerShell); then ``cli_path`` is saved."""
    progress = progress or util.NullProgress()
    _claim("claude_cli")
    try:
        progress.set(stage="install", fraction=0.05, message_ar=tr("deps.claude_installing"))
        tail: deque = deque(maxlen=60)
        try:
            rc = _run_hidden(CLAUDE_INSTALL_CMD, progress, CLAUDE_TIMEOUT, tail)
        except (OSError, subprocess.SubprocessError) as exc:
            raise DepsError(tr("deps.claude_install_failed"), f"{type(exc).__name__}: {exc}") from None
        progress.check_cancel()
        config.tools(refresh=True)
        found = config.find_claude()
        default = Path.home() / ".local" / "bin" / "claude.exe"
        if not found and default.is_file():
            found = default
        if not found:
            raise DepsError(tr("deps.claude_install_failed"), f"rc={rc}\n" + "\n".join(tail))
        if Path(found).suffix.lower() == ".exe" and not _signed(found, CLAUDE_PUBLISHERS):
            raise DepsError(tr("deps.not_signed", publisher=CLAUDE_PUBLISHERS[0]), f"{found}: no valid signature",
                            fatal=True)
        config.set("cli_path", str(found))
        config.tools(refresh=True)
        st = claude_status(refresh=False)
        progress.set(stage="done", fraction=1.0, message_ar=tr("deps.claude_ready", version=st.get("version") or ""))
        return {"ok": True, "name": "claude_cli", "path": str(found), "version": st.get("version") or "",
                "status": st}
    finally:
        _release("claude_cli")


def install(name: str, progress=None) -> dict:
    """Install the requirement ``name`` ("ffmpeg" | "claude_cli"); the job's result."""
    if name == "ffmpeg":
        return install_ffmpeg(progress)
    if name == "claude_cli":
        return install_claude_cli(progress)
    raise DepsError(tr("deps.unknown", name=str(name)))


# ----------------------------------------------------------------------------- WebView2

def install_webview2(progress=None) -> bool:
    """Download Microsoft's Evergreen bootstrapper, run it ``/silent /install`` and wait.
    True when the runtime is installed afterwards. Never raises (the window cannot open without it)."""
    progress = progress or util.NullProgress()
    work = Path(tempfile.mkdtemp(prefix="ff-webview2-"))
    try:
        setup = work / "MicrosoftEdgeWebview2Setup.exe"
        progress.set(stage="download", fraction=0.0, message_ar=tr("deps.webview2_downloading"))
        download(WEBVIEW2_BOOTSTRAPPER_URL, setup, progress, lo=0.0, hi=0.3, label="WebView2",
                 hosts=WEBVIEW2_HOSTS)
        with open(setup, "rb") as f:
            if f.read(2) != b"MZ":
                raise DepsError(tr("deps.bad_archive"), "the bootstrapper is not a program")
        if not _signed(setup, WEBVIEW2_PUBLISHERS):
            raise DepsError(tr("deps.not_signed", publisher=WEBVIEW2_PUBLISHERS[0]),
                            "the bootstrapper has no valid Microsoft signature")
        progress.set(stage="install", fraction=0.35, message_ar=tr("deps.webview2_installing"))
        rc = _run_hidden([str(setup), "/silent", "/install"], progress, WEBVIEW2_TIMEOUT)
        ok = webview2_installed()
        log.info("WebView2 bootstrapper rc=%s installed=%s", rc, ok)
        return ok
    except util.Cancelled:
        return False
    except Exception as exc:  # noqa: BLE001 - reported by the caller as "could not install"
        log.warning("WebView2 install failed: %r", exc)
        return False
    finally:
        shutil.rmtree(work, ignore_errors=True)


__all__ = ["DepsError", "FFMPEG_SOURCES", "status", "ffmpeg_status", "claude_status", "webview2_status",
           "webview2_version", "webview2_installed", "install", "install_ffmpeg", "install_claude_cli",
           "install_webview2", "download", "parse_sha256", "sha256_file"]
