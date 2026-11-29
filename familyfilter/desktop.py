"""Family Film as a desktop program: the UI in its own window (Microsoft Edge WebView2 through
pywebview) - no browser, no console window. Entry point of FamilyFilm.exe and of
``python -m familyfilter`` (the program has no other front end). Contract: docs/I18N.md §5.

* One instance per Windows user (a named mutex): starting the program again brings the open window to
  the front - found through the pid in ``instance.json`` and EnumWindows (the title follows the language).
* WebView2 is checked before the window exists; when it is missing a native message box (current
  language) offers to install it (deps.install_webview2) and the program continues.
* The UI server (web/server.py) runs in a background thread on 127.0.0.1 (port 8766 or the next free one).
  The window opens the page with the run's API token (``/?t=<token>``, web/server.TOKEN), so other
  programs and other Windows users on the computer cannot use the local API.
* Window title ``tr("app.name")``; the page calls ``window.pywebview.api.set_title(text, lang)`` after a
  language switch (it also switches pywebview's own dialog strings, ``desk.*``).
* The window has the program's own title bar (winframe.py): the page draws it with the minimize /
  maximize / close buttons (``win_*`` below) and Windows keeps resizing, snapping and the taskbar. The
  window opens maximized when the screen has no room for its normal size (no scrolling of the page).
* Files dropped on the window reach the page as ``window.ffDropFile(fullPath)`` (one call per file,
  videos first).
* File and folder dialogs are native dialogs of the window (``server.DIALOG_PROVIDER``).
* The printable report and other program pages open in a second program window (``window.pywebview.api``);
  outside links (platform.claude.com ...) open in the default browser.
* Closing the window while a review or a cut is running asks first; then the jobs are cancelled and
  every child process (ffmpeg, Claude Code) is ended with the program (Windows job object).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path

from . import APP_NAME, DEVELOPER, __version__, config, i18n, winframe
from .i18n import tr

log = logging.getLogger("familyfilter.desktop")

DESKTOP_PORT = 8766
PORT_TRIES = 40
MUTEX_NAME = f"Local\\{APP_NAME}.Desktop.SingleInstance"
WINDOW_SIZE = (1280, 900)
MIN_SIZE = (900, 640)
BACKGROUND = winframe.LIGHT[0]       # style.css --bg (light); the main window follows the theme (theme_colors)
STOP_WAIT = 8.0                      # s to wait for cancelled jobs when the window closes
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup", ".txt"}
MAX_DROPPED = 20

# pywebview's own strings (Windows) -> catalog keys
LOCALIZATION_KEYS = {
    "global.quitConfirmation": "desk.quit_confirmation",
    "global.ok": "desk.ok",
    "global.quit": "desk.quit",
    "global.cancel": "desk.cancel",
    "global.saveFile": "desk.save_file",
    "windows.fileFilter.allFiles": "desk.all_files",
    "windows.fileFilter.otherFiles": "desk.other_files",
}

_mutex = None
_job_object = None
_frames: dict[str, "winframe.Frame"] = {}       # pywebview window uid -> its own title bar


def localization(lang=None) -> dict:
    """pywebview's strings in ``lang`` (default: the current language)."""
    return {k: tr(key, lang) for k, key in LOCALIZATION_KEYS.items()}


# ----------------------------------------------------------------------------- Windows helpers

def _win() -> bool:
    return os.name == "nt"


