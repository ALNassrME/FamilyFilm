"""Local HTTP server of the program window (docs/DESIGN.md §9, docs/I18N.md).

``ThreadingHTTPServer`` bound to 127.0.0.1 (the program window asks for port 8766; the next free one
when busy). It serves the single page in ``static/`` and this JSON API:

====== ============================ ===========================================================
GET    /api/ping                    ``{app, version, desktop, auth[, pid]}`` (public; ``auth``: the
                                    request carries this run's token)
GET    /api/settings                settings without the API key (masked) + tool status
POST   /api/settings                partial update (validated) -> same as GET
POST   /api/engine/check            ``{ok, message_ar}`` of the selected engine
POST   /api/engine/login            opens the Claude Code login console
POST   /api/browse                  ``{mode: movie|srt|folder|exe, initial}`` -> ``{path}`` (native dialog
                                    of the program window)
POST   /api/probe                   ``{path}`` -> probe, job id, cached report, sidecars, subtitle sources ...
POST   /api/output-name             ``{path, output_dir}`` -> the name the new copy will get
POST   /api/subs/external           ``{movie, path}`` -> a user-picked subtitle file as a source
POST   /api/review/start            ``{path, retry_refused?, fresh?}`` -> ``{job_id}``
GET    /api/job/<id>                progress dict of a job
POST   /api/job/<id>/cancel         cancel a job
GET    /api/jobs                    the job registry
GET    /api/report?path=|job=       report.json + labels
GET    /api/report/html?job=|path=  printable report (thumbnails through /api/file)
GET    /api/file?job=&rel=          one file of a job folder (strict path checks)
POST   /api/edit/start              edit options (app.normalize_edit_options) -> ``{job_id}``
POST   /api/open-folder             ``{path}`` -> Explorer with the file selected
GET    /api/languages               ``{languages: i18n.language_list(), current, default, targets}``
                                     (the 25 interface languages; targets = translation dropdown)
GET    /api/deps                    ``deps.status()`` (+ ``ok``): ffmpeg, claude_cli, webview2
POST   /api/deps/install            ``{name: ffmpeg|claude_cli}`` -> ``{ok, job_id}`` (a "deps" job)
GET    /i18n/<code>.json            catalog of a language (public, no-cache); /i18n/languages.json
====== ============================ ===========================================================

Protection against other web pages (the server only listens on 127.0.0.1, but a browser may be
tricked into calling it): the ``Host`` must be ``127.0.0.1:<port>`` / ``localhost:<port>`` (DNS
rebinding), an ``Origin`` header must be ours, ``Sec-Fetch-Site: cross-site/same-site`` is refused
for the API, and every POST needs ``Content-Type: application/json`` plus the header
``X-Requested-With: FamilyFilter`` (a cross-site page cannot send them without a CORS preflight,
which this server never grants).

Protection against other local users and programs (127.0.0.1 is shared by every Windows session):
every ``/api/`` request except ``GET /api/ping`` needs the random per-run token :data:`TOKEN`
(``secrets.token_urlsafe``). The program window opens the page as ``/?t=<token>``; ``app.js`` keeps
it for that page only (``sessionStorage``) and sends it as the header ``X-FF-Token``; images and
pages the window loads by itself (``<img src>``, the printable report) carry it as the query
parameter ``t`` (GET/HEAD only). The program window records ``{app, pid, version}`` (neither the port
nor the token) in ``%APPDATA%\\FamilyFilm\\instance.json``, so a second start of the same user finds the
open window by its pid (desktop.py). The token is never written into a file of the work folder (the
printable report gets it only in the HTTP answer).
"""
from __future__ import annotations

import hmac
import http.server
import importlib.util
import json
import logging
import os
import re
import secrets
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

from .. import APP_NAME, DEVELOPER, REPO_URL, SUPPORT_URL, __version__, app, config, util, winsec
from .. import i18n
from ..i18n import tr
from ..i18n_lazy import Texts

