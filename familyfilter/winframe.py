"""Family Film's own title bar on Windows (desktop.py). The page draws the title bar in the program's
design - the logo and name, the language and settings buttons and the minimize / maximize / close
buttons - and Windows keeps everything else of a normal window: resizing at every edge, Aero Snap,
the taskbar, Alt+F4, Win+arrow keys and the system menu.

* The window keeps its normal resizable frame; WM_NCCALCSIZE gives the caption's place to the client
  area (the page), so Windows draws no title bar. The left, right and bottom resize borders stay as
  they are (outside the visible window on Windows 10 and 11).
* The page marks its title bar ``app-region: drag``; WebView2's non-client region support
  (``IsNonClientRegionSupportEnabled``, WebView2 runtime 123 and later) makes it behave like a title
  bar: dragging moves the window, a double click maximizes it, a right click opens the system menu,
  and its top few pixels resize the window (WebView2 answers HTTOP there, like a Windows title bar).
* Without that support (an old WebView2 runtime) the window goes back to the normal Windows title bar
  (:meth:`Frame.uninstall`), so it can always be moved.
"""
from __future__ import annotations

import ctypes
import logging
import os
from ctypes import wintypes

log = logging.getLogger("familyfilter.winframe")

WM_WINDOWPOSCHANGING = 0x0046
WM_NCCALCSIZE = 0x0083
WM_SYSCOMMAND = 0x0112
WM_SIZING = 0x0214
WM_EXITSIZEMOVE = 0x0232
GWL_STYLE, GWL_EXSTYLE = -16, -20
SC_MINIMIZE, SC_MAXIMIZE, SC_CLOSE, SC_RESTORE = 0xF020, 0xF030, 0xF060, 0xF120
SM_CYSIZEFRAME, SM_CXPADDEDBORDER = 33, 92
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
SPI_GETWORKAREA = 0x30
ABM_GETSTATE, ABS_AUTOHIDE = 4, 1
SUBCLASS_ID = 0x4646      # "FF"

# the page's colours (style.css): (page --bg, title bar --card) for the light and the dark theme
LIGHT = ("#f2f7f7", "#ffffff")
DARK = ("#0b1416", "#122023")

LRESULT = ctypes.c_ssize_t
SUBCLASSPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
                                  ctypes.c_size_t, ctypes.c_size_t)


class NCCALCSIZE_PARAMS(ctypes.Structure):
    _fields_ = [("rgrc", wintypes.RECT * 3), ("lppos", ctypes.c_void_p)]


class WINDOWPOS(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("hwndInsertAfter", wintypes.HWND), ("x", ctypes.c_int), ("y", ctypes.c_int),
                ("cx", ctypes.c_int), ("cy", ctypes.c_int), ("flags", wintypes.UINT)]


class APPBARDATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT), ("rc", wintypes.RECT), ("lParam", wintypes.LPARAM)]


_dlls = None


def _win32():
    """(user32, comctl32, shell32) with the signatures used here (own instances: other modules keep theirs)."""
    global _dlls
    if _dlls is None:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t, ctypes.c_size_t]
        comctl32.SetWindowSubclass.restype = wintypes.BOOL
        comctl32.RemoveWindowSubclass.argtypes = [wintypes.HWND, SUBCLASSPROC, ctypes.c_size_t]
        comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
        comctl32.DefSubclassProc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        comctl32.DefSubclassProc.restype = LRESULT
        for name in ("IsZoomed", "IsIconic"):
            getattr(user32, name).argtypes = [wintypes.HWND]
        try:                                           # Windows 10 1607 and later (else: _scale / _metric fall back)
            user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
        except AttributeError:
            pass
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.AdjustWindowRectEx.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD, wintypes.BOOL,
                                              wintypes.DWORD]
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, wintypes.UINT]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, ctypes.POINTER(APPBARDATA)]
        shell32.SHAppBarMessage.restype = ctypes.c_size_t
        _dlls = (user32, comctl32, shell32)
    return _dlls


# ----------------------------------------------------------------------------- helpers (no window)

def system_dark() -> bool:
    """Windows apps use the dark theme (Settings > Personalization > Colors)."""
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except (OSError, ValueError):
        return False


def theme_colors() -> tuple[str, str]:
    """(page background, title bar) of the current Windows theme: the window's colours before the page
    paints (no white flash in the dark theme)."""
    return DARK if system_dark() else LIGHT


