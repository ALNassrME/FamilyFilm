"""Settings (stored as JSON under %APPDATA%\\FamilyFilm) and tool discovery
(ffmpeg/ffprobe/claude.exe). Contract: docs/DESIGN.md §2.

The API key is never written in plain text: ``api_key_dpapi`` holds it encrypted for this Windows
user (DPAPI, ``winsec.protect``); a plain ``api_key`` of an older version is encrypted on the first
load. An ffmpeg / Claude Code found by itself (not chosen in the settings) is used only when no
other Windows account can change it (``winsec.is_protected``).
"""
from __future__ import annotations

import base64
import binascii
import builtins
import glob
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path

from . import APP_NAME, winsec
from .util import read_json, run_text, sha1_file_id, write_json

log = logging.getLogger("familyfilter.config")

DEFAULTS = {
    "engine": "anthropic",            # "anthropic" | "claude_cli" | "mock"
    "api_key": "",                    # stored locally only; env ANTHROPIC_API_KEY also works
    "model_api": "claude-opus-5-5",
    "model_cli": "opus",
    "effort": "high",
    "cli_path": "",
    "ffmpeg_dir": "",
    "jobs_dir": "",
    "output_dir": "",                 # "" = next to the source movie
    "parallel_requests": 3,
    "target_language": "ar",
    "family_subs": True,
    "review_violence": True,          # also refine violence candidates (costs more)
    "ui_language": "en",              # one of i18n.LANGUAGES (25); also the language of the AI report text
}

_lock = threading.RLock()            # re-entrant: tools() -> find_ffmpeg() -> load() may migrate the key
_tools_cache: dict | None = None
_filters_cache: set | None = None
SECRET_FIELD = "api_key_dpapi"       # the API key, DPAPI-encrypted (base64)
_plain_keys: dict[str, str] = {}     # decrypted SECRET_FIELD values (DPAPI calls cost an RPC)
_untrusted: dict[str, Path | None] = {}   # tool -> folder found but not used (others may change it)
_dpapi_failed = False


# ----------------------------------------------------------------------------- locations

def config_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home() / ".config")
    d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def config_path() -> Path:
    return config_dir() / "settings.json"


def jobs_dir() -> Path:
    custom = get("jobs_dir")
    if custom:
        d = Path(custom)
    else:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
        d = Path(base) / APP_NAME / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def job_dir(movie_path) -> Path:
    d = jobs_dir() / sha1_file_id(movie_path)
    d.mkdir(parents=True, exist_ok=True)
    return d


# ----------------------------------------------------------------------------- settings

def _decrypt_key(blob: str) -> str:
    if blob not in _plain_keys:
        try:
            _plain_keys[blob] = winsec.unprotect(base64.b64decode(blob, validate=True)).decode("utf-8")
        except (OSError, ValueError, binascii.Error) as exc:   # another user's / PC's settings file
            log.warning("the saved API key cannot be decrypted for this Windows user: %r", exc)
            _plain_keys[blob] = ""
    return _plain_keys[blob]


def _seal(clean: dict) -> dict:
    """``clean`` for the file: the API key moved into SECRET_FIELD (DPAPI). Without DPAPI (another
    OS) the key stays as it is."""
    global _dpapi_failed
    key = str(clean.get("api_key") or "")
    if key:
        try:
            blob = base64.b64encode(winsec.protect(key.encode("utf-8"))).decode("ascii")
        except OSError as exc:
            if winsec.IS_WIN and not _dpapi_failed:
                log.warning("DPAPI failed, the API key stays unencrypted: %r", exc)
            _dpapi_failed = True
            return clean
        _plain_keys[blob] = key
        clean["api_key"] = ""
        clean[SECRET_FIELD] = blob
    return clean


def _migrate_plain_key() -> None:
    """Encrypt the plain ``api_key`` of an older version in the settings file (read again under the
    lock, so a concurrent save is never overwritten)."""
    with _lock:
        data = read_json(config_path(), {}) or {}
        if isinstance(data, dict) and data.get("api_key"):
            clean = _seal({k: data.get(k, DEFAULTS[k]) for k in DEFAULTS})
            if SECRET_FIELD in clean:
                write_json(config_path(), clean)


def load() -> dict:
    cfg = dict(DEFAULTS)
    data = read_json(config_path(), {}) or {}
    if isinstance(data, dict):
        cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
        blob = data.get(SECRET_FIELD)
        if cfg.get("api_key"):
            if winsec.IS_WIN and not _dpapi_failed:
                try:
                    _migrate_plain_key()
                except OSError as exc:
                    log.warning("API key not migrated: %r", exc)
        elif isinstance(blob, str) and blob:
            cfg["api_key"] = _decrypt_key(blob)
    return cfg


def save(cfg: dict) -> None:
    global _tools_cache
    with _lock:
        clean = _seal({k: cfg.get(k, DEFAULTS[k]) for k in DEFAULTS})
        write_json(config_path(), clean)
        _tools_cache = None


def get(key: str, default=None):
    return load().get(key, DEFAULTS.get(key, default) if default is None else default)


def set(key: str, value) -> None:  # noqa: A001 - contract name
    cfg = load()
    cfg[key] = value
    save(cfg)