def message_box(text: str, title: str | None = None, *, question: bool = False, error: bool = False,
                default_yes: bool = False) -> bool:
    """Native message box in the current language (right-to-left for ar / ur / fa). True for Yes/OK."""
    if not _win():
        return not question
    import ctypes
    MB_OK, MB_YESNO, MB_ICONERROR, MB_ICONWARNING, MB_ICONQUESTION = 0x0, 0x4, 0x10, 0x30, 0x20
    MB_DEFBUTTON2, MB_TOPMOST, MB_SETFOREGROUND, MB_RIGHT, MB_RTLREADING = 0x100, 0x40000, 0x10000, 0x80000, 0x100000
    flags = MB_TOPMOST | MB_SETFOREGROUND
    if i18n.is_rtl():
        flags |= MB_RIGHT | MB_RTLREADING
    if question:
        flags |= MB_YESNO | (MB_ICONQUESTION if default_yes else MB_ICONWARNING | MB_DEFBUTTON2)
    else:
        flags |= MB_OK | (MB_ICONERROR if error else 0)
    rc = ctypes.windll.user32.MessageBoxW(None, str(text), str(title or tr("app.name")), flags)
    return rc in (1, 6)                                   # IDOK, IDYES


def _first_instance() -> bool:
    """Hold a named mutex; False when another Family Film window already holds it."""
    global _mutex
    if not _win():
        return True
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.restype = wintypes.HANDLE
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    handle = k32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == 183:                    # ERROR_ALREADY_EXISTS
        if handle:
            k32.CloseHandle(handle)
        return False
    _mutex = handle
    return True


def _instance_pid() -> int | None:
    """pid of the running instance (``instance.json``, written by server._write_instance)."""
    from .web import server
    try:
        data = server._read_instance()
    except Exception:  # noqa: BLE001
        return None
    pid = data.get("pid") if isinstance(data, dict) else None
    return pid if isinstance(pid, int) and pid > 0 and pid != os.getpid() else None


def _window_of_pid(pid: int) -> int | None:
    """The visible, unowned top-level window (with a title) of process ``pid`` - EnumWindows."""
    if not _win() or not pid:
        return None
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    proc_t = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [proc_t, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    found: list[int] = []

    def visit(hwnd, _lparam):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd) and not user32.GetWindow(hwnd, 4) \
                and user32.GetWindowTextLengthW(hwnd) > 0:          # 4 = GW_OWNER
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(proc_t(visit), 0)
    return found[0] if found else None


def _activate_existing_window(tries: int = 20, delay: float = 0.25) -> bool:
    """Bring the window of the running instance to the front (by its pid, not by its title)."""
    if not _win():
        return False
    import ctypes
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    for _ in range(tries):                                # the other instance may still be starting
        hwnd = _window_of_pid(_instance_pid() or 0)
        if hwnd:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)                # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
        time.sleep(delay)
    return False


def _ensure_webview2() -> bool:
    """WebView2 runtime present (or installed now after asking). False: the program cannot open."""
    if not _win():
        return True
    from . import deps
    try:
        if deps.webview2_installed():
            return True
    except Exception:  # noqa: BLE001 - registry unreadable: let pywebview try
        log.exception("WebView2 check failed")
        return True
    log.warning("WebView2 runtime missing")
    if not message_box(tr("desk.webview2_missing", name=tr("app.name")), question=True, default_yes=True):
        message_box(tr("desk.webview2_declined"), error=True)
        return False
    if deps.install_webview2() or deps.webview2_installed():
        return True
    message_box(tr("desk.webview2_failed"), error=True)
    return False


def _kill_children_on_exit() -> None:
    """Put this process in a job object that ends every child process (ffmpeg, Claude Code) when the
    program ends - also when it is killed - so no half-written file keeps growing in the background."""
    global _job_object
    if not _win():
        return
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount",
                                                          "OtherOperationCount", "ReadTransferCount",
                                                          "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        job = k32.CreateJobObjectW(None, None)
        if not job:
            return
        info = EXTENDED()
        # KILL_ON_JOB_CLOSE (0x2000) | BREAKAWAY_OK (0x800): children die with us unless started detached
        info.BasicLimitInformation.LimitFlags = 0x2000 | 0x800
        if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # Extended info
            k32.CloseHandle(job)
            return
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            k32.CloseHandle(job)
            return
        _job_object = job                                 # keep the handle open for the whole run
    except Exception as exc:  # noqa: BLE001 - a convenience; never stop the program for it
        log.warning("job object not available: %r", exc)


# ----------------------------------------------------------------------------- page bridge