log = logging.getLogger("familyfilter.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"
# Set by the desktop program (familyfilter/desktop.py): a callable (mode, initial, title, types) -> path
# that shows the program window's native dialog, and a flag the UI can read from /api/ping.
DIALOG_PROVIDER = None
DESKTOP = False
PORT_TRIES = 20
MAX_BODY = 4 * 1024 * 1024
CSRF_HEADER = "X-Requested-With"
CSRF_VALUE = "FamilyFilter"
# The per-run API token: other programs and Windows users on the computer cannot use the API without it.
# Every server of this process uses it unless make_server() gets another one.
TOKEN = secrets.token_urlsafe(32)
TOKEN_HEADER = "X-FF-Token"
TOKEN_PARAM = "t"
INSTANCE_FILE = "instance.json"
AR_TOKEN = "srv.token_invalid"           # catalog key of the "wrong / expired token" answer

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8", ".svg": "image/svg+xml", ".ico": "image/x-icon",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif",
    ".srt": "text/plain; charset=utf-8", ".ass": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8",
    ".log": "text/plain; charset=utf-8",
}
JOB_FILE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".html", ".json", ".srt", ".ass", ".txt", ".log"}
CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")

MODELS = [
    {"id": "opus", "api": "claude-opus-5-5", "cli": "opus", "label_ar": "srv.model_opus"},
    {"id": "sonnet", "api": "claude-sonnet-5-5", "cli": "sonnet", "label_ar": "srv.model_sonnet"},
]
ENGINE_LABELS = Texts({"anthropic": "srv.engine_anthropic", "claude_cli": "srv.engine_cli",
                       "mock": "srv.engine_mock"})

_engine_status: dict[str, dict] = {}
_engine_lock = threading.Lock()


# ----------------------------------------------------------------------------- settings

DEPS_INSTALLABLE = ("ffmpeg", "claude_cli")


def _deps():
    """familyfilter.deps (imported when first needed: the server also runs without it)."""
    try:
        from .. import deps
    except ImportError as exc:
        raise app.AppError(tr("srv.deps_unavailable"), 503, f"{type(exc).__name__}: {exc}") from None
    return deps


def _model_id(cfg: dict) -> str:
    m = str(cfg.get("model_api") or "").lower()
    for entry in MODELS:
        if m == entry["api"] or m.startswith(f"claude-{entry['id']}"):
            return entry["id"]
    return "custom"


def _models() -> list[dict]:
    """MODELS for the UI: ``label_ar`` (a catalog key in MODELS) in the current language."""
    return [{**m, "label_ar": tr(m["label_ar"])} for m in MODELS]


def _lang_names() -> dict:
    return app.lang_names()


def _sdk_info() -> dict:
    found = importlib.util.find_spec("anthropic") is not None
    version = ""
    if found:
        try:
            from importlib.metadata import version as _v
            version = _v("anthropic")
        except Exception:  # noqa: BLE001
            version = ""
    return {"anthropic": found, "version": version}


_HTTPS_LINK = re.compile(r"https://[A-Za-z0-9.-]+(?:/[^\s\"'<>]*)?")


def public_link(url) -> str:
    """``url`` when it is a plain https:// link (the support / project page buttons), else ""."""
    u = str(url or "").strip()
    return u if len(u) <= 300 and _HTTPS_LINK.fullmatch(u) else ""


def settings_payload() -> dict:
    """The settings for the UI: never the API key itself (``api_key`` is always "")."""
    from ..ai import engine as eng
    cfg = config.load()
    key = str(cfg.get("api_key") or "")
    s = {k: v for k, v in cfg.items() if k != "api_key"}
    s.update(api_key="", api_key_masked=app.mask_key(key), api_key_set=bool(key.strip()),
             api_key_env=bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()), model=_model_id(cfg))
    t = config.tools()
    cli_cmd = None
    try:
        cli_cmd = eng.ClaudeCliEngine(cfg).cli_command()
    except Exception:  # noqa: BLE001
        cli_cmd = None
    tools = {"ffmpeg": str(t["ffmpeg"]) if t.get("ffmpeg") else None,
             "ffprobe": str(t["ffprobe"]) if t.get("ffprobe") else None,
             "ffmpeg_version": app.ffmpeg_version(t.get("ffmpeg")),
             "claude": cli_cmd[-1] if cli_cmd else None}
    with _engine_lock:
        status = dict(_engine_status.get(str(cfg.get("engine")), {})) or None
    return app.json_safe({
        "ok": True, "settings": s, "tools": tools, "sdk": _sdk_info(), "models": _models(),
        "engines": ENGINE_LABELS.to_dict(), "languages": app.languages(), "lang_names": _lang_names(),
        "engine_status": status, "version": __version__, "developer": DEVELOPER,
        "ui_language": i18n.language(), "support_url": public_link(SUPPORT_URL), "repo_url": public_link(REPO_URL),
        "rtl": i18n.is_rtl(), "config_dir": str(config.config_dir()),
    })