def api_key() -> str:
    return (get("api_key") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()


# ----------------------------------------------------------------------------- tool discovery

def _version_key(path: str) -> tuple:
    nums = re.findall(r"\d+", path)
    return tuple(int(n) for n in nums[-6:])


def app_dir() -> Path:
    """Folder of the program: the folder of FamilyFilm.exe when packaged, else the project root."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def tools_dir() -> Path:
    """Tools the program downloads itself (deps.py): %LOCALAPPDATA%\\FamilyFilm\\tools."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    d = Path(base) / APP_NAME / "tools"
    d.mkdir(parents=True, exist_ok=True)
    return d


def trusted_tool(*paths) -> bool:
    """Every path (a tool's folder and its programs) can be changed only by this Windows user,
    SYSTEM, Administrators or TrustedInstaller: another account cannot plant or swap a program
    that this user then runs (a folder such as C:\\ffmpeg created under C:\\ is writable by all)."""
    return all(winsec.is_protected(p) for p in paths)


def untrusted_tool(name: str) -> Path | None:
    """Folder of ``name`` ("ffmpeg") that the last search found but did not use (not :func:`trusted_tool`);
    the user may choose it in the settings (``ffmpeg_dir``) when it is theirs."""
    return _untrusted.get(name)


def find_ffmpeg() -> tuple[Path | None, Path | None]:
    exe = ".exe" if os.name == "nt" else ""
    custom = get("ffmpeg_dir")
    if custom:                                       # chosen by the user (or set by deps.install): used as it is
        ff, fp = Path(custom) / ("ffmpeg" + exe), Path(custom) / ("ffprobe" + exe)
        if ff.is_file() and fp.is_file():
            _untrusted.pop("ffmpeg", None)
            return ff, fp
    # (folder, check its permissions): a copy next to the program, the copy the program downloaded
    # itself (deps.install("ffmpeg")), PATH, WinGet (this user's profile), Program Files (admins only).
    # No C:\ffmpeg: any account may create C:\<folder> and put programs there.
    candidates = [(app_dir() / "ffmpeg", True), (app_dir() / "ffmpeg" / "bin", True), (tools_dir() / "ffmpeg", False)]
    which = shutil.which("ffmpeg")
    if which:
        candidates.append((Path(which).parent, True))
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        hits = glob.glob(os.path.join(local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "**", "bin",
                                      "ffmpeg" + exe), recursive=True)
        hits.sort(key=_version_key, reverse=True)
        candidates += [(Path(h).parent, False) for h in hits]
        candidates.append((Path(local) / "Microsoft" / "WinGet" / "Links", False))
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidates += [(Path(pf) / "ffmpeg" / "bin", False), (Path(pf) / "bin", False)]
    untrusted = None
    for d, check in candidates:
        ff, fp = d / ("ffmpeg" + exe), d / ("ffprobe" + exe)
        if ff.is_file() and fp.is_file():
            if not check or trusted_tool(d, ff, fp):
                _untrusted.pop("ffmpeg", None)
                return ff, fp
            log.info("ffmpeg in %s is not used: other Windows accounts can change that folder", d)
            untrusted = untrusted or d
    _untrusted["ffmpeg"] = untrusted
    return None, None


def find_claude() -> Path | None:
    custom = get("cli_path")
    if custom and Path(custom).is_file():
        return Path(custom)
    which = shutil.which("claude")
    if which and trusted_tool(Path(which).parent, which):
        return Path(which)
    if which:
        log.info("Claude Code at %s is not used: other Windows accounts can change it", which)
    home = Path.home()
    local = os.environ.get("LOCALAPPDATA", "")
    hits = []
    if local:
        # bundled with the Claude desktop app: Claude-Data\<id>\claude-code\<version>\<hash>\claude.exe
        hits += glob.glob(os.path.join(local, "Claude-Data", "*", "claude-code", "*", "*", "claude.exe"))
        hits += glob.glob(os.path.join(local, "AnthropicClaude", "**", "claude.exe"), recursive=True)
    for p in (home / ".local" / "bin" / "claude.exe", home / ".claude" / "local" / "claude.exe",
              Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd"):
        if p.is_file():
            hits.append(str(p))
    if not hits:
        return None
    hits.sort(key=_version_key, reverse=True)
    return Path(hits[0])


def tools(refresh: bool = False) -> dict:
    """{"ffmpeg": Path|None, "ffprobe": Path|None, "claude": Path|None}"""
    global _tools_cache
    with _lock:
        if _tools_cache is None or refresh:
            ff, fp = find_ffmpeg()
            _tools_cache = {"ffmpeg": ff, "ffprobe": fp, "claude": find_claude()}
        return dict(_tools_cache)


def require_ffmpeg() -> tuple[Path, Path]:
    t = tools()
    if not t["ffmpeg"] or not t["ffprobe"]:
        from .util import FFError
        raise FFError("ffmpeg/ffprobe not found")
    return t["ffmpeg"], t["ffprobe"]


def ffmpeg_has_filter(name: str) -> bool:
    global _filters_cache
    if _filters_cache is None:
        ff = tools()["ffmpeg"]
        names = builtins.set()  # this module defines its own set()
        if ff:
            _rc, out, _err = run_text([ff, "-hide_banner", "-filters"], timeout=30)
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 3 and re.fullmatch(r"[.A-Z|]{2,3}", parts[0]):
                    names.add(parts[1])
        _filters_cache = names
    return name in _filters_cache
