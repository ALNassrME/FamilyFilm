"""Tests of the desktop program glue (familyfilter/desktop.py) and its hooks in server/app/config.

No window is opened: pywebview calls are replaced by fakes. Settings live in a temporary APPDATA.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tests  # noqa: E402
from familyfilter import APP_NAME, app, config, desktop, i18n  # noqa: E402
from familyfilter.i18n import tr  # noqa: E402
from familyfilter.web import server  # noqa: E402

_SAVED: dict = {}
_HOME: Path | None = None


def setUpModule():
    global _HOME
    _HOME = Path(tempfile.mkdtemp(prefix="ff_desktop_"))
    for key in ("APPDATA", "LOCALAPPDATA"):
        _SAVED[key] = os.environ.get(key)
        os.environ[key] = str(_HOME / key)


def tearDownModule():
    for key, value in _SAVED.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    config.tools(refresh=True)
    shutil.rmtree(_HOME, ignore_errors=True)


class BrowseHookTests(unittest.TestCase):
    def tearDown(self):
        server.DIALOG_PROVIDER = None

    def test_provider_is_used(self):
        calls = []

        def provider(mode, initial, title, types):
            calls.append((mode, initial, title, types))
            return r"C:\Movies\Film (2000).mkv"

        server.DIALOG_PROVIDER = provider
        res = server.browse({"mode": "movie", "initial": r"C:\Movies"})
        self.assertEqual(res, {"ok": True, "path": r"C:\Movies\Film (2000).mkv", "cancelled": False})
        self.assertEqual(calls[0][0], "movie")
        self.assertIn("*.mkv", calls[0][3][0][1])
        server.DIALOG_PROVIDER = lambda *a: ""
        self.assertEqual(server.browse({"mode": "folder"}), {"ok": True, "path": "", "cancelled": True})

    def test_provider_error_is_arabic(self):
        def boom(*_a):
            raise RuntimeError("dialog failed")

        server.DIALOG_PROVIDER = boom
        with self.assertRaises(app.AppError) as cm:
            server.browse({"mode": "srt"})
        self.assertIn("اختيار الملفات", cm.exception.message_ar)
        self.assertIn("dialog failed", cm.exception.detail)

    def test_without_window_there_is_no_dialog(self):
        for frozen in (True, False):                  # never a helper process (FamilyFilm.exe or source)
            with mock.patch.object(sys, "frozen", frozen, create=True), \
                    mock.patch("familyfilter.util.run_text") as run, mock.patch("subprocess.Popen") as popen:
                with self.assertRaises(app.AppError) as cm:
                    server.browse({"mode": "movie"})
                self.assertIn("اختيار الملفات", cm.exception.message_ar)
                run.assert_not_called()
                popen.assert_not_called()

    def test_unknown_mode(self):
        with self.assertRaises(app.AppError):
            server.browse({"mode": "nope"})


class DialogProviderTests(unittest.TestCase):
    def test_file_types_and_folders(self):
        seen = {}

        class FakeWindow:
            def create_file_dialog(self, dialog_type, directory="", allow_multiple=False, save_filename="",
                                   file_types=()):
                seen.update(type=dialog_type, directory=directory, types=file_types)
                return (r"C:\Movies\a b.mkv",)

        import webview
        from webview.util import parse_file_type
        p = desktop._dialog_provider(FakeWindow())
        out = p("movie", str(ROOT / "README.md"), "اختر الفلم", server._DIALOG_TEXT["movie"][1])
        self.assertEqual(out, os.path.normpath(r"C:\Movies\a b.mkv"))
        self.assertEqual(seen["type"], webview.FileDialog.OPEN)
        self.assertEqual(seen["directory"], str(ROOT))           # a file -> its folder
        for ft in seen["types"]:                                  # every Arabic filter is accepted by pywebview
            parse_file_type(ft)
        p("folder", "", "اختر المجلد", [])
        self.assertEqual(seen["type"], webview.FileDialog.FOLDER)

    def test_cancelled_dialog(self):
        class FakeWindow:
            def create_file_dialog(self, *a, **k):
                return None

        self.assertEqual(desktop._dialog_provider(FakeWindow())("srt", "", "", []), "")


class DesktopApiTests(unittest.TestCase):
    def test_open_window_only_for_program_pages(self):
        api = desktop.DesktopApi("http://127.0.0.1:8766")
        with mock.patch("webview.create_window") as cw, mock.patch("webbrowser.open") as wb:
            self.assertTrue(api.open_window("/api/report/html?job=abc", "تقرير"))
            self.assertEqual(cw.call_args[0][1], "http://127.0.0.1:8766/api/report/html?job=abc")
            self.assertFalse(api.open_window("https://platform.claude.com/", "x"))
            wb.assert_called_once_with("https://platform.claude.com/")
            self.assertFalse(api.open_window("http://127.0.0.1:87667/evil", "x"))   # other port
            self.assertEqual(cw.call_count, 1)

    def test_open_external_only_http(self):
        api = desktop.DesktopApi("http://127.0.0.1:8766")
        with mock.patch("webbrowser.open") as wb:
            self.assertFalse(api.open_external("file:///C:/Windows/System32/cmd.exe"))
            self.assertFalse(api.open_external("javascript:alert(1)"))
            self.assertTrue(api.open_external("https://claude.ai/"))
            self.assertEqual(wb.call_count, 1)

    def test_closing_without_jobs(self):
        with mock.patch.object(app, "list_jobs", return_value=[{"id": "x", "state": "done", "kind": "edit"}]):
            self.assertTrue(desktop._on_closing())

    def test_closing_with_a_running_job_asks(self):
        running = [{"id": "edit-1", "state": "running", "kind": "edit"}]
        with mock.patch.object(app, "list_jobs", return_value=running), \
                mock.patch.object(desktop, "message_box", return_value=False) as mb, \
                mock.patch.object(app, "cancel_job") as cancel:
            self.assertFalse(desktop._on_closing())               # the user said no: keep the window
            self.assertEqual(mb.call_args[0][0], tr("desk.close_edit"))
            cancel.assert_not_called()
        state = {"n": 0}

        def jobs():
            state["n"] += 1
            return running if state["n"] < 3 else []

        with mock.patch.object(app, "list_jobs", side_effect=jobs), \
                mock.patch.object(desktop, "message_box", return_value=True), \
                mock.patch.object(app, "cancel_job") as cancel:
            self.assertTrue(desktop._on_closing())
            cancel.assert_called_once_with("edit-1")


class TokenWiringTests(unittest.TestCase):
    """The API token on the desktop side: the window opens the page with the run's token."""

    def test_page_url_carries_the_token(self):
        from urllib.parse import parse_qs, urlsplit
        url = desktop._page_url("http://127.0.0.1:8766/", r"C:\Movies\Tom&Jerry (1990).mkv", "tok-1")
        q = parse_qs(urlsplit(url).query)
        self.assertEqual((q["t"], q["movie"]), (["tok-1"], [r"C:\Movies\Tom&Jerry (1990).mkv"]))
        self.assertEqual(desktop._page_url("http://127.0.0.1:8766/", None, "tok-1"), "http://127.0.0.1:8766/?t=tok-1")

    def test_program_windows_get_the_token(self):
        api = desktop.DesktopApi("http://127.0.0.1:8766", "tok-1")
        with mock.patch("webview.create_window") as cw:
            self.assertTrue(api.open_window("/api/report/html?job=abc", "تقرير"))
            self.assertEqual(cw.call_args[0][1], "http://127.0.0.1:8766/api/report/html?job=abc&t=tok-1")
            api.open_window("/api/report/html?job=abc&t=tok-1")                  # already there: unchanged
            self.assertEqual(cw.call_args[0][1], "http://127.0.0.1:8766/api/report/html?job=abc&t=tok-1")
            api.open_window("/")
            self.assertEqual(cw.call_args[0][1], "http://127.0.0.1:8766/")

    def test_main_opens_the_window_with_the_token(self):
        from urllib.parse import parse_qs, urlsplit

        class Event:
            def __init__(self):
                self.handlers = []

            def __iadd__(self, fn):
                self.handlers.append(fn)
                return self

        class FakeWindow:
            def __init__(self):
                self.events = type("Events", (), {})()
                for name in ("closing", "loaded", "initialized", "before_show", "restored", "maximized"):
                    setattr(self.events, name, Event())

        created = []

        def create_window(*args, **kwargs):
            created.append((args, kwargs))
            return FakeWindow()

        try:
            with mock.patch.object(desktop, "_first_instance", return_value=True), \
                    mock.patch.object(desktop, "_ensure_webview2", return_value=True), \
                    mock.patch.object(desktop, "_kill_children_on_exit"), \
                    mock.patch.object(server, "setup_logging"), \
                    mock.patch("webview.create_window", side_effect=create_window), \
                    mock.patch.object(desktop.winframe, "work_area", return_value=(1536, 912)), \
                    mock.patch("webview.start") as start:
                self.assertEqual(desktop.main([r"C:\Movies\Film.mkv"]), 0)
            start.assert_called_once()
            (title, url), kwargs = created[0]
            q = parse_qs(urlsplit(url).query)
            self.assertEqual((q["t"], q["movie"]), ([server.TOKEN], [r"C:\Movies\Film.mkv"]))
            self.assertEqual(kwargs["js_api"]._token, server.TOKEN)
            self.assertEqual(title, tr("app.name"))                        # the title follows the language
            self.assertEqual(kwargs["localization"], desktop.localization())
            window = kwargs["js_api"]._window
            self.assertIsInstance(window, FakeWindow)
            self.assertEqual((window.events.closing.handlers, window.events.loaded.handlers),
                             ([desktop._on_closing], [desktop._on_loaded]))
            # the program's own title bar, the page put back after a restore
            self.assertEqual(window.events.initialized.handlers, [desktop._on_initialized])
            self.assertEqual(window.events.before_show.handlers, [desktop._install_frame])
            self.assertEqual((window.events.restored.handlers, window.events.maximized.handlers),
                             ([desktop._relayout], [desktop._relayout]))
            # a 1536 x 912 work area (1920 x 1200 at 125 %) has no room for 1280 x 900: maximized
            self.assertEqual((kwargs["width"], kwargs["height"], kwargs["maximized"]), (1280, 864, True))
            self.assertEqual(start.call_args.kwargs["icon"],
                             str(ROOT / "familyfilter" / "web" / "static" / "icon.ico"))
            self.assertIsNone(server.DIALOG_PROVIDER)
        finally:
            server.DESKTOP = False
            server.DIALOG_PROVIDER = None