def _folder_setting(value, *, what: str, private: bool = False) -> str:
    """A folder setting: absolute and existing; ``private`` (the work files folder): no other Windows
    account may change files in it (it holds the reports, subtitles and cut lists the program acts on)."""
    s = app.clean_path(value)
    if not s:
        return ""
    p = Path(s)
    if not p.is_absolute():
        raise app.AppError(tr("srv.folder_full_path", what=what))
    if not p.is_dir():
        raise app.AppError(tr("srv.folder_not_found", path=p))
    if private and not config.trusted_tool(p):
        raise app.AppError(tr("srv.folder_shared", path=p))
    return str(p)


def update_settings(body: dict) -> dict:
    """Validate and save a partial settings update; returns :func:`settings_payload`."""
    from ..ai import engine as eng
    if not isinstance(body, dict):
        raise app.AppError(tr("srv.bad_request"))
    cfg = config.load()
    for key, value in body.items():
        if key == "engine":
            v = str(value or "").strip()
            if v not in eng.ENGINES:
                raise app.AppError(tr("srv.unknown_engine"))
            cfg["engine"] = v
        elif key == "api_key":
            v = str(value or "").strip()
            if v and (v == app.mask_key(cfg.get("api_key")) or "…" in v):
                continue                                   # the masked value came back unchanged
            if len(v) > 400 or any(ch.isspace() for ch in v):
                raise app.AppError(tr("srv.bad_api_key"))
            cfg["api_key"] = v
        elif key == "model":
            entry = next((m for m in MODELS if m["id"] == value), None)
            if entry is None:
                raise app.AppError(tr("srv.unknown_model"))
            cfg["model_api"], cfg["model_cli"] = entry["api"], entry["cli"]
        elif key in ("model_api", "model_cli"):
            v = str(value or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-_\[\]]{0,80}", v):
                raise app.AppError(tr("srv.bad_model_name"))
            cfg[key] = v
        elif key == "effort":
            if value not in eng.EFFORTS:
                raise app.AppError(tr("srv.bad_effort"))
            cfg["effort"] = value
        elif key == "cli_path":
            s = app.clean_path(value)
            if s:
                p = Path(s)
                if p.is_dir():
                    for name in ("claude.exe", "claude.cmd", "claude"):
                        if (p / name).is_file():
                            p = p / name
                            break
                if not p.is_file():
                    raise app.AppError(tr("srv.cli_not_found", path=s))
                s = str(p)
            cfg["cli_path"] = s
        elif key == "ffmpeg_dir":
            s = app.clean_path(value)
            if s:
                p = Path(s)
                if p.is_file():
                    p = p.parent
                exe = ".exe" if os.name == "nt" else ""
                if not ((p / f"ffmpeg{exe}").is_file() and (p / f"ffprobe{exe}").is_file()):
                    if (p / "bin" / f"ffmpeg{exe}").is_file() and (p / "bin" / f"ffprobe{exe}").is_file():
                        p = p / "bin"
                    else:
                        raise app.AppError(tr("srv.ffmpeg_not_in_folder", path=s))
                s = str(p)
            cfg["ffmpeg_dir"] = s
        elif key == "output_dir":
            cfg["output_dir"] = _folder_setting(value, what=tr("srv.what_save_folder"))
        elif key == "jobs_dir":
            cfg["jobs_dir"] = _folder_setting(value, what=tr("srv.what_work_folder"), private=True)
        elif key == "parallel_requests":
            try:
                n = int(value)
            except (TypeError, ValueError):
                raise app.AppError(tr("srv.parallel_not_number")) from None
            if not 1 <= n <= 8:
                raise app.AppError(tr("srv.parallel_range"))
            cfg["parallel_requests"] = n
        elif key == "ui_language":
            v = str(value or "").strip()
            code = i18n.normalize(v)
            base = v.lower().replace("_", "-").split("-")[0]
            if not v or len(v) > 20 or (code == i18n.DEFAULT and base not in ("en", "eng")):
                raise app.AppError(tr("srv.bad_ui_language"))
            cfg["ui_language"] = code
        elif key == "target_language":
            v = str(value or "").strip()
            if len(v) > 60:
                raise app.AppError(tr("srv.lang_name_too_long"))
            cfg["target_language"] = v or "ar"
        elif key in ("family_subs", "review_violence"):
            cfg[key] = bool(value)
        elif key in ("ok",):
            continue
        # unknown keys are ignored (the UI may send extra display fields)
    config.save(cfg)
    config.tools(refresh=True)
    with _engine_lock:
        _engine_status.clear()
    return settings_payload()