def work_area() -> tuple[int, int] | None:
    """Size of the primary screen's work area (without the taskbar) in logical pixels (96 dpi).
    The process is made DPI aware first (pywebview does the same when the window opens)."""
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetProcessDPIAware()
        rect = wintypes.RECT()
        if not user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
            return None
        try:
            dpi = user32.GetDpiForSystem() or 96
        except AttributeError:                       # before Windows 10
            dpi = 96
        scale = dpi / 96
        return int((rect.right - rect.left) / scale), int((rect.bottom - rect.top) / scale)
    except OSError:
        return None


def initial_geometry(size: tuple[int, int], area: tuple[int, int] | None, margin: int = 48) -> tuple[int, int, bool]:
    """(width, height, maximized) of the first window, in logical pixels: ``size`` when the work area has
    room for it with ``margin`` to spare, else maximized (the size it restores to then fits the screen)."""
    if not area:
        return size[0], size[1], False
    aw, ah = area
    width = min(size[0], max(640, aw - margin))
    height = min(size[1], max(480, ah - margin))
    return width, height, aw < size[0] + margin or ah < size[1] + margin


def winforms_size(client_w: int, client_h: int, style: int, exstyle: int) -> tuple[int, int] | None:
    """The window size WinForms derives from a client size (Form.SizeFromClientSize: AdjustWindowRectEx
    with the window's styles - a Windows title bar included)."""
    rect = wintypes.RECT(0, 0, client_w, client_h)
    if not _win32()[0].AdjustWindowRectEx(ctypes.byref(rect), style & 0xFFFFFFFF, False, exstyle & 0xFFFFFFFF):
        return None
    return rect.right - rect.left, rect.bottom - rect.top


# ----------------------------------------------------------------------------- the window