class TitleAndLanguageTests(unittest.TestCase):
    def tearDown(self):
        i18n.set_language(tests.TEST_LANG)

    def test_set_title_and_dialog_strings(self):
        class FakeWindow:
            def __init__(self):
                self.title = ""
                self.localization = {"global.quitConfirmation": "Do you really want to quit?"}

            def set_title(self, title):
                self.title = title

        api = desktop.DesktopApi("http://127.0.0.1:8766", "tok-1")
        self.assertFalse(api.set_title("x"))                                 # no window yet
        api._window = FakeWindow()
        self.assertTrue(api.set_title("  فلم   عائلي ", "ar"))
        self.assertEqual(api._window.title, "فلم عائلي")
        self.assertEqual(api._window.localization["global.quitConfirmation"], tr("desk.quit_confirmation", "ar"))
        self.assertEqual(api._window.localization["windows.fileFilter.allFiles"], tr("desk.all_files", "ar"))
        api.set_title("", "en")
        self.assertEqual(api._window.title, tr("app.name", "en"))
        self.assertEqual(api._window.localization["global.cancel"], tr("desk.cancel", "en"))
        self.assertTrue(api.app_info()["drop"])

    def test_localization_covers_pywebview_keys(self):
        from webview.localization import original_localization
        loc = desktop.localization("en")
        self.assertLessEqual(set(loc), set(original_localization))
        self.assertIn("global.quitConfirmation", loc)
        self.assertTrue(all(v and not v.startswith("desk.") for v in loc.values()))

    def test_mutex_follows_the_app_name(self):
        self.assertIn(APP_NAME, desktop.MUTEX_NAME)

    @unittest.skipUnless(os.name == "nt", "Windows message boxes")
    def test_message_box_is_rtl_only_for_rtl_languages(self):
        import ctypes
        seen = []

        def fake_box(_hwnd, text, title, flags):
            seen.append((text, title, flags))
            return 6

        with mock.patch.object(ctypes.windll.user32, "MessageBoxW", side_effect=fake_box):
            for code in ("ar", "en", "fa"):
                i18n.set_language(code)
                self.assertTrue(desktop.message_box("x", question=True, default_yes=True))
        rtl = 0x80000 | 0x100000
        self.assertEqual([f & rtl == rtl for _t, _ti, f in seen], [True, False, True])
        self.assertEqual([f & rtl for _t, _ti, f in seen][1], 0)
        self.assertEqual(seen[1][1], tr("app.name", "en"))
        self.assertFalse(seen[0][2] & 0x100)                                # default_yes: no DEFBUTTON2