def check_engine(body: dict | None) -> dict:
    """Run ``Engine.check()`` for the saved settings (``body.engine`` may override the engine)."""
    from ..ai import engine as eng
    cfg = config.load()
    kind = (body or {}).get("engine") or cfg.get("engine")
    if kind not in eng.ENGINES:
        raise app.AppError(tr("srv.unknown_engine"))
    cfg["engine"] = kind
    if kind == "anthropic":
        e = eng.AnthropicEngine(cfg, timeout=40.0)
    else:
        e = eng.make_engine(cfg)
    try:
        ok, msg = e.check()
    except Exception as exc:  # noqa: BLE001 - check() should never raise; be safe anyway
        ok, msg = False, app.error_message_ar(exc)
    status = {"ok": bool(ok), "message_ar": msg, "engine": kind, "engine_label": ENGINE_LABELS.get(kind, kind),
              "model": getattr(e, "model", ""), "checked_at": time.time()}
    if kind == "claude_cli":
        cmd = e.cli_command()
        status["cli"] = cmd[-1] if cmd else None
        status["auth"] = getattr(e, "status", None)
    with _engine_lock:
        _engine_status[kind] = status
    return app.json_safe({"ok": True, **{k: v for k, v in status.items() if k != "ok"}, "engine_ok": bool(ok),
                          "status": status})


CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)


def login_console_command(cli: list[str]):
    """The command that runs ``<cli> auth login`` in a console window of its own.

    No ``cmd /c start`` and no cmd.exe parsing of the path: an ``&`` (or ``^ ( ) %``) in the user
    name or the folder must not split the command. An .exe (or ``python script.py``)
    is started directly from an argument list. A .cmd/.bat CLI (npm's ``claude.cmd``) can only run
    through cmd.exe, which CreateProcess starts itself: the command line is then a string with the
    path in double quotes, where cmd keeps every special character as text (a Windows path cannot
    contain a double quote)."""
    cli = [str(c) for c in cli]
    args = [*cli, "auth", "login"]
    if os.name == "nt" and Path(cli[0]).suffix.lower() in (".cmd", ".bat"):
        return f'"{cli[0]}" ' + subprocess.list2cmdline(args[1:])
    return args


def _popen_console(cmd) -> None:
    """Start ``cmd`` in a new console window (Windows) - the tests replace this function.
    The child keeps the new console's own input/output (no handle redirection)."""
    kw = {"close_fds": True}
    if os.name == "nt":
        kw["creationflags"] = CREATE_NEW_CONSOLE
    subprocess.Popen(cmd, **kw)  # noqa: S603 - a list (or a quoted .cmd command line), never shell=True


def open_login_console() -> dict:
    from ..ai import engine as eng
    e = eng.ClaudeCliEngine(config.load())
    cli = e.cli_command()
    if not cli:
        raise app.AppError(eng.AR["cli_missing"], 400)
    try:
        _popen_console(login_console_command(cli))
    except OSError as exc:
        raise app.AppError(tr("srv.login_window_failed"), 500, str(exc)) from exc
    return {"ok": True, "message_ar": tr("srv.login_window_opened")}


# ----------------------------------------------------------------------------- native dialogs

class _DialogTexts(dict):
    """mode -> (title, [[file type name, patterns]]) with the catalog keys translated when read."""

    def __getitem__(self, mode):
        title, types = dict.__getitem__(self, mode)
        return tr(title), [[tr(name), pattern] for name, pattern in types]

    def items(self):
        return [(k, self[k]) for k in self]

    def values(self):
        return [self[k] for k in self]


_DIALOG_TEXT = _DialogTexts({
    "movie": ("srv.dlg_movie", [["srv.dlg_video_files", "*.mkv *.mp4 *.m2ts *.ts *.avi *.mov"], ["srv.dlg_all_files", "*.*"]]),
    "srt": ("srv.dlg_srt", [["srv.dlg_sub_files", "*.srt *.ass *.ssa *.vtt"], ["srv.dlg_all_files", "*.*"]]),
    "exe": ("srv.dlg_exe", [["srv.dlg_programs", "*.exe *.cmd"], ["srv.dlg_all_files", "*.*"]]),
    "folder": ("srv.dlg_folder", []),
})