class DesktopApi:
    """Methods the page can call as ``window.pywebview.api.<name>(...)`` (they return promises).
    Attributes starting with ``_`` are not exposed to the page by pywebview."""

    def __init__(self, base_url: str, token: str | None = None):
        self._base = base_url.rstrip("/")
        self._token = token or ""
        self._window = None                                # the main window (set by main())

    def _with_token(self, u: str) -> str:
        """A program API page (``/api/...``) opened in its own window carries the run's token as ``t``
        (every API request needs it; the page already adds it, this covers any other caller)."""
        parts = urllib.parse.urlsplit(u)
        if not self._token or not parts.path.startswith("/api/"):
            return u
        query = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        if query.get("t"):
            return u
        extra = "t=" + urllib.parse.quote(self._token, safe="")
        return urllib.parse.urlunsplit(parts._replace(query=f"{parts.query}&{extra}" if parts.query else extra))

    def set_title(self, text="", lang=None):
        """Title of the main window (empty: ``app.name`` in the current language). ``lang``: the language
        the page switched to - pywebview's own dialog strings follow it."""
        title = " ".join(str(text or "").split())[:150] or tr("app.name", lang or None)
        w = self._window
        if w is None:
            return False
        try:
            loc = getattr(w, "localization", None)
            if isinstance(loc, dict):
                loc.update(localization(lang or None))
            w.set_title(title)
        except Exception as exc:  # noqa: BLE001 - the window may be closing
            log.warning("set_title failed: %r", exc)
            return False
        return True

    def open_window(self, url, title=""):
        """Open a page of the program (``/api/report/html?...``) in a new program window; any other
        address opens in the default browser. Returns True when a program window was opened."""
        import webview
        u = str(url or "")
        if u.startswith("/"):
            u = self._base + u
        if not (u == self._base or u.startswith(self._base + "/")):
            self.open_external(u)
            return False
        webview.create_window(str(title or tr("app.name")), self._with_token(u), width=1100, height=860,
                              min_size=(640, 480), text_select=True, zoomable=True, background_color=BACKGROUND,
                              localization=localization())
        return True

    def open_external(self, url):
        """Open an http(s) address in the default browser (nothing else)."""
        import webbrowser
        u = str(url or "")
        if urllib.parse.urlsplit(u).scheme in ("http", "https"):
            webbrowser.open(u)
            return True
        return False

    def app_info(self):
        frame = self._frame()
        return {"desktop": True, "version": __version__, "name": APP_NAME, "developer": DEVELOPER,
                "drop": True, "frame": "custom" if frame else "native"}

    # the page's title bar buttons (only while the window has its own title bar, winframe.Frame)
    def _frame(self):
        w = self._window
        frame = _frames.get(getattr(w, "uid", "")) if w is not None else None
        return frame if frame is not None and frame.active else None

    def win_minimize(self):
        frame = self._frame()
        return bool(frame and frame.command("minimize"))

    def win_toggle_maximize(self):
        frame = self._frame()
        return bool(frame and frame.command("toggle"))

    def win_close(self):
        """Like the Windows close button: asks first while a review or a cut runs (_on_closing)."""
        frame = self._frame()
        return bool(frame and frame.command("close"))

    def win_state(self):
        frame = self._frame()
        return frame.state() if frame else ""


def _dialog_provider(window):
    """server.browse() hook: native open-file / folder dialog of the program window."""
    import webview

    def provider(mode: str, initial: str, title: str, types: list) -> str:
        start = ""
        if initial:
            start = initial if os.path.isdir(initial) else os.path.dirname(initial)
            if not os.path.isdir(start):
                start = ""
        if mode == "folder":
            res = window.create_file_dialog(webview.FileDialog.FOLDER, directory=start)
        else:
            ft = tuple(f"{name} ({';'.join(pattern.split())})" for name, pattern in types)
            res = window.create_file_dialog(webview.FileDialog.OPEN, directory=start, allow_multiple=False,
                                            file_types=ft)
        if not res:
            return ""
        p = res[0] if isinstance(res, (list, tuple)) else res
        return os.path.normpath(str(p)) if p else ""

    return provider


