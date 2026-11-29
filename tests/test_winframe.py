"""Tests of the program window's own title bar (familyfilter/winframe.py) and its wiring in desktop.py.

No window is opened: the Win32 calls and pywebview's WebView2 module are replaced by fakes where a
real window would be needed.
"""
from __future__ import annotations

import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tests  # noqa: E402,F401
from familyfilter import desktop, winframe  # noqa: E402


class GeometryTests(unittest.TestCase):
    def test_maximized_when_the_screen_has_no_room(self):
        # 1920 x 1200 at 125 % = 1536 x 912 logical px with the taskbar: 1280 x 900 does not fit
        self.assertEqual(winframe.initial_geometry((1280, 900), (1536, 912)), (1280, 864, True))
        self.assertEqual(winframe.initial_geometry((1280, 900), (1280, 720)), (1232, 672, True))

    def test_normal_size_on_a_big_screen(self):
        self.assertEqual(winframe.initial_geometry((1280, 900), (2560, 1392)), (1280, 900, False))
        self.assertEqual(winframe.initial_geometry((1280, 900), None), (1280, 900, False))

    def test_theme_colors_follow_windows(self):
        with mock.patch.object(winframe, "system_dark", return_value=True):
            self.assertEqual(winframe.theme_colors(), winframe.DARK)
        with mock.patch.object(winframe, "system_dark", return_value=False):
            self.assertEqual(winframe.theme_colors(), winframe.LIGHT)

    def test_page_colours_match_the_style(self):
        css = (ROOT / "familyfilter" / "web" / "static" / "style.css").read_text(encoding="utf-8")
        light, dark = css.split("@media (prefers-color-scheme: dark)", 1)
        self.assertIn(f"--bg: {winframe.LIGHT[0]};", light)
        self.assertIn(f"--card: {winframe.LIGHT[1]};", light)
        self.assertIn(f"--bg: {winframe.DARK[0]};", dark)
        self.assertIn(f"--card: {winframe.DARK[1]};", dark)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_winforms_size_adds_a_title_bar(self):
        size = winframe.winforms_size(1000, 700, 0x00CF0000, 0)        # WS_OVERLAPPEDWINDOW
        self.assertIsNotNone(size)
        extra_w, extra_h = size[0] - 1000, size[1] - 700
        self.assertGreater(extra_w, 0)
        self.assertGreater(extra_h, extra_w)                            # the caption on top of the borders


class FakeUser32:
    def __init__(self, outer=(100, 50, 1650, 1222), client=(1532, 1163), zoomed=False, iconic=False):
        self.outer, self.client, self.zoomed, self.iconic = outer, client, zoomed, iconic

    def IsZoomed(self, _h):
        return self.zoomed

    def IsIconic(self, _h):
        return self.iconic

    def GetWindowRect(self, _h, ref):
        r = ref._obj
        r.left, r.top, r.right, r.bottom = self.outer
        return True

    def GetClientRect(self, _h, ref):
        r = ref._obj
        r.left, r.top, (r.right, r.bottom) = 0, 0, self.client
        return True

    def GetWindowLongW(self, _h, _index):
        return 0


class RestoredSizeTests(unittest.TestCase):
    """WinForms sets a restored window's size from its client size as if it had a Windows title bar."""

    def run_pos(self, cx, cy, flags=0, **user32):
        frame = winframe.Frame.__new__(winframe.Frame)
        frame.hwnd = 1
        pos = winframe.WINDOWPOS(cx=cx, cy=cy, flags=flags)
        with mock.patch.object(winframe, "_win32", return_value=(FakeUser32(**user32), None, None)), \
                mock.patch.object(winframe, "winforms_size", return_value=(1550, 1210)):
            frame._keep_restored_size(pos)
        return pos.cx, pos.cy

    def test_the_title_bar_height_is_not_added(self):
        self.assertEqual(self.run_pos(1550, 1210), (1550, 1172))       # the size Windows restored

    def test_other_sizes_are_kept(self):
        self.assertEqual(self.run_pos(1400, 900), (1400, 900))
        self.assertEqual(self.run_pos(1550, 1210, flags=winframe.SWP_NOSIZE), (1550, 1210))
        self.assertEqual(self.run_pos(1550, 1210, zoomed=True), (1550, 1210))
        self.assertEqual(self.run_pos(1550, 1210, iconic=True), (1550, 1210))


class DragRegionTests(unittest.TestCase):
    def fake_module(self):
        calls = []

        class EdgeChrome:
            def on_webview_ready(self, sender, args):
                calls.append(("original", sender.CoreWebView2.Settings.__dict__.get("IsNonClientRegionSupportEnabled")))

        module = types.ModuleType("webview.platforms.edgechromium")
        module.EdgeChrome = EdgeChrome
        return module, calls

    def patched(self, module):
        import webview.platforms
        return mock.patch.dict(sys.modules, {"webview.platforms.edgechromium": module}), \
            mock.patch.object(webview.platforms, "edgechromium", module, create=True)

    def test_enabled_before_the_first_page(self):
        module, calls = self.fake_module()
        results = []
        p1, p2 = self.patched(module)
        with p1, p2:
            self.assertTrue(winframe.patch_drag_regions(lambda edge, ok: results.append(ok)))
            self.assertTrue(winframe.patch_drag_regions(lambda edge, ok: results.append(ok)))   # once only
            settings = types.SimpleNamespace()
            sender = types.SimpleNamespace(CoreWebView2=types.SimpleNamespace(Settings=settings))
            module.EdgeChrome().on_webview_ready(sender, types.SimpleNamespace(IsSuccess=True))
        self.assertEqual(calls, [("original", True)])
        self.assertEqual(results, [True])

    def test_old_runtime_reports_failure(self):
        module, calls = self.fake_module()
        results = []

        class OldSettings:
            def __setattr__(self, name, value):
                raise RuntimeError("no ICoreWebView2Settings9")

        p1, p2 = self.patched(module)
        with p1, p2, self.assertLogs("familyfilter.winframe", "WARNING"):
            winframe.patch_drag_regions(lambda edge, ok: results.append(ok))
            sender = types.SimpleNamespace(CoreWebView2=types.SimpleNamespace(Settings=OldSettings()))
            module.EdgeChrome().on_webview_ready(sender, types.SimpleNamespace(IsSuccess=True))
        self.assertEqual(results, [False])
        self.assertEqual(len(calls), 1)                                 # pywebview's own start still runs