def browse(body: dict) -> dict:
    """Native open-file / folder dialog of the program window (``DIALOG_PROVIDER``, set by desktop.py).
    Without a program window there is no dialog: the user types the path."""
    mode = str((body or {}).get("mode") or "movie")
    if mode not in _DIALOG_TEXT:
        raise app.AppError(tr("srv.bad_dialog"))
    initial = app.clean_path((body or {}).get("initial") or "")
    title, types = _DIALOG_TEXT[mode]
    provider = DIALOG_PROVIDER
    if provider is None:
        raise app.AppError(tr("srv.dialog_failed"), 500, "no program window")
    try:
        path = provider(mode, initial, title, types) or ""
    except Exception as exc:  # noqa: BLE001 - shown to the user in Arabic
        raise app.AppError(tr("srv.dialog_failed"), 500, repr(exc)) from exc
    return {"ok": True, "path": path, "cancelled": not path}


# ----------------------------------------------------------------------------- Explorer

def reveal(path_text) -> dict:
    """Show a file selected in Explorer (or open a folder)."""
    s = app.clean_path(path_text)
    p = Path(s) if s else None
    if not p or not p.is_absolute() or not p.exists():
        raise app.AppError(tr("srv.path_not_found"), 404)
    if os.name != "nt":
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        util.popen([opener, str(p if p.is_dir() else p.parent)], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
        return {"ok": True}
    if p.is_dir():
        os.startfile(str(p))  # noqa: S606 - opens Explorer on a local folder
        return {"ok": True}
    if not _select_in_explorer(p):
        util.popen([winsec.system_program("explorer.exe"), "/select,", os.path.normpath(str(p))],
                   stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)
    return {"ok": True}


def _select_in_explorer(p: Path) -> bool:
    """SHOpenFolderAndSelectItems: no command-line parsing (commas, quotes, Arabic are safe)."""
    try:
        import ctypes
        from ctypes import wintypes
        shell32, ole32 = ctypes.windll.shell32, ctypes.windll.ole32
        hr_init = ole32.CoInitialize(None)
        try:
            shell32.ILCreateFromPathW.restype = ctypes.c_void_p
            shell32.ILCreateFromPathW.argtypes = [wintypes.LPCWSTR]
            shell32.SHOpenFolderAndSelectItems.argtypes = [ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p,
                                                           wintypes.DWORD]
            shell32.ILFree.argtypes = [ctypes.c_void_p]
            pidl = shell32.ILCreateFromPathW(os.path.normpath(str(p)))
            if not pidl:
                return False
            try:
                return shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0) == 0
            finally:
                shell32.ILFree(pidl)
        finally:
            if hr_init in (0, 1):
                ole32.CoUninitialize()
    except Exception as exc:  # noqa: BLE001
        log.warning("SHOpenFolderAndSelectItems failed: %r", exc)
        return False


# ----------------------------------------------------------------------------- HTTP handler

def _q(query: dict, name: str) -> str:
    v = query.get(name)
    return v[0] if v else ""


