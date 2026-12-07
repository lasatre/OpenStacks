"""Windows-only helpers for the manager's custom title bar (NOTES 10ap.2).

The window keeps its normal styles (WS_CAPTION | WS_THICKFRAME | min/max boxes), so Windows
still provides edge resize, Aero Snap, the min/max/restore animations and the system menu.
Only the *visible* frame is removed: WM_NCCALCSIZE makes the client area the whole window and
WM_NCHITTEST says which parts are resize border / caption. DWM keeps drawing the shadow, the
Windows 11 rounded corners and the 1 px border. Nothing here is imported off Windows.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

assert sys.platform == "win32"

WM_NCCALCSIZE, WM_NCHITTEST = 0x0083, 0x0084
HTCLIENT, HTCAPTION = 1, 2
HTLEFT, HTRIGHT, HTTOP, HTTOPLEFT, HTTOPRIGHT = 10, 11, 12, 13, 14
HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT = 15, 16, 17
SM_CXSIZEFRAME, SM_CYSIZEFRAME, SM_CXPADDEDBORDER = 32, 33, 92

u32 = ctypes.windll.user32
dwm = ctypes.windll.dwmapi
shell = ctypes.windll.shell32


class MARGINS(ctypes.Structure):
    _fields_ = [(n, ctypes.c_int) for n in ("left", "right", "top", "bottom")]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


class APPBARDATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT), ("rc", wintypes.RECT), ("lParam", wintypes.LPARAM)]


def _dpi(hwnd: int) -> int:
    try:
        return u32.GetDpiForWindow(hwnd) or 96
    except (AttributeError, OSError):
        return 96


def _metric(i: int, dpi: int) -> int:
    try:
        return u32.GetSystemMetricsForDpi(i, dpi)
    except (AttributeError, OSError):
        return u32.GetSystemMetrics(i)


def border_px(hwnd: int) -> int:
    dpi = _dpi(hwnd)
    return _metric(SM_CXSIZEFRAME, dpi) + _metric(SM_CXPADDEDBORDER, dpi)


def _autohide_taskbar() -> bool:
    abd = APPBARDATA()
    abd.cbSize = ctypes.sizeof(abd)
    return bool(shell.SHAppBarMessage(4, ctypes.byref(abd)) & 1)      # ABM_GETSTATE, ABS_AUTOHIDE


def handle(win, addr: int, title_bar=None, resizable: bool = True):
    """nativeEvent body: (handled, result) or None to leave the message to Qt. `title_bar`
    defaults to win.title_bar; resizable=False (dialogs) gives no resize border."""
    msg = wintypes.MSG.from_address(addr)
    if msg.message == WM_NCCALCSIZE and msg.wParam:
        hwnd = msg.hWnd
        if u32.IsZoomed(hwnd):
            # maximized: the window is placed beyond the monitor by the frame thickness; use
            # the monitor's work area instead (and leave 1 px for an auto-hide taskbar)
            rc = ctypes.cast(msg.lParam, ctypes.POINTER(wintypes.RECT)).contents
            mon = u32.MonitorFromWindow(hwnd, 2)                      # MONITOR_DEFAULTTONEAREST
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(mi)
            if u32.GetMonitorInfoW(mon, ctypes.byref(mi)):
                rc.left, rc.top, rc.right, rc.bottom = (mi.rcWork.left, mi.rcWork.top,
                                                        mi.rcWork.right, mi.rcWork.bottom)
                if _autohide_taskbar():
                    rc.bottom -= 1
        return True, 0
    if msg.message == WM_NCHITTEST:
        return True, _hit(win, msg.hWnd, msg.lParam, title_bar or win.title_bar, resizable)
    return None


def _hit(win, hwnd: int, lparam: int, tb, resizable: bool = True) -> int:
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QToolButton
    x = ctypes.c_short(lparam & 0xFFFF).value
    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
    rc = wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(rc))
    lx, ly, w, h = x - rc.left, y - rc.top, rc.right - rc.left, rc.bottom - rc.top
    if resizable and not u32.IsZoomed(hwnd):
        # a window with a native child (the player's Android screen) says how wide its own
        # margin is: the child would swallow the hit test over the standard border
        b = int(round(getattr(win, "chrome_border", 0) * (win.devicePixelRatioF() or 1)))             or border_px(hwnd)
        left, right, top, bottom = lx < b, lx >= w - b, ly < b, ly >= h - b
        code = {(1, 0, 1, 0): HTTOPLEFT, (0, 1, 1, 0): HTTOPRIGHT, (1, 0, 0, 1): HTBOTTOMLEFT,
                (0, 1, 0, 1): HTBOTTOMRIGHT, (1, 0, 0, 0): HTLEFT, (0, 1, 0, 0): HTRIGHT,
                (0, 0, 1, 0): HTTOP, (0, 0, 0, 1): HTBOTTOM}.get(
                    (int(left), int(right), int(top), int(bottom)))
        if code:
            return code
    dpr = win.devicePixelRatioF() or 1.0
    child = win.childAt(QPoint(int(lx / dpr), int(ly / dpr)))
    if child is not None and (child is tb or tb.isAncestorOf(child)) \
            and not isinstance(child, QToolButton):
        return HTCAPTION
    return HTCLIENT


def refresh_frame(hwnd: int) -> None:
    """Make Windows re-run WM_NCCALCSIZE (SWP_FRAMECHANGED)."""
    u32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0010 | 0x0020)


def apply_dwm(hwnd: int, dark: bool, border_rgb: tuple[int, int, int]) -> None:
    """Shadow (1 px of extended frame), Windows 11 round corners, dark title colours and a
    border in the theme colour. Failures (Windows 10: unknown attributes) are ignored."""
    try:
        m = MARGINS(0, 0, 1, 0)
        dwm.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m))
        for attr, val in ((33, 2), (20, int(dark))):
            v = ctypes.c_int(val)
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(v), 4)
        r, g, b = border_rgb
        v = ctypes.c_uint(r | (g << 8) | (b << 16))
        dwm.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(v), 4)
    except (OSError, AttributeError):
        pass


from PySide6.QtCore import QAbstractNativeEventFilter          # noqa: E402


class DialogNativeFilter(QAbstractNativeEventFilter):
    """The same frame hiding for framed dialogs (theme.Framer): they are found by window handle."""

    def __init__(self, framer):
        super().__init__()
        self.framer = framer

    def nativeEventFilter(self, event_type, message):
        try:
            if bytes(event_type) != b"windows_generic_MSG":
                return False, 0
            addr = int(message)
            m = wintypes.MSG.from_address(addr)
            if m.message not in (WM_NCCALCSIZE, WM_NCHITTEST):
                return False, 0
            d = self.framer.hwnds.get(m.hWnd)
            if d is None:
                return False, 0
            tb = getattr(d, "_title_bar", None)
            if tb is None:
                return False, 0
            r = handle(d, addr, tb, resizable=False)
            return r if r is not None else (False, 0)
        except (RuntimeError, ValueError):                     # a dialog being destroyed
            return False, 0