class Frame:
    """The program's own title bar on one pywebview window (WinForms). Create and :meth:`install` it on
    the window's UI thread (pywebview's ``before_show`` event); the other methods work from any thread."""

    def __init__(self, window):
        self.window = window
        self.form = window.native
        self.hwnd = int(self.form.Handle.ToInt64())
        self._proc = SUBCLASSPROC(self._wndproc)       # kept: Windows calls it as long as the window lives
        self.active = False
        self.drag = None                               # WebView2 drag regions: None = not known yet
        self._resizing = False                         # the user drags a border (WM_SIZING .. WM_EXITSIZEMOVE)

    # -- window procedure (UI thread)
    def _scale(self) -> float:
        try:
            return (_win32()[0].GetDpiForWindow(self.hwnd) or 96) / 96
        except (AttributeError, OSError):
            return 1.0

    def _metric(self, index: int) -> int:
        user32 = _win32()[0]
        try:
            return user32.GetSystemMetricsForDpi(index, round(96 * self._scale()))
        except AttributeError:
            return user32.GetSystemMetrics(index)

    def _frame(self) -> int:
        """Thickness of the resize border: how far a maximized window reaches past the screen's edges."""
        return self._metric(SM_CYSIZEFRAME) + self._metric(SM_CXPADDEDBORDER)

    @staticmethod
    def _taskbar_autohide() -> bool:
        data = APPBARDATA(cbSize=ctypes.sizeof(APPBARDATA))
        return bool(_win32()[2].SHAppBarMessage(ABM_GETSTATE, ctypes.byref(data)) & ABS_AUTOHIDE)

    def _wndproc(self, hwnd, msg, wparam, lparam, _id, _data):
        user32, comctl32, _ = _win32()
        try:
            if self.active and msg == WM_NCCALCSIZE and wparam:
                params = NCCALCSIZE_PARAMS.from_address(lparam)
                top = params.rgrc[0].top
                comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)     # the normal frame: borders + caption
                if user32.IsZoomed(hwnd):
                    top += self._frame()                                 # a maximized window overhangs the screen
                    if self._taskbar_autohide():
                        params.rgrc[0].bottom -= 2                       # the hidden taskbar can still slide in
                params.rgrc[0].top = top                                 # no caption
                return 0
            if msg == WM_SIZING:
                self._resizing = True
            elif msg == WM_EXITSIZEMOVE:
                self._resizing = False
            elif self.active and msg == WM_WINDOWPOSCHANGING and not self._resizing:
                self._keep_restored_size(WINDOWPOS.from_address(lparam))
        except Exception:  # noqa: BLE001 - an error must never leave the window procedure
            log.exception("title bar message %#x", msg)
        return comctl32.DefSubclassProc(hwnd, msg, wparam, lparam)

    def _keep_restored_size(self, pos) -> None:
        """WinForms remembers the client size when the window is maximized or minimized and, back to
        normal, sets the window size from it as if the window had a Windows title bar - each time the
        window would grow by the caption's height. That size (the client size through
        AdjustWindowRectEx) is turned back into the size Windows restored."""
        user32 = _win32()[0]
        if pos.flags & SWP_NOSIZE or user32.IsZoomed(self.hwnd) or user32.IsIconic(self.hwnd):
            return
        outer, client = wintypes.RECT(), wintypes.RECT()
        user32.GetWindowRect(self.hwnd, ctypes.byref(outer))
        user32.GetClientRect(self.hwnd, ctypes.byref(client))
        size = (outer.right - outer.left, outer.bottom - outer.top)
        guess = winforms_size(client.right, client.bottom, user32.GetWindowLongW(self.hwnd, GWL_STYLE),
                              user32.GetWindowLongW(self.hwnd, GWL_EXSTYLE))
        if guess != size and (pos.cx, pos.cy) == guess:
            pos.cx, pos.cy = size

    def _frame_changed(self) -> None:
        _win32()[0].SetWindowPos(self.hwnd, None, 0, 0, 0, 0,
                                 SWP_FRAMECHANGED | SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    def install(self) -> bool:
        """Hide the Windows title bar (UI thread, before the window is shown). False: the window keeps it."""
        if not _win32()[1].SetWindowSubclass(self.hwnd, self._proc, SUBCLASS_ID, 0):
            log.warning("title bar: SetWindowSubclass failed (%s)", ctypes.get_last_error())
            return False
        self.active = True
        from System.Windows.Forms import FormWindowState
        # a window that opens maximized gets its new frame when it is maximized; a frame change before
        # that would make WinForms forget the pending "maximized" (it reads the hidden window's state)
        if self.form.WindowState != FormWindowState.Maximized:
            self._frame_changed()
        log.info("own title bar on window %#x", self.hwnd)
        return True

    def uninstall(self) -> None:
        """Back to the normal Windows title bar (UI thread)."""
        if not self.active:
            return
        self.active = False
        _win32()[1].RemoveWindowSubclass(self.hwnd, self._proc, SUBCLASS_ID)
        self._frame_changed()
        log.info("window %#x: back to the Windows title bar", self.hwnd)

    # -- any thread
    def command(self, what: str) -> bool:
        """"minimize", "toggle" (maximize / restore) or "close" - as the Windows title bar buttons do
        (closing asks first while a job runs: the window's closing event)."""
        user32 = _win32()[0]
        if what == "toggle":
            sc = SC_RESTORE if user32.IsZoomed(self.hwnd) else SC_MAXIMIZE
        else:
            sc = {"minimize": SC_MINIMIZE, "close": SC_CLOSE}.get(what)
        if sc is None:
            return False
        return bool(user32.PostMessageW(self.hwnd, WM_SYSCOMMAND, sc, 0))

    def state(self) -> str:
        user32 = _win32()[0]
        return "maximized" if user32.IsZoomed(self.hwnd) else "minimized" if user32.IsIconic(self.hwnd) else "normal"


# ----------------------------------------------------------------------------- WebView2 drag regions

def patch_drag_regions(on_result) -> bool:
    """Make every program window's WebView2 honour the CSS ``app-region`` of its page: pywebview's
    ``EdgeChrome.on_webview_ready`` sets ``IsNonClientRegionSupportEnabled`` first (before the first
    page; the setting counts from the next navigation). ``on_result(edge, ok)`` is called on the UI
    thread for every window (``edge.pywebview_window``). Call after pywebview loaded its WebView2
    module (pywebview's ``initialized`` event). False: pywebview has no such method."""
    try:
        from webview.platforms import edgechromium
    except Exception as exc:  # noqa: BLE001 - another renderer
        log.warning("drag regions: %r", exc)
        return False
    cls = getattr(edgechromium, "EdgeChrome", None)
    original = getattr(cls, "on_webview_ready", None)
    if original is None:
        return False
    if getattr(original, "_ff_drag", False):
        return True

    def on_webview_ready(self, sender, args):
        ok = False
        try:
            if args.IsSuccess:
                sender.CoreWebView2.Settings.IsNonClientRegionSupportEnabled = True
                ok = True
        except Exception as exc:  # noqa: BLE001 - WebView2 runtime older than 123
            log.warning("WebView2 drag regions not available: %r", exc)
        try:
            on_result(self, ok)
        except Exception:  # noqa: BLE001
            log.exception("drag regions callback")
        return original(self, sender, args)

    on_webview_ready._ff_drag = True
    cls.on_webview_ready = on_webview_ready
    return True