class DropTests(unittest.TestCase):
    def test_paths_videos_first_and_script(self):
        movie = r'D:\Movies\Tom & Jerry' + "'s \"best\".mkv"
        event = {"type": "drop", "dataTransfer": {"files": [
            {"name": "a.srt", "pywebviewFullPath": r"C:\Subs\a.srt"},
            {"name": "no-path.mkv"},
            {"name": "x.mkv", "pywebviewFullPath": movie}]}}
        paths = desktop.dropped_paths(event)
        self.assertEqual(paths, [movie, r"C:\Subs\a.srt"])
        self.assertEqual(desktop.dropped_paths({}), [])
        self.assertEqual(desktop.dropped_paths(None), [])
        js = desktop.drop_script(movie)
        prefix = "window.ffDropFile && window.ffDropFile("
        self.assertTrue(js.startswith(prefix) and js.endswith(")"))
        import json
        self.assertEqual(json.loads(js[len(prefix):-1]), movie)
        calls = []
        window = type("W", (), {"evaluate_js": lambda self, code: calls.append(code)})()
        desktop._on_drop(window, event)
        self.assertEqual(calls, [desktop.drop_script(p) for p in paths])

    def test_loaded_registers_drop_and_dragover(self):
        from webview.dom import DOMEventHandler

        class Handlers(list):
            def __iadd__(self, h):
                self.append(h)
                return self

        class Events:
            def __init__(self):
                self.drop, self.dragover = Handlers(), Handlers()

        events = Events()
        calls = []
        window = type("W", (), {})()
        window.dom = type("D", (), {})()
        window.dom.document = type("E", (), {"events": events})()
        window.evaluate_js = lambda code: calls.append(code)
        desktop._on_loaded(window)
        self.assertEqual((len(events.drop), len(events.dragover)), (1, 1))
        for h in (events.drop[0], events.dragover[0]):
            self.assertIsInstance(h, DOMEventHandler)
            self.assertTrue(h.prevent_default)
        events.drop[0].callback({"dataTransfer": {"files": [{"pywebviewFullPath": r"C:\m.mp4"}]}})
        self.assertEqual(calls, [desktop.drop_script(r"C:\m.mp4")])