# ----------------------------------------------------------------------------- drag & drop

def dropped_paths(event) -> list[str]:
    """Full paths of the files in a pywebview ``drop`` event (``pywebviewFullPath``), videos first."""
    try:
        files = (event or {}).get("dataTransfer", {}).get("files") or []
    except AttributeError:
        return []
    paths = [str(f["pywebviewFullPath"]) for f in files if isinstance(f, dict) and f.get("pywebviewFullPath")]
    paths.sort(key=lambda p: Path(p).suffix.lower() in SUBTITLE_EXTS)     # stable: videos, then subtitles
    return paths[:MAX_DROPPED]


def drop_script(path: str) -> str:
    """The page hook a dropped file calls (the page implements ``window.ffDropFile(path)``)."""
    return "window.ffDropFile && window.ffDropFile(" + json.dumps(str(path)) + ")"


def _on_drop(window, event) -> None:
    for path in dropped_paths(event):
        log.info("file dropped: %s", path)
        try:
            window.evaluate_js(drop_script(path))
        except Exception as exc:  # noqa: BLE001 - the window may be closing
            log.warning("ffDropFile failed: %r", exc)
            return


def _ignore(_event) -> None:
    return None


def _on_loaded(window) -> None:
    """Every page load: let files be dropped on the whole window (dragover / drop, default prevented,
    so WebView2 does not open the file itself)."""
    try:
        from webview.dom import DOMEventHandler
        doc = window.dom.document
        doc.events.dragover += DOMEventHandler(_ignore, prevent_default=True, debounce=500)
        doc.events.drop += DOMEventHandler(lambda e: _on_drop(window, e), prevent_default=True)
    except Exception as exc:  # noqa: BLE001 - drag & drop is a convenience
        log.warning("drag & drop not available: %r", exc)


# ----------------------------------------------------------------------------- closing

def _running_jobs() -> list[dict]:
    from . import app
    return [j for j in app.list_jobs() if j.get("state") == "running"]


def _on_closing() -> bool:
    """Window closing: ask while a job runs, then cancel the jobs. False keeps the window open."""
    running = _running_jobs()
    if not running:
        return True
    kinds = {j.get("kind") for j in running}
    key = {frozenset({"review"}): "desk.close_review", frozenset({"edit"}): "desk.close_edit",
           frozenset({"deps"}): "desk.close_deps"}.get(frozenset(kinds), "desk.close_other")
    if not message_box(tr(key), question=True):
        return False
    from . import app
    for j in running:
        app.cancel_job(j["id"])
    deadline = time.time() + STOP_WAIT
    while time.time() < deadline and _running_jobs():
        time.sleep(0.2)
    return True


# ----------------------------------------------------------------------------- own title bar

def _install_frame(window) -> None:
    """pywebview ``before_show`` (UI thread, the form exists, not yet shown): hide the Windows title bar."""
    if not _win():
        return
    try:
        frame = winframe.Frame(window)
        if frame.install():
            _frames[window.uid] = frame
    except Exception:  # noqa: BLE001 - the normal Windows title bar stays
        log.exception("own title bar not installed")


def _drag_result(edge, ok: bool) -> None:
    """WebView2 started (UI thread): without drag regions the page's title bar could not move the window,
    so it gets the Windows title bar back."""
    frame = _frames.get(getattr(getattr(edge, "pywebview_window", None), "uid", ""))
    if frame is None:
        return
    frame.drag = ok
    if not ok:
        frame.uninstall()


def _relayout(window) -> None:
    """pywebview ``restored`` / ``maximized``: back from the taskbar, WinForms can leave the page where the
    minimized window was (a restore by ShowWindow - a second start of the program, Alt+Tab): the window
    would look empty. Laying the form out again puts the page back (UI thread)."""
    form = getattr(window, "native", None)
    if form is None:
        return
    try:
        from System import Action
        form.BeginInvoke(Action(lambda: form.PerformLayout()))
    except Exception as exc:  # noqa: BLE001 - the window may be closing
        log.warning("relayout failed: %r", exc)