class FakeFrame:
    def __init__(self, active=True):
        self.active, self.drag, self.commands, self.uninstalled = active, None, [], 0

    def command(self, what):
        self.commands.append(what)
        return True

    def state(self):
        return "maximized"

    def uninstall(self):
        self.uninstalled += 1
        self.active = False


class DesktopWiringTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(desktop._frames.clear)
        self.api = desktop.DesktopApi("http://127.0.0.1:1", "tok")
        self.api._window = types.SimpleNamespace(uid="main")

    def test_window_buttons_reach_the_frame(self):
        frame = desktop._frames["main"] = FakeFrame()
        self.assertEqual(self.api.app_info()["frame"], "custom")
        self.assertTrue(self.api.win_minimize())
        self.assertTrue(self.api.win_toggle_maximize())
        self.assertTrue(self.api.win_close())
        self.assertEqual(self.api.win_state(), "maximized")
        self.assertEqual(frame.commands, ["minimize", "toggle", "close"])

    def test_without_own_title_bar(self):
        desktop._frames["main"] = FakeFrame(active=False)
        self.assertEqual(self.api.app_info()["frame"], "native")
        self.assertFalse(self.api.win_minimize())
        self.assertFalse(self.api.win_close())
        self.assertEqual(self.api.win_state(), "")
        desktop._frames.clear()
        self.assertEqual(self.api.app_info()["frame"], "native")

    def test_no_drag_regions_gives_the_windows_title_bar_back(self):
        frame = desktop._frames["main"] = FakeFrame()
        edge = types.SimpleNamespace(pywebview_window=types.SimpleNamespace(uid="main"))
        desktop._drag_result(edge, True)
        self.assertEqual((frame.drag, frame.uninstalled), (True, 0))
        desktop._drag_result(edge, False)
        self.assertEqual((frame.drag, frame.uninstalled), (False, 1))
        desktop._drag_result(types.SimpleNamespace(pywebview_window=types.SimpleNamespace(uid="other")), False)
        self.assertEqual(frame.uninstalled, 1)

    def test_drag_regions_only_for_webview2(self):
        with mock.patch.object(desktop.winframe, "patch_drag_regions") as patch:
            desktop._on_initialized("mshtml")
            patch.assert_not_called()
            desktop._on_initialized("edgechromium")
            patch.assert_called_once_with(desktop._drag_result)

    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_install_frame_keeps_installed_frames_only(self):
        window = types.SimpleNamespace(uid="main", native=None)
        for result, kept in ((True, True), (False, False)):
            desktop._frames.clear()
            with mock.patch.object(desktop.winframe, "Frame") as cls:
                cls.return_value.install.return_value = result
                desktop._install_frame(window)
            self.assertEqual("main" in desktop._frames, kept)
        desktop._frames.clear()
        with mock.patch.object(desktop.winframe, "Frame", side_effect=RuntimeError("no form")), \
                self.assertLogs("familyfilter.desktop", "ERROR"):
            desktop._install_frame(window)
        self.assertEqual(desktop._frames, {})

    def test_relayout_after_a_restore(self):
        actions = []
        form = mock.Mock()
        form.BeginInvoke.side_effect = lambda action: actions.append(action)
        fake_system = types.ModuleType("System")
        fake_system.Action = lambda fn: fn
        with mock.patch.dict(sys.modules, {"System": fake_system}):
            desktop._relayout(types.SimpleNamespace(native=form))
        self.assertEqual(len(actions), 1)
        actions[0]()
        form.PerformLayout.assert_called_once_with()
        desktop._relayout(types.SimpleNamespace(native=None))           # no form: nothing to do


class WindowsCommandTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows")
    def test_commands_are_window_messages(self):
        frame = winframe.Frame.__new__(winframe.Frame)
        frame.hwnd = 1234
        posted = []
        user32 = types.SimpleNamespace(IsZoomed=lambda h: True, IsIconic=lambda h: False,
                                       PostMessageW=lambda *a: posted.append(a) or 1)
        with mock.patch.object(winframe, "_win32", return_value=(user32, None, None)):
            self.assertTrue(frame.command("minimize"))
            self.assertTrue(frame.command("toggle"))                    # maximized: restore
            self.assertTrue(frame.command("close"))
            self.assertFalse(frame.command("explode"))
            self.assertEqual(frame.state(), "maximized")
        self.assertEqual([a[2] for a in posted], [winframe.SC_MINIMIZE, winframe.SC_RESTORE, winframe.SC_CLOSE])
        self.assertTrue(all(a[1] == winframe.WM_SYSCOMMAND for a in posted))


if __name__ == "__main__":
    unittest.main()