class SingleInstanceTests(unittest.TestCase):
    def test_instance_pid_from_instance_json(self):
        import json
        server._write_instance()                                  # this process: not "another instance"
        self.assertIsNone(desktop._instance_pid())
        inst = config.config_dir() / "instance.json"
        data = json.loads(inst.read_text(encoding="utf-8"))
        self.assertEqual(sorted(data), ["app", "pid", "version"])   # neither the port nor the token
        data["pid"] = 424242
        inst.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(desktop._instance_pid(), 424242)
        server._clear_instance()                                  # another run's file: kept
        self.assertEqual(desktop._instance_pid(), 424242)
        server._write_instance()
        server._clear_instance()                                  # its own file: removed
        self.assertFalse(inst.exists())
        self.assertIsNone(desktop._instance_pid())

    @unittest.skipUnless(os.name == "nt", "EnumWindows")
    def test_window_lookup_by_pid(self):
        self.assertIsNone(desktop._window_of_pid(0))
        self.assertIsNone(desktop._window_of_pid(424242))                 # no such process
        with mock.patch.object(desktop, "_instance_pid", return_value=None):
            self.assertFalse(desktop._activate_existing_window(tries=2, delay=0.01))

    def test_webview2_check_before_the_window(self):
        with self.assertLogs("familyfilter.desktop", "WARNING"):          # "WebView2 runtime missing"
            self._webview2_check()

    def _webview2_check(self):
        from familyfilter import deps
        base = [mock.patch.object(desktop, "_win", return_value=True)]
        with base[0], mock.patch.object(deps, "webview2_installed", return_value=True), \
                mock.patch.object(desktop, "message_box") as mb:
            self.assertTrue(desktop._ensure_webview2())
            mb.assert_not_called()
        with mock.patch.object(desktop, "_win", return_value=True), \
                mock.patch.object(deps, "webview2_installed", return_value=False), \
                mock.patch.object(deps, "install_webview2", return_value=True) as inst, \
                mock.patch.object(desktop, "message_box", return_value=True) as mb:
            self.assertTrue(desktop._ensure_webview2())
            inst.assert_called_once()
            self.assertEqual(mb.call_args[0][0], tr("desk.webview2_missing", name=tr("app.name")))
        with mock.patch.object(desktop, "_win", return_value=True), \
                mock.patch.object(deps, "webview2_installed", return_value=False), \
                mock.patch.object(deps, "install_webview2") as inst, \
                mock.patch.object(desktop, "message_box", return_value=False) as mb:
            self.assertFalse(desktop._ensure_webview2())                 # declined: a clear message, exit
            inst.assert_not_called()
            self.assertEqual(mb.call_args[0][0], tr("desk.webview2_declined"))
        with mock.patch.object(desktop, "_win", return_value=True), \
                mock.patch.object(deps, "webview2_installed", return_value=False), \
                mock.patch.object(deps, "install_webview2", return_value=False), \
                mock.patch.object(desktop, "message_box", return_value=True) as mb:
            self.assertFalse(desktop._ensure_webview2())
            self.assertEqual(mb.call_args[0][0], tr("desk.webview2_failed"))

    def test_second_start_activates_the_first(self):
        with mock.patch.object(desktop, "_first_instance", return_value=False), \
                mock.patch.object(desktop, "_activate_existing_window", return_value=True) as act, \
                mock.patch.object(desktop, "_ensure_webview2") as wv2, \
                mock.patch.object(server, "setup_logging"):
            self.assertEqual(desktop.main([]), 0)
            act.assert_called_once()
            wv2.assert_not_called()