def _on_initialized(renderer) -> None:
    """pywebview ``initialized`` (before any window exists): WebView2 drag regions for the page's title bar."""
    if renderer == "edgechromium":
        winframe.patch_drag_regions(_drag_result)


# ----------------------------------------------------------------------------- main

def _icon_path() -> str | None:
    p = Path(__file__).resolve().parent / "web" / "static" / "icon.ico"
    return str(p) if p.is_file() else None


def _page_url(base: str, movie: str | None, token: str | None = None) -> str:
    """Start URL of the program window: ``<base>?t=<token>[&movie=<path>]`` (web/server.page_url).
    The page acts on ``movie`` only together with the run's token (a link from another web
    site cannot make it open a file)."""
    from .web import server
    return server.page_url(base, token, movie)


def main(argv=None) -> int:
    """Start the program window. ``argv``: optional movie path (a file dropped on FamilyFilm.exe)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    movie = next((a for a in argv if a and not a.startswith("-")), None)
    from . import winsec
    from .web import server
    if movie:
        movie = os.path.abspath(movie)
    # FamilyFilm.exe starts in the folder it was double-clicked in (Downloads): never take a program
    # or DLL from there (python -m familyfilter does the same in __main__)
    winsec.harden_process(chdir=bool(getattr(sys, "frozen", False)))
    server.setup_logging()
    if not _first_instance():
        if not _activate_existing_window():
            message_box(tr("desk.already_running", name=tr("app.name")))
        return 0
    if not _ensure_webview2():
        return 3
    try:
        import webview
    except Exception as exc:  # noqa: BLE001 - pywebview / .NET missing: say so
        log.exception("pywebview unavailable")
        message_box(tr("desk.webview_unavailable", detail=f"{type(exc).__name__}: {exc}"), error=True)
        return 2
    _kill_children_on_exit()
    try:
        srv = server.make_server(DESKTOP_PORT, tries=PORT_TRIES)
    except OSError as exc:
        message_box(tr("desk.no_port", detail=str(exc)), error=True)
        return 2
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.5}, name="ff-ui-server",
                     daemon=True).start()
    log.info("desktop %s: UI server on %s", __version__, base)
    # {app, pid, version} in %APPDATA%\FamilyFilm\instance.json (this Windows user only), so a second start
    # finds this window by its pid
    server._write_instance()
    loc = localization()
    api = DesktopApi(base, srv.token)
    # the normal size when the screen has room for it (with the taskbar), else maximized
    width, height, maximized = winframe.initial_geometry(WINDOW_SIZE, winframe.work_area())
    window = webview.create_window(tr("app.name"), _page_url(base + "/", movie, srv.token), js_api=api,
                                   width=width, height=height, min_size=MIN_SIZE, maximized=maximized,
                                   text_select=True, zoomable=True, background_color=winframe.theme_colors()[0],
                                   localization=loc)
    api._window = window
    server.DIALOG_PROVIDER = _dialog_provider(window)
    server.DESKTOP = True
    window.events.initialized += _on_initialized
    window.events.before_show += _install_frame
    window.events.restored += _relayout
    window.events.maximized += _relayout
    window.events.closing += _on_closing
    window.events.loaded += _on_loaded
    storage = config.config_dir() / "webview"
    try:
        webview.start(gui="edgechromium", private_mode=False, storage_path=str(storage), icon=_icon_path(),
                      localization=loc, debug=os.environ.get("FAMILYFILTER_DEBUG") == "1")
    except Exception as exc:  # noqa: BLE001 - e.g. WebView2 runtime broken
        log.exception("window failed")
        message_box(tr("desk.window_failed", detail=f"{type(exc).__name__}: {exc}"), error=True)
        return 3
    finally:
        server.DIALOG_PROVIDER = None
        server._clear_instance()
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