class Handler(http.server.BaseHTTPRequestHandler):
    """Routes the JSON API and static files (see the module docstring)."""

    server_version = f"FamilyFilm/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- plumbing
    def log_message(self, fmt, *args):  # noqa: D401 - quiet console, log at debug level
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _port(self) -> int:
        return int(self.server.server_address[1])

    def _allowed_hosts(self) -> set[str]:
        p = self._port()
        return {f"127.0.0.1:{p}", f"localhost:{p}", f"[::1]:{p}"}

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return not host or host in self._allowed_hosts()

    def _origin_ok(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not origin:
            return True
        return origin in {f"http://{h}" for h in self._allowed_hosts()}

    def _fetch_site_ok(self) -> bool:
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        return site not in ("cross-site", "same-site")

    def _csrf_ok(self) -> bool:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        return self.headers.get(CSRF_HEADER) == CSRF_VALUE and ctype == "application/json"

    def _token_ok(self, method: str, query: dict) -> bool:
        """The per-run token: header ``X-FF-Token`` (fetch), or the query parameter ``t`` for GET/HEAD
        (``<img src>``, opened pages). Compared in constant time."""
        want = str(getattr(self.server, "token", "") or "")
        if not want:
            return False
        got = (self.headers.get(TOKEN_HEADER) or "").strip()
        if not got and method in ("GET", "HEAD"):
            got = _q(query, TOKEN_PARAM).strip()
        return bool(got) and hmac.compare_digest(got.encode("utf-8", "replace"), want.encode("utf-8"))

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None, head_only=False,
              cache: str = "no-store"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", CSP)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _json(self, obj, status: int = 200):
        body = json.dumps(app.json_safe(obj), ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _error(self, status: int, message_ar: str, detail: str = "", code: str = ""):
        if not getattr(self, "_body_done", True):
            # the request body was not read: drain a small one (closing a Windows socket with unread
            # data resets it before the client can read this answer), never reuse the connection
            self._drain_body()
            self.close_connection = True
        obj = {"ok": False, "error_ar": message_ar, "detail": detail[-4000:] if detail else ""}
        if code:
            obj["code"] = code
        self._json(obj, status)

    def _drain_body(self) -> None:
        self._body_done = True
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if 0 < n <= MAX_BODY:
            try:
                self.rfile.read(n)
            except OSError:
                pass

    def _file(self, path: Path, head_only=False):
        ctype = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        try:
            data = path.read_bytes()
        except OSError:
            self._error(404, tr("srv.file_missing"))
            return
        self._send(200, data, ctype, head_only=head_only)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise app.AppError(tr("srv.bad_request"), 400) from None
        if n > MAX_BODY:
            self._body_done = True              # too large to drain: the connection is closed
            self.close_connection = True
            raise app.AppError(tr("srv.request_too_big"), 413)
        raw = self.rfile.read(n) if n > 0 else b""
        self._body_done = True
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise app.AppError(tr("srv.bad_json"), 400) from None
        if not isinstance(data, dict):
            raise app.AppError(tr("srv.bad_request"), 400)
        return data

    # -- verbs
    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def _not_allowed(self):
        self._error(405, tr("srv.method_not_allowed"))

    def _other(self):
        self._body_done = False
        self._not_allowed()

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _other  # noqa: N815 - no CORS preflight is ever granted

    def _dispatch(self, method: str):
        self._body_done = method in ("GET", "HEAD")     # a POST body is read by _body() (or drained)
        try:
            url = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(url.path)
            query = urllib.parse.parse_qs(url.query, keep_blank_values=True)
            if not self._host_ok() or not self._origin_ok():
                self._error(403, tr("srv.forbidden"))
                return
            if path.startswith("/api/"):
                if not self._fetch_site_ok():
                    self._error(403, tr("srv.forbidden"))
                    return
                public = path == "/api/ping" and method in ("GET", "HEAD")
                if not public and method in ("GET", "HEAD", "POST") and not self._token_ok(method, query):
                    self._error(403, tr(AR_TOKEN), code="token")
                    return
                if method == "POST":
                    if not self._csrf_ok():
                        self._error(403, tr("srv.forbidden"))
                        return
                    body = self._body()
                    self._api_post(path, body)
                elif method in ("GET", "HEAD"):
                    self._api_get(path, query, head_only=(method == "HEAD"))
                else:
                    self._not_allowed()
                return
            if method not in ("GET", "HEAD"):
                self._not_allowed()
                return
            self._static(path, head_only=(method == "HEAD"))
        except app.AppError as exc:
            self._error(exc.status, exc.message_ar, exc.detail)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:  # noqa: BLE001 - every failure answers with an Arabic message
            log.exception("request failed: %s %s", method, self.path)
            try:
                self._error(500, app.error_message_ar(exc), "".join(traceback.format_exception(exc))[-4000:])
            except OSError:
                pass

    # -- static files
    def _catalog(self, code: str, head_only=False):
        """GET /i18n/<code>.json: the flat catalog of a language (``{}`` when not translated yet) or
        ``languages.json``; public like the page itself, revalidated on every load (no-cache)."""
        if code != "languages" and code not in i18n.codes():
            self._error(404, tr("srv.page_not_found"))
            return
        f = i18n.catalog_dir() / f"{code}.json"
        try:
            body = f.read_bytes()
        except OSError:
            data = i18n.language_list() if code == "languages" else {}
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send(200, body, "application/json; charset=utf-8", head_only=head_only, cache="no-cache")

    def _static(self, path: str, head_only=False):
        if m := re.fullmatch(r"/i18n/([a-z]{2,3}|languages)\.json", path):
            self._catalog(m.group(1), head_only=head_only)
            return
        name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
        if not re.fullmatch(r"[A-Za-z0-9_\-]+\.(html|js|css|svg|png|ico)", name):
            self._error(404, tr("srv.page_not_found"))
            return
        f = STATIC_DIR / name
        if not f.is_file():
            self._error(404, tr("srv.page_not_found"))
            return
        self._file(f, head_only=head_only)

    # -- API: GET
    def _api_get(self, path: str, query: dict, head_only=False):
        if path == "/api/ping":
            # public (the page's credits read the version); "auth" tells a caller whether its token is this run's
            auth = self._token_ok("GET", {})
            body = {"ok": True, "app": APP_NAME, "version": __version__, "desktop": DESKTOP, "auth": auth}
            if auth:
                body["pid"] = os.getpid()
            self._json(body)
        elif path == "/api/settings":
            self._json(settings_payload())
        elif path == "/api/languages":
            # the 25 interface languages; "targets": the translation targets (also in /api/settings)
            self._json({"ok": True, "languages": i18n.language_list(), "current": i18n.language(),
                        "default": i18n.DEFAULT, "targets": app.languages()})
        elif path == "/api/deps":
            self._json({"ok": True, **_deps().status()})
        elif path == "/api/jobs":
            self._json({"ok": True, "jobs": app.list_jobs()})
        elif m := re.fullmatch(r"/api/job/([a-z]+-[0-9a-f]{10})", path):
            info = app.job_info(m.group(1))
            if info is None:
                self._error(404, tr("srv.job_not_found_restart"))
            else:
                self._json({"ok": True, **info})
        elif path == "/api/report":
            self._json(app.report_payload(path=_q(query, "path") or None, job=_q(query, "job") or None))
        elif path == "/api/report/html":
            job = _q(query, "job")
            if not job and _q(query, "path"):
                job = app.folder_id(app.movie_path(_q(query, "path")))
            # the page's thumbnails are <img src="/api/file?...">: they carry the token as "t" - put
            # into this answer only (the file in the work folder keeps a placeholder, never the token)
            body = app.report_web_page(job, token=self.server.token)
            self._send(200, body, "text/html; charset=utf-8", head_only=head_only)
        elif path == "/api/file":
            f = app.safe_job_file(_q(query, "job"), _q(query, "rel"))
            if f.suffix.lower() not in JOB_FILE_EXTS:
                raise app.AppError(tr("srv.file_type_forbidden"), 403)
            self._file(f, head_only=head_only)
        else:
            self._error(404, tr("srv.unknown_url"))

    # -- API: POST
    def _api_post(self, path: str, body: dict):
        if path == "/api/deps/install":
            name = str((body or {}).get("name") or "").strip()
            if name not in DEPS_INSTALLABLE:
                raise app.AppError(tr("srv.deps_unknown"))
            deps = _deps()
            job_id = app.run_job("deps", lambda progress: deps.install(name, progress), options={"name": name})
            self._json({"ok": True, "job_id": job_id})
            return
        if path == "/api/settings":
            self._json(update_settings(body))
        elif path == "/api/engine/check":
            self._json(check_engine(body))
        elif path == "/api/engine/login":
            self._json(open_login_console())
        elif path == "/api/browse":
            self._json(browse(body))
        elif path == "/api/probe":
            # a network path (\\server\share\...) is opened only after an explicit «فحص» (network_ok)
            self._json(app.movie_overview(body.get("path"), allow_network=app._as_bool(body.get("network_ok"))))
        elif path == "/api/output-name":
            movie = app.movie_path(body.get("path"))
            out_dir = app.default_output_dir(movie, body.get("output_dir"))
            self._json({"ok": True, "output": str(app.next_output_path(movie, out_dir)),
                        "folder": str(out_dir), "folder_exists": out_dir.is_dir()})
        elif path == "/api/subs/external":
            self._json({"ok": True, "source": app.add_external_subtitle(body.get("movie"), body.get("path"))})
        elif path == "/api/review/start":
            jid = app.start_review(body.get("path"), retry_refused=bool(body.get("retry_refused")),
                                   fresh=bool(body.get("fresh")))
            self._json({"ok": True, "job_id": jid})
        elif m := re.fullmatch(r"/api/job/([a-z]+-[0-9a-f]{10})/cancel", path):
            if not app.cancel_job(m.group(1)):
                self._error(404, tr("srv.job_not_found"))
            else:
                self._json({"ok": True})
        elif path == "/api/edit/start":
            jid = app.start_edit(body)
            self._json({"ok": True, "job_id": jid})
        elif path == "/api/open-folder":
            self._json(reveal(body.get("path")))
        else:
            self._error(404, tr("srv.unknown_url"))


# ----------------------------------------------------------------------------- server

class FFServer(http.server.ThreadingHTTPServer):
    """Threading HTTP server that never shares its port (no SO_REUSEADDR on Windows)."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)     # skips HTTPServer's slow reverse-DNS lookup
        host, port = self.server_address[:2]
        self.server_name, self.server_port = str(host), int(port)

    def handle_error(self, request, client_address):
        log.debug("connection error from %s", client_address, exc_info=True)


def make_server(port: int = 0, tries: int = PORT_TRIES, host: str = "127.0.0.1",
                token: str | None = None) -> FFServer:
    """Bind to ``port`` or the next free one (``port=0``, the default: any free port). Raises OSError.
    The server's API token (``srv.token``) is ``token`` or this process's :data:`TOKEN`."""
    last: OSError | None = None
    candidates = [0] if port == 0 else list(range(port, port + max(1, tries)))
    for p in candidates:
        try:
            srv = FFServer((host, p), Handler)
        except OSError as exc:
            last = exc
            continue
        srv.token = str(token or TOKEN)
        return srv
    raise last or OSError("no free port")


def page_url(base: str, token: str | None, movie: str | None = None) -> str:
    """The start URL of the page: ``<base>?t=<token>[&movie=<path>]`` (``base`` ends with "/")."""
    params = []
    if token:
        params.append(f"{TOKEN_PARAM}={urllib.parse.quote(str(token), safe='')}")
    if movie:
        params.append("movie=" + urllib.parse.quote(str(movie), safe=""))
    return base + ("?" + "&".join(params) if params else "")


def _instance_path() -> Path:
    return config.config_dir() / INSTANCE_FILE


def _read_instance() -> dict | None:
    """``{app, pid, version}`` of this Windows user's running program window (or None)."""
    try:
        data = util.read_json(_instance_path())
    except OSError:
        return None
    if isinstance(data, dict) and data.get("app") == APP_NAME and isinstance(data.get("pid"), int) \
            and data["pid"] > 0:
        return data
    return None


def _write_instance() -> None:
    """Record this program window by its pid (no port, no token): a second start finds it (desktop.py)."""
    try:
        util.write_json(_instance_path(), {"app": APP_NAME, "pid": os.getpid(), "version": __version__})
    except OSError as exc:
        log.warning("instance file not written: %r", exc)


def _clear_instance() -> None:
    """Remove the instance file if it is this process's own (a later run may have written its own)."""
    data = _read_instance()
    if data and data.get("pid") == os.getpid():
        try:
            _instance_path().unlink()
        except OSError:
            pass


def setup_logging() -> None:
    """Log to %APPDATA%\\FamilyFilm\\familyfilter.log (rotating, 3 x 2 MB)."""
    root = logging.getLogger("familyfilter")
    if root.handlers:
        return
    root.setLevel(logging.INFO)
    try:
        from logging.handlers import RotatingFileHandler
        fh = RotatingFileHandler(config.config_dir() / "familyfilter.log", maxBytes=2_000_000, backupCount=2,
                                 encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(fh)
    except OSError:
        pass


def start_in_thread(port: int = 0, token: str | None = None) -> tuple[FFServer, threading.Thread, str]:
    """Start a server in a background thread (tests). Returns (server, thread, base url); the API
    token is ``server.token`` (this module's :data:`TOKEN` unless ``token`` is given)."""
    srv = make_server(port, token=token)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"


__all__ = ["Handler", "FFServer", "make_server", "start_in_thread", "page_url", "settings_payload",
           "update_settings", "check_engine", "open_login_console", "login_console_command", "browse", "reveal",
           "setup_logging", "MODELS", "DIALOG_PROVIDER", "DESKTOP", "TOKEN", "TOKEN_HEADER", "TOKEN_PARAM"]