class AppHooksTests(unittest.TestCase):
    def test_print_toolbar_added_once(self):
        d = Path(tempfile.mkdtemp(prefix="ff_toolbar_"))
        try:
            f = d / "report_web.html"
            f.write_text("<html><head></head><body><h1>تقرير</h1></body></html>", encoding="utf-8")
            app._add_print_toolbar(f)
            app._add_print_toolbar(f)
            html = f.read_text(encoding="utf-8")
            self.assertEqual(html.count("ff-toolbar"), 2)          # the bar + its print-hiding style
            self.assertIn('<script src="/report_print.js"></script>', html)
            self.assertTrue((ROOT / "familyfilter" / "web" / "static" / "report_print.js").is_file())
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_bundled_ffmpeg_comes_first(self):
        d = Path(tempfile.mkdtemp(prefix="ff_appdir_"))
        try:
            (d / "ffmpeg").mkdir()
            for n in ("ffmpeg.exe", "ffprobe.exe"):
                (d / "ffmpeg" / n).write_bytes(b"MZ")
            # a temporary folder may be shared with other accounts (tests/test_security.py checks that rule)
            with mock.patch.object(config, "app_dir", return_value=d), \
                    mock.patch.object(config, "trusted_tool", return_value=True):
                ff, fp = config.find_ffmpeg()
            self.assertEqual((ff, fp), (d / "ffmpeg" / "ffmpeg.exe", d / "ffmpeg" / "ffprobe.exe"))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_app_dir(self):
        self.assertEqual(config.app_dir(), ROOT)
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(ROOT / "dist" / "FamilyFilm.exe")):
            self.assertEqual(config.app_dir(), ROOT / "dist")

    def test_static_icon_and_print_script_served(self):
        srv, _t, base = server.start_in_thread(0)
        try:
            import urllib.request
            for name, ctype in (("icon.ico", "image/"), ("report_print.js", "javascript")):
                with urllib.request.urlopen(f"{base}/{name}", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn(ctype, r.headers.get("Content-Type", ""))
            with urllib.request.urlopen(f"{base}/api/ping", timeout=5) as r:
                import json
                self.assertIn("desktop", json.loads(r.read().decode("utf-8")))
        finally:
            srv.shutdown()
            srv.server_close()


class CommandLineTests(unittest.TestCase):
    """``python -m familyfilter`` always opens the program window: there is no browser mode."""

    def run_main(self, argv) -> list:
        from familyfilter import __main__ as cli
        with mock.patch.object(desktop, "main", return_value=0) as window, \
                mock.patch("familyfilter.winsec.harden_process") as harden:
            self.assertEqual(cli.main(argv), 0)
        harden.assert_called_once_with(chdir=True)
        return window.call_args[0][0]

    def test_the_window_with_or_without_the_old_flag(self):
        self.assertEqual(self.run_main([]), [])
        self.assertEqual(self.run_main(["--desktop"]), [])
        self.assertEqual(self.run_main(["film.mkv", "--desktop"]), [os.path.abspath("film.mkv")])

    def test_the_browser_options_are_gone(self):
        from familyfilter import __main__ as cli
        for argv in (["--port", "8765"], ["--no-browser"]):
            with mock.patch.object(desktop, "main") as window, mock.patch("sys.stderr"), \
                    self.assertRaises(SystemExit):
                cli.main(argv)
            window.assert_not_called()


class ExeVersionTests(unittest.TestCase):
    """tools/build_exe.py refuses to build when the exe's file properties show another version."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ff_build_exe", ROOT / "tools" / "build_exe.py")
        cls.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.build)
        cls.text = (ROOT / "tools" / "version_info.txt").read_text(encoding="utf-8")

    def test_version_info_matches_the_program(self):
        from familyfilter import __version__
        self.assertEqual(self.build.version_problems(self.text, __version__), [])

    def test_a_forgotten_copy_stops_the_build(self):
        from familyfilter import __version__
        *head, last = __version__.split(".")
        newer = ".".join([*head, str(int(last) + 1)])
        self.assertEqual(len(self.build.version_problems(self.text, newer)), 4)    # 2 tuples + 2 strings
        only_strings = self.text.replace(f"'{__version__}'", f"'{newer}'")
        self.assertEqual([p.split(" ")[0] for p in self.build.version_problems(only_strings, newer)],
                         ["filevers", "prodvers"])
        with mock.patch.object(self.build, "VERSION_INFO", Path(tempfile.mkdtemp()) / "v.txt") as path, \
                mock.patch.object(self.build.subprocess, "run") as run, mock.patch("builtins.print"):
            path.write_text(only_strings, encoding="utf-8")
            self.assertEqual(self.build.main(), 1)
            run.assert_not_called()                                            # neither i18n check nor PyInstaller
            shutil.rmtree(path.parent, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
