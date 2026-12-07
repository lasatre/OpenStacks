"""OpenStacks player window shell.

A QMainWindow with:
  * a closable QTabWidget of PlayerPane (one per instance),
  * a shared vertical sidebar toolbar (BlueStacks-style) on the right,
  * a status bar showing instance / adb / input state of the current pane.

Each PlayerPane holds a nested QTabWidget:
    Screen       - the RFB/VNC display (empty until the GL route lands; see
                   README - the guest boots headless for now)
    Console      - live tail of logs/<name>.serial.log (the QEMU -serial
                   boot console: this is the real boot-progress signal)
    Diagnostics  - live tail of logs/<name>.qemu.log filtered to the
                   [gr_render]/[bstvmsg]/[vmmdev]-style debug counters

The control plane surfaced in the status bar is a per-instance STATE model
(adb.py BootState):
    stopped -> starting -> adb-online -> ready
with offline / unauthorized surfaced verbatim when adbd misbehaves. A
BootStateWatch worker thread polls `adb devices` + `getprop sys.boot_completed`
through a connect-with-retry loop, so the GUI never blocks on adb.

Sidebar actions (shared across tabs, act on the current pane):
    Rotate, Keymap, Screenshot, Install APK, Multi-touch, Input: VNC/ADB.

Run via:
    python -m openstacks.player        (opens the manager + player shell)
    python run_player.py               (same, from the repo root)
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QCursor, QIcon, QKeySequence
from PySide6.QtWidgets import (QFileDialog, QInputDialog, QFrame, QHBoxLayout, QLabel, QMainWindow,
                               QMenu, QMessageBox, QSlider,
                               QPushButton, QScrollArea, QTabWidget, QToolButton,
                               QToolBar, QVBoxLayout, QWidget)

from .adb import Adb, AdbError, BootState
from .chrome import ChromeMixin, PlayerTitleBar
from .config import Instance, REPO_ROOT, Store
from .console import ConsolePane
from .notify import NotificationWatch, describe, notifier
from .display import (AdbInputBridge, InputBridge, InputWorker, VncDisplay,
                      VncInputBridge)
from .qemu_engine import ENGINE as qemu_engine
from .vnc import VncClientThread


class BootStateWatch(QThread):
    """Background probe thread: per-instance boot state for the status bar.

    Every poll cycle does one `adb devices` (+ one `adb connect` on the way)
    plus a `getprop sys.boot_completed` shell once the device is online - all
    blocking subprocess work happens here, never on the GUI thread.
    """

    stateUpdated = Signal(str, str)     # BootState.value, human detail

    def __init__(self, adb: Adb, is_running=None, poll_s: float = 2.0,
                 parent=None):
        super().__init__(parent)
        self.adb = adb
        self._is_running = is_running or (lambda: False)
        self.poll_s = poll_s
        self._stop = False
        self._last: tuple[str, str] = ("", "")

    def run(self) -> None:
        while not self._stop:
            state, detail = self._probe()
            if (state, detail) != self._last:
                self._last = (state, detail)
                self.stateUpdated.emit(state, detail)
            self._sleep()
        # final flush so a stop shows as STOPPED promptly
        state, detail = self._probe(budget=0)
        if state != self._last[0]:
            self.stateUpdated.emit(state, detail)

    def _probe(self, budget: float | None = None) -> tuple[str, str]:
        """snapshot() never raises; probe hiccups degrade to a status."""
        running = bool(self._is_running())
        try:
            state, detail = self.adb.snapshot(running)
        except Exception as e:                     # paranoia: adb.py is Qt-free
            state, detail = BootState.STARTING.value, f"probe error: {e}"
        return state.value, detail

    def _sleep(self) -> None:
        for _ in range(max(1, int(self.poll_s * 10))):
            if self._stop:
                return
            time.sleep(0.1)

    def stop(self) -> None:
        self._stop = True
        if self.isRunning():
            self.wait(3000)


# -- Windows messages from/for the native screen ------------------------------------------
# Files dropped on the native screen arrive from QEMU (gr_render.c) as WM_COPYDATA
# (dwData 'OSTD', UTF-16 paths joined by '\n'); WM_SIZING keeps the pop-out proportional.
_WM_COPYDATA, _WM_SIZING, _WM_ENTERSIZEMOVE, _WM_EXITSIZEMOVE = 0x004A, 0x0214, 0x0231, 0x0232
_DROP_MAGIC = 0x4F535444


def _win_msg(message):
    if sys.platform != "win32":
        return None
    from ctypes import wintypes
    return wintypes.MSG.from_address(int(message))


def _sizing_by_mouse(hwnd: int) -> bool:
    """WM_ENTERSIZEMOVE: is this a resize from a border (not a move by the caption)? The
    window's own hit test at the cursor says (HTLEFT .. HTBOTTOMRIGHT). WM_SIZING, one mouse
    step later, catches the rest (keyboard sizing)."""
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    pt = wintypes.POINT()
    if not u32.GetCursorPos(ctypes.byref(pt)):
        return False
    lp = ((pt.y & 0xFFFF) << 16) | (pt.x & 0xFFFF)
    return 10 <= u32.SendMessageW(wintypes.HWND(hwnd), 0x0084, 0, wintypes.LPARAM(lp)) <= 17


def _size_loop(display, on: bool) -> None:
    """Tell a native display that Windows' size loop starts (first WM_SIZING) or ended
    (WM_EXITSIZEMOVE); see NativeDisplay.size_loop. Other displays (VNC) have nothing to do."""
    f = getattr(display, "size_loop", None)
    if f is not None:
        f(on)


def _dropped_paths(msg) -> Optional[list[str]]:
    """Paths from a QEMU drop message, else None."""
    if msg is None or msg.message != _WM_COPYDATA or not msg.lParam:
        return None

    class COPYDATA(ctypes.Structure):
        _fields_ = [("dwData", ctypes.c_size_t), ("cbData", ctypes.c_uint32),
                    ("lpData", ctypes.c_void_p)]
    cds = COPYDATA.from_address(msg.lParam)
    if cds.dwData != _DROP_MAGIC or not cds.lpData:
        return None
    return [p for p in ctypes.wstring_at(cds.lpData, cds.cbData // 2).split("\n") if p]


def snap_target(aw: int, ah: int, last: Optional[tuple[int, int]], gw: int, gh: int,
                min_w: int = 0) -> tuple[int, int]:
    """Linux aspect snap (no WM_SIZING): the screen area size aw x ah brought to gw:gh. The
    side the user changed most since `last` (the size the previous snap left; None = none yet)
    drives, except that a window the user made smaller (both sides) never gets a side bigger
    than asked: with a portrait guest the window's minimum width keeps the width from following
    a shrinking height, and the width-driven size put a window dragged down to 400 px back at
    950 px (10an). The other side then drives. min_w: the narrowest area the window allows; a
    narrower target is clamped to it (pillarbox strips), so what the caller records as `last`
    is the size the window really gets, and an unchanged size is left alone."""
    if last is not None and (aw, ah) == tuple(last):
        return aw, ah
    last = last or (aw, ah)
    dw, dh = aw - last[0], ah - last[1]
    by_w = (aw, round(aw * gh / gw))
    by_h = (round(ah * gw / gh), ah)
    pick = by_w if abs(dw) >= abs(dh) else by_h
    if dw < 0 and dh < 0 and (pick[0] > aw or pick[1] > ah):
        pick = by_h if pick is by_w else by_w     # made smaller: no side ends up bigger
    return max(pick[0], min_w), pick[1]


def _keep_aspect(msg, hwnd: int, aw: int, ah: int, extra_w: int = 0, extra_h: int = 0,
                 min_ch: int = 0, min_cw: int = 0) -> bool:
    """WM_SIZING: adjust the dragged window rect so its client area minus extra_w x extra_h
    (physical px of tabs, side bar, status bar around the Android screen) stays aw:ah. min_ch:
    the smallest height that area can get (the window's minimum size), physical px; a width
    that would need less becomes height-driven at that height, so the aspect still holds.
    min_cw: the smallest width of that area; its height at the guest's aspect counts as a
    minimum height too, so a portrait screen is never narrower than the window allows (which
    would pillarbox it)."""
    if msg is None or msg.message != _WM_SIZING or aw <= 0 or ah <= 0:
        return False
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    wr, cr = wintypes.RECT(), wintypes.RECT()
    u32.GetWindowRect(hwnd, ctypes.byref(wr))
    u32.GetClientRect(hwnd, ctypes.byref(cr))
    fw = (wr.right - wr.left) - cr.right + extra_w     # frame + caption (+ chrome), physical px
    fh = (wr.bottom - wr.top) - cr.bottom + extra_h
    r = wintypes.RECT.from_address(msg.lParam)
    cw, ch = (r.right - r.left) - fw, (r.bottom - r.top) - fh
    edge = msg.wParam                                  # WMSZ_LEFT=1 .. BOTTOMRIGHT=8

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
    mi = MONITORINFO(ctypes.sizeof(MONITORINFO))
    u32.MonitorFromWindow.restype = ctypes.c_void_p
    u32.GetMonitorInfoW(ctypes.c_void_p(u32.MonitorFromWindow(hwnd, 2)), ctypes.byref(mi))
    max_ch = (mi.rcWork.bottom - mi.rcWork.top) - fh   # client may not outgrow the desktop
    if min_cw > 0:
        min_ch = max(min_ch, round(min_cw * ah / aw))
    if max_ch > 0:
        min_ch = min(min_ch, max_ch)                   # never more than the desktop holds
    capped = edge not in (3, 6) and max_ch > 0 and round(cw * ah / aw) > max_ch
    floor = 0 < max_ch and min_ch > 0 and round((cw if edge not in (3, 6) else ch * aw / ah)
                                                 * ah / aw) < min_ch
    if edge in (3, 6) or capped or floor:
        # height-driven: top/bottom edges, or a width that would outgrow the desktop
        ch = max_ch if capped else (min(ch, max_ch) if max_ch > 0 else ch)
        if floor:                                      # or one below the window's minimum
            ch = min_ch
        nw = round(ch * aw / ah) + fw
        if edge in (1, 4, 7):                          # dragging a left edge: keep the right
            r.left = r.right - nw
        else:
            r.right = r.left + nw
        if edge in (3, 4, 5):                          # a top edge moves the top, else the bottom
            r.top = r.bottom - (ch + fh)
        else:
            r.bottom = r.top + ch + fh
    else:                                              # sides and corners: height follows
        nh = round(cw * ah / aw) + fh
        if edge in (4, 5):                             # top corners move the top edge
            r.top = r.bottom - nh
        else:
            r.bottom = r.top + nh
    return True


class ScreenWindow(QWidget):
    """The Android screen alone in its own window (Pop Out). Closing it puts
    the screen back into the player's Screen tab; the instance keeps running."""

    def __init__(self, pane: "PlayerPane"):
        super().__init__(None, Qt.Window)
        self.pane = pane
        self.setWindowTitle(f"{pane.inst.name} - OpenStacks")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self._returning = False
        # the player's pop-out shortcut also brings the screen back from here
        dock = QAction(self)
        dock.setShortcut(QKeySequence("Ctrl+Shift+P"))
        dock.setShortcutContext(Qt.WindowShortcut)
        dock.triggered.connect(lambda: self.pane.dock_screen())
        self.addAction(dock)

    def fit(self, w: int, h: int) -> None:
        """Size the window to the screen's aspect (max ~85% of the desktop)."""
        avail = self.screen().availableGeometry() if self.screen() else None
        mw = int(avail.width() * 0.85) if avail else 1500
        mh = int(avail.height() * 0.85) if avail else 860
        scale = min(1.0, mw / max(w, 1), mh / max(h, 1))
        self.resize(int(w * scale), int(h * scale))

    def nativeEvent(self, event_type, message):
        # Only look at our two messages, and never touch winId() here: this also runs
        # while the native window is being created, and winId() would re-enter creation.
        msg = _win_msg(message)
        if msg is not None and msg.message == _WM_COPYDATA:
            paths = _dropped_paths(msg)
            if paths:
                self.pane.drop_files(paths)
                return True, 1
        elif msg is not None and msg.message == _WM_EXITSIZEMOVE:
            _size_loop(self.pane.display, False)
        elif msg is not None and msg.message == _WM_ENTERSIZEMOVE:
            if _sizing_by_mouse(int(msg.hWnd)):       # before the first step, not after it
                _size_loop(self.pane.display, True)
        elif msg is not None and msg.message == _WM_SIZING:
            _size_loop(self.pane.display, True)      # picture held while the edge is dragged
            # always proportional, like BlueStacks (maximized: letterboxed in the window colour)
            if _keep_aspect(msg, int(msg.hWnd), *self.pane._screen_size()):
                return True, 1
        return super().nativeEvent(event_type, message)

    def closeEvent(self, ev) -> None:
        if not self._returning:
            self.pane.dock_screen()
        super().closeEvent(ev)


class PlayerPane(QWidget):
    """One instance's screen + its private bridges/threads."""

    statusChanged = Signal(str)
    micChanged = Signal(bool, bool)       # (microphone enabled, guest is recording)
    gamepadChanged = Signal()             # where the gamepads go changed (rail tooltip)
    camChanged = Signal()                 # camera setting / in-use state changed
    _camResult = Signal(object)           # poll thread -> GUI thread (dict or None)
    _micResult = Signal(object)           # poll thread -> GUI thread (dict or None)
    _micFailed = Signal(str)              # set-microphone worker -> GUI thread

    def __init__(self, inst: Instance, store: Store, parent=None):
        super().__init__(parent)
        self.inst = inst
        self.store = store
        self.adb = Adb(port=inst.adb_port,
                       adb_path=store.global_settings.resolved_adb_path() or None)

        self.vnc_thread: Optional[VncClientThread] = None
        self.input_worker = InputWorker(lambda: self.input_bridge)

        # bridges: primary = QEMU VNC (same RFB socket); option = adb pip-through
        self.vnc_input = VncInputBridge(lambda: self.vnc_thread)
        self.adb_input = AdbInputBridge(lambda: self.adb,
                                        on_error=self._on_input_error)
        self.input_bridge: InputBridge = self.vnc_input   # current mode

        self.native = getattr(inst, "display", "native") == "native"
        if self.native:
            # Phase-75: the renderer window itself (GPU present, input direct)
            from .native import NativeDisplay
            self.display = NativeDisplay(lambda: qemu_engine.pid(self.inst),
                                         aspect=inst.res_wh(), parent=self)
        else:
            self.display = VncDisplay(
                parent=self,
                input_provider=lambda: self.input_bridge,
                bridge_mode_provider=lambda: "adb" if self.input_bridge is self.adb_input else "vnc",
            )

        # nested pane tabs: Screen / Console / Diagnostics
        self.tabs = QTabWidget(self)
        self.tabs.addTab(self.display, "Screen")
        self.screen_window: Optional[ScreenWindow] = None
        self._screen_placeholder: Optional[QWidget] = None
        if not self.native:
            self.display.set_panel(*inst.res_wh())      # its rotation follows the frames
        self.display.rotationChanged = self._on_rotation
        self.console = ConsolePane(
            qemu_engine.serial_log_path(self.inst),
            title_hint=f"serial console: logs/{self.inst.name}.serial.log "
                       f"(-serial file:; boot progress appears here)")
        self.tabs.addTab(self.console.start(), "Console")
        self.diagnostics = ConsolePane(
            qemu_engine.qemu_log_path(self.inst.name),
            counter_filter=True,
            title_hint=f"QEMU log: logs/{self.inst.name}.qemu.log "
                       "[gr_render]/[bstvmsg]/[vmmdev] counters")
        self.tabs.addTab(self.diagnostics.start(), "Diagnostics")
        # Activity: what the player did for this instance (installs, root, file copies,
        # screenshots, boot state), kept in logs/<name>.activity.log; flash() writes it
        from . import activity
        self._activity_path = activity.path(self.inst.name)
        self.activity = ConsolePane(
            self._activity_path,
            title_hint=f"Activity: logs/{self.inst.name}.activity.log "
                       "(installs, root, file transfer, screenshots)")
        self.tabs.addTab(self.activity.start(), "Activity")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.tabs)

        self._status = ""
        self._adb_state = f"adb {inst.adb_port}: probing"
        # game controls (key mapping + gamepad; controls/): native display only, the
        # engine talks to QEMU's window input directly
        self.controls = None
        self._controls_started = False
        if self.native:
            from .controls.session import ControlsSession
            self.controls = ControlsSession(
                inst, self.adb, self.display, parent=self,
                download=lambda: self.store.global_settings.controls_download)
            self.controls.status.connect(self.flash)
            self.controls.editor_requested.connect(self.open_controls_editor)
            self.controls.gamepad_chosen.connect(self._gamepad_chosen)
            # Guide -> Android Home, the side bar's path (NOTES 10af.5); game-controls mode
            # leaves Guide unbound (gamepad.py has no name for it)
            self.controls.home_requested.connect(self.nav_home)
            self.controls.engine.routing.connect(lambda _t: self.gamepadChanged.emit())

        # VNC display: no game controls, but the same authenticated controls channel for the
        # clipboard, the rotation ("O" lines, gcall 0x3ed) and the home rotation (NOTES 10ag.6)
        self.chan = None
        self.home_watch = None
        self._home_rotation = None
        if self.controls is not None:
            self._home_rotation = self.controls.home_rotation
        else:
            from .controls.channel import InputChannel
            from .controls.session import PackageWatch
            from .qemu_engine import controls_port
            from .rotation import HomeRotation
            self.chan = InputChannel(controls_port(inst), self,
                                     token=lambda: qemu_engine.channel_token(inst.name))
            self.chan.line.connect(self._on_chan_line)
            self._home_rotation = HomeRotation(
                self._chan_send, enabled=not str(getattr(inst, "image", "")).startswith("Nougat"))
            self.home_watch = PackageWatch(self.adb, lambda: qemu_engine.is_running(inst), self)
            self.home_watch.polled.connect(self._home_rotation.on_poll)
            self.home_watch.home.connect(self._home_rotation.on_home_package)

        # shared clipboard (NOTES 10ae): rides the controls channel (the VNC display opens
        # it for this too, 10ag.6)
        self.clipboard = None
        ch = self.controls.engine.ch if self.controls is not None else self.chan
        if ch is not None:
            from .clipboard import ClipboardBridge
            self.clipboard = ClipboardBridge(inst, ch, self._clip_active, parent=self)
        # host <-> guest calls (NOTES 10ah): the host time zone, URLs an app asks to open
        self.guestlink = None
        self._vib_checked = 0.0            # last read of bst.enable_gamepad_vibration (hcall 30)
        self._vib_on = True
        if ch is not None:
            from .guestlink import GuestLink
            self.guestlink = GuestLink(inst, ch, parent=self,
                                       flash=lambda t: self.flash(t, guest=True),
                                       widget=lambda: self.window(),
                                       on_block=self._save_guest_links)
            if self.controls is not None:
                from .guestlink import HC_VIBRATE
                self.guestlink.on_hcall(HC_VIBRATE, self._on_vibrate)

        self._vnc_state = f"vnc 127.0.0.1:{inst.vnc_port}: idle"
        self._adb_threads: list[_CallThread] = []
        self._vol_pid = 0                 # QEMU process the saved volume was applied to
        self._locale_pid = 0              # QEMU process the guest language was checked for

        # control-plane watchdog: stopped -> starting -> adb-online -> ready
        self.boot_watch = BootStateWatch(
            self.adb, lambda: qemu_engine.is_running(self.inst), parent=self)
        self.boot_watch.stateUpdated.connect(self._on_boot_state)
        self.boot_watch.start()

        # microphone in-use indicator: poll bstaudio's capture-active over the monitor
        # (1.5 s while the instance runs, whatever the setting says; NOTES 10aa)
        self._mic_busy = False
        self._mic_active = False          # the device says the guest is recording
        self._mic_closed = False          # shutdown(): ignore late poll results
        self._mic_sessions = None         # last capture-sessions counter seen (per QEMU process)
        self._mic_gen = 0                 # bumped by every set request (stale polls are ignored)
        self._mic_hold_until = 0.0        # show the dot at least until then (short captures)
        self._micResult.connect(self._mic_done)
        self._micFailed.connect(self.flash)
        # camera (NOTES 10ad): the same poll reads bstcamera's camera / streaming /
        # stream-sessions; the bridge opens the host camera only when QEMU asks for it
        self._cam_active = False
        self._cam_sessions = None
        self._cam_gen = 0
        self._cam_hold_until = 0.0
        self._camResult.connect(self._cam_done)
        from .camera import CameraBridge
        self.camera = CameraBridge(inst, parent=self, rotation=self._guest_rotation)
        self.camera.message.connect(self.flash)
        # the dot follows the webcam really being open too, not only the device's report
        self.camera.captureChanged.connect(lambda _on: self.camChanged.emit())
        # connected only while the instance runs (_on_boot_state)
        self._mic_timer = QTimer(self)
        self._mic_timer.setInterval(1500)
        self._mic_timer.timeout.connect(self._poll_mic)
        self._mic_timer.start()

        # Android notifications -> the desktop (QEMU logs them, see notify.py)
        self.notes: Optional[NotificationWatch] = None
        if inst.notifications:
            self.notes = NotificationWatch(qemu_engine.qemu_log_path(inst.name), parent=self)
            self.notes.received.connect(self._on_notification)

    # -- wiring ------------------------------------------------------------------
    def apply_display_bg(self) -> None:
        """The theme's display colour behind / around the Android picture: the Qt widget and,
        for the native display, QEMU's own screen window (controls-channel line "bg")."""
        from . import theme
        hexcol = theme.tokens()["display_bg"]
        from PySide6.QtGui import QColor
        self.display.set_bg(QColor(hexcol))
        if self.controls is not None:
            self.controls.engine.set_bg(hexcol)

    def start(self) -> None:
        """(Re)start VNC streaming + adb poll for this instance."""
        if self.native:
            self._vnc_state = "display: native (GPU)"
            if self.controls is not None and not self._controls_started:
                self._controls_started = True
                self.controls.start()
        elif self.vnc_thread is None:
            if self.chan is not None:
                self.chan.start()
                self.home_watch.start()
            self.input_worker.start()
            self.vnc_thread = VncClientThread("127.0.0.1", self.inst.vnc_port,
                                              on_send_error=self._on_send_error)
            self.vnc_thread.stateChanged.connect(self._on_vnc_state)
            self.vnc_thread.frameUpdated.connect(self._on_frame)
            self.vnc_thread.failed.connect(self._on_vnc_failed)
            self.vnc_thread.start()
        self._emit_status()

    def _chan_send(self, line: str) -> bool:
        """VNC display: one controls-channel line, written at once (False = channel closed)."""
        if self.chan is None or not self.chan.is_open:
            return False
        self.chan.send(line)
        self.chan.flush()
        return True

    def _on_chan_line(self, line: str) -> None:
        """VNC display: QEMU's lines on the controls channel (C lines go to the clipboard)."""
        if line.startswith("O ") and line[2:].strip() in ("0", "1", "2", "3"):
            self.display.set_rotation_hint(int(line[2:].strip()))

    def _clip_active(self) -> bool:
        """This instance is the one the user is working in: its tab is in front of the active
        player window, or its screen window is the active one."""
        from PySide6.QtWidgets import QApplication
        win = self.screen_window if self.screen_window is not None else self.window()
        if self.screen_window is None and not self.isVisible():
            return False                       # a background tab
        if win.isActiveWindow() or win is QApplication.activeWindow():
            return True
        e = self.controls.engine if self.controls is not None else None
        return bool(e is not None and e.qemu_focus and win.isVisible())   # focus inside the embedded screen

    def apply_clipboard(self) -> None:
        if self.clipboard is not None:
            self.clipboard.set_mode(getattr(self.inst, "clipboard", "both"))

    def shutdown(self) -> None:
        if self.guestlink is not None:
            self.guestlink.stop()
            self.guestlink = None
        if self.clipboard is not None:
            self.clipboard.stop()
            self.clipboard = None
        self._mic_closed = True
        self._mic_timer.stop()
        self.camera.stop()               # releases the host camera if it is open
        t, w, b, c, d = (self.vnc_thread, self.input_worker, self.boot_watch,
                         self.console, self.diagnostics)
        if self.notes is not None:
            self.notes.stop()
            self.notes = None
        self.vnc_thread, self.input_worker, self.boot_watch = None, None, None
        if self.controls is not None:
            self.controls.stop()
            self.controls = None
        if self.home_watch is not None:
            self.home_watch.stop()
            self.home_watch = None
        if self.chan is not None:
            self.chan.stop()
            self.chan = None
        if self.native:
            self.display.stop()      # stop polling + hand the renderer window back first
        if self.screen_window is not None:
            self.screen_window._returning = True
            self.screen_window.close()
            self.screen_window = None
        if b:
            b.stop()
        if t:
            t.stop()
        if w:
            w.stop()
        for p in (c, d):
            try:
                p.stop()
            except Exception:
                pass

    # -- boot-state ----------------------------------------------------------------
    def _on_boot_state(self, state: str, detail: str) -> None:
        port = self.inst.adb_port
        if state == "stopped":
            self.camera.stop()
        else:
            self.camera.start()
            pid = qemu_engine.pid(self.inst) or 0
            if pid and pid != self._vol_pid:
                self._vol_pid = pid
                self._mic_sessions = None        # the counter restarts at 0 in a new QEMU
                self._cam_sessions = None
                self.apply_volume()
                self.apply_microphone()          # also after a QEMU restart
                self.apply_camera()
        icon = {"stopped": "○", "starting": "◍", "offline": "◌",
                "unauthorized": "⊙", "adb-online": "◐", "ready": "●"
                }.get(state, "○")
        self._adb_state = f"adb {port}: {state}" + (f" ({detail})" if detail else "")
        self._emit_status()
        if state == BootState.READY.value:
            self.flash(f"{self.inst.name}: Android boot complete - adb/{port}"
                       " ready (input + install now live)")
            pid = qemu_engine.pid(self.inst) or 0
            if pid and pid != self._locale_pid:
                self._locale_pid = pid
                self.apply_locale()
        elif state == BootState.UNAUTHORIZED.value:
            self.flash(f"adb {port}: unauthorized - accept the RSA prompt")
        elif state == BootState.OFFLINE.value:
            self.flash(f"adb {port}: adbd offline - guest init still coming up")

    def _on_input_error(self, msg: str) -> None:
        """Called from InputWorker threads; hop to the GUI via the signal."""
        try:
            self.statusChanged.emit(f"input: {msg}")
        except RuntimeError:
            pass

    # -- VNC thread callbacks ------------------------------------------------------
    def _on_frame(self, w: int, h: int, data: object) -> None:
        try:
            self.display.set_frame(w, h, data)
        finally:
            if self.vnc_thread is not None:
                self.vnc_thread.ack()

    def _on_vnc_state(self, state: str) -> None:
        port = self.inst.vnc_port
        self._vnc_state = f"vnc 127.0.0.1:{port}: {state}"
        self._emit_status()

    def _on_vnc_failed(self, text: str) -> None:
        self._vnc_state = f"vnc 127.0.0.1:{self.inst.vnc_port}: failed ({text})"
        self._emit_status()

    def _on_send_error(self, text: str) -> None:
        self._vnc_state = f"vnc input error: {text}"
        self._emit_status()

    def set_input_mode(self, mode: str) -> None:
        self.input_bridge = self.adb_input if mode == "adb" else self.vnc_input
        self._emit_status()

    # -- status --------------------------------------------------------------------
    def _emit_status(self) -> None:
        mode = ("direct" if self.native else
                "adb" if self.input_bridge is self.adb_input else "vnc")
        text = (f"{self.inst.name}  |  {self._vnc_state}  |  {self._adb_state}"
                f"  |  input:{mode}  |  {self.inst.resolution}@{self.inst.dpi}dpi")
        self._status = text
        self.statusChanged.emit(text)

    def refresh_adb(self) -> None:
        def job():
            state, detail = self.adb.snapshot(
                bool(qemu_engine.is_running(self.inst)))
            return f"adb {self.inst.adb_port}: {state.value}" \
                   + (f" ({detail})" if detail else "")
        thread = _CallThread(job)
        thread.done.connect(self._set_adb_state)
        thread.failed.connect(self._set_adb_state)
        thread.start()
        self._adb_threads = [t for t in self._adb_threads if t.isRunning()]
        self._adb_threads.append(thread)

    def apply_volume(self) -> None:
        """Host-side volume/mute of this instance's audio (bstaudio's QOM properties,
        over the HMP monitor; a background thread so the UI never waits on QEMU)."""
        inst, vol, muted = self.inst, max(0, min(100, int(self.inst.volume))), bool(self.inst.muted)

        def job():
            dev = "/machine/peripheral/bstaudio0"
            try:
                qemu_engine.monitor(inst, f"qom-set {dev} volume {vol}")
                qemu_engine.monitor(inst, f"qom-set {dev} muted {'on' if muted else 'off'}")
            except OSError:
                pass                         # not up yet: applied again on boot
        threading.Thread(target=job, daemon=True).start()

    # -- microphone ---------------------------------------------------------------
    _MIC_DEV = "/machine/peripheral/bstaudio0"

    def apply_microphone(self) -> None:
        """Push the microphone setting to the running device (qom-set, no restart). One
        serialized worker per instance, the latest request wins (qemu_engine)."""
        on = qemu_engine.mic_effective(self.inst)
        self._mic_gen += 1
        self.micChanged.emit(bool(self.inst.microphone), self._mic_shown())
        qemu_engine.set_microphone(
            self.inst, on, lambda ok, msg: None if ok else self._micFailed.emit(msg))

    def _mic_shown(self) -> bool:
        """Red dot: the device reports a capture (or one ended < 2 s ago, see _mic_done)."""
        return self._mic_active or time.monotonic() < self._mic_hold_until

    def _poll_mic(self) -> None:
        """Every 1.5 s while the instance runs (whatever the setting says, so a device that
        disagrees with it is noticed): read mic / capture-active / capture-sessions."""
        if self._mic_closed or self._mic_busy:
            return                      # a poll in flight keeps the state it has
        if not qemu_engine.is_running(self.inst):
            self._mic_sessions = None
            if self._mic_active or self._mic_hold_until:
                self._mic_active, self._mic_hold_until = False, 0.0
                self.micChanged.emit(bool(self.inst.microphone), False)
            self._cam_sessions = None
            if self._cam_active or self._cam_hold_until:
                self._cam_active, self._cam_hold_until = False, 0.0
                self.camChanged.emit()
            return
        self._mic_busy = True
        inst, gen, cgen = self.inst, self._mic_gen, self._cam_gen

        def job():
            try:
                r = qemu_engine.poll_microphone(inst)
            except Exception:
                r = None
            try:
                c = qemu_engine.poll_camera(inst)
            except Exception:
                c = None
            self._camResult.emit((cgen, c))
            self._micResult.emit((gen, r))       # last: it clears _mic_busy
        threading.Thread(target=job, daemon=True).start()

    def _mic_done(self, res) -> None:
        self._mic_busy = False
        gen, r = res
        if self._mic_closed or r is None:
            return
        want = qemu_engine.mic_effective(self.inst)
        # the device disagrees with the setting: say it again (unless a set was requested
        # after this poll started, then the poll just saw the old value)
        if r["mic"] != want and gen == self._mic_gen:
            self.flash("microphone: device out of step with the setting, re-sending")
            self.apply_microphone()
        if self._mic_sessions is not None and r["sessions"] > self._mic_sessions:
            self._mic_hold_until = time.monotonic() + 2.0   # a capture shorter than the poll
            QTimer.singleShot(2100, self._mic_expire)
        self._mic_sessions = r["sessions"]
        self._mic_active = r["active"]
        self.micChanged.emit(bool(self.inst.microphone), self._mic_shown())

    def _mic_expire(self) -> None:
        if not self._mic_closed and time.monotonic() >= self._mic_hold_until:
            self.micChanged.emit(bool(self.inst.microphone), self._mic_shown())

    # -- camera (NOTES 10ad) ------------------------------------------------------------------
    def apply_camera(self) -> None:
        """Push the camera setting to the running bstcamera (qom-set, no restart); a device
        change while an app streams reopens the host camera, Off closes it here at once."""
        self._cam_gen += 1
        self.camChanged.emit()
        qemu_engine.set_camera(
            self.inst, qemu_engine.camera_effective(self.inst),
            lambda ok, msg: None if ok else self._micFailed.emit(msg))
        self.camera.device_changed()

    def cam_shown(self) -> bool:
        """Red dot: the webcam is open here, or the device reports an app streaming from it
        (or a stream ended < 2 s ago) and the webcam did not fail to open."""
        if self.camera.capturing:
            return True
        if self.camera.failed:          # wanted, but the webcam is not open: not "in use"
            return False
        return self._cam_active or time.monotonic() < self._cam_hold_until

    def _cam_done(self, res) -> None:
        gen, r = res
        if self._mic_closed or r is None:
            return
        want = qemu_engine.camera_effective(self.inst)
        if r["camera"] != want and gen == self._cam_gen:
            self.flash("camera: device out of step with the setting, re-sending")
            self.apply_camera()
        if self._cam_sessions is not None and r["sessions"] > self._cam_sessions:
            self._cam_hold_until = time.monotonic() + 2.0
            QTimer.singleShot(2100, lambda: None if self._mic_closed else self.camChanged.emit())
        self._cam_sessions = r["sessions"]
        changed = self._cam_active != r["active"]
        self._cam_active = r["active"]
        if changed or self.cam_shown():
            self.camChanged.emit()

    def _set_adb_state(self, text: str) -> None:
        self._adb_state = text
        self._emit_status()

    # -- sidebar operations --------------------------------------------------------
    # -- Android navigation (BlueStacks side bar) ------------------------------
    def _nav(self, qcode: str, label: str) -> None:
        def job():
            qemu_engine.send_key(self.inst, qcode)
            return label
        th = _CallThread(job)
        th.failed.connect(lambda e: self.flash(f"{label} failed: {e}"))
        th.start()
        self._adb_threads.append(th)

    def nav_back(self) -> None:
        self._nav("ac_back", "back")

    def nav_home(self) -> None:
        self._nav("ac_home", "home")

    def nav_recents(self) -> None:
        self._nav("audionext", "recent apps")

    def _guest_rotation(self) -> int:
        """The guest display's rotation 0..3 as this pane knows it (camera frames turn with
        it, camera.frame_angle)."""
        return self.display.rotation() if hasattr(self.display, "rotation") else 0

    # -- screen pop-out ----------------------------------------------------------
    def _screen_size(self) -> tuple[int, int]:
        w, h = self.inst.res_wh()
        if self.display.rotation() & 1:
            w, h = h, w
        return w, h

    def pop_screen(self) -> None:
        """Toggle: the screen alone in its own window <-> the Screen tab."""
        if self.screen_window is not None:
            self.dock_screen()
            return
        if self.native:
            self.display.release()        # re-embedded by its poll in the new parent
        idx = self.tabs.indexOf(self.display)
        self.tabs.removeTab(idx)
        ph = QWidget()
        lay = QVBoxLayout(ph)
        msg = QLabel("The screen is in its own window.")
        msg.setAlignment(Qt.AlignCenter)
        back = QPushButton("Bring the screen back")
        back.clicked.connect(self.dock_screen)
        lay.addStretch(1)
        lay.addWidget(msg)
        lay.addWidget(back, 0, Qt.AlignCenter)
        lay.addStretch(1)
        self.tabs.insertTab(0, ph, "Screen")
        self.tabs.setCurrentIndex(0)
        self._screen_placeholder = ph
        win = ScreenWindow(self)
        win.layout().addWidget(self.display)
        win.fit(*self._screen_size())
        win.show()
        self.display.show()
        self.screen_window = win
        self.flash("screen popped out (close its window to bring it back)")

    def dock_screen(self) -> None:
        win, self.screen_window = self.screen_window, None
        if win is None:
            return
        if self.native:
            self.display.release()
        self.tabs.removeTab(self.tabs.indexOf(self._screen_placeholder))
        self._screen_placeholder.deleteLater()
        self._screen_placeholder = None
        self.tabs.insertTab(0, self.display, "Screen")
        self.tabs.setCurrentIndex(0)
        self.display.show()
        win._returning = True
        win.close()
        win.deleteLater()
        w = self.window()
        if hasattr(w, "fit_to_screen"):
            QTimer.singleShot(0, lambda: w.fit_to_screen(self))

    def _on_rotation(self, rot: int) -> None:
        # the screen follows portrait <-> landscape like BlueStacks (popped out or docked)
        if self.screen_window is not None:
            self.screen_window.fit(*self._screen_size())
        else:
            win = self.window()
            if hasattr(win, "fit_to_screen"):
                win.fit_to_screen(self)

    def rotate(self) -> None:
        """Toggle Android between its natural orientation and 90 degrees.
        Android then reports the rotation (hcal 7) and the display follows;
        apps that lock their orientation keep it, as on a phone."""
        cur = self.display.rotation()
        target = 0 if cur & 1 else 1
        # HD-Player's own command, gcall 0x3ed over the controls channel (no adb needed);
        # pressed on the home screen it also sets the home rotation (rotation.py)
        if self._home_rotation is not None and self._home_rotation.rotate_pressed(target):
            self.flash(f"rotate: {('landscape', 'portrait')[target]} (gcall 0x3ed)"
                       if self.inst.res_wh()[0] >= self.inst.res_wh()[1] else
                       f"rotate: rotation {target} (gcall 0x3ed)")
            return
        def job():
            self.adb.ensure_connected()
            self.adb.shell("settings", "put", "system", "accelerometer_rotation", "0")
            self.adb.shell("settings", "put", "system", "user_rotation", str(target))
            return f"rotate: user_rotation={target}"
        th = _CallThread(job)
        th.done.connect(lambda s: self.flash(s))
        th.failed.connect(lambda e: self.flash(f"rotate failed: {e}"))
        th.start()
        self._adb_threads.append(th)

    def keymap(self) -> None:
        if self.controls is None:
            self.flash("game controls need the native display (display=native)")
            return
        self.controls.menu(self).exec(QCursor.pos())

    def _gamepad_chosen(self, mode: str) -> None:
        """The game-controls menu picked Auto / Game controls / Android: keep it per instance."""
        self.inst.gamepad = mode
        self.store.update(self.inst)
        self.apply_gamepad()

    def apply_gamepad(self) -> None:
        if self.controls is not None:
            self.controls.apply_gamepad()
            self.gamepadChanged.emit()

    def gamepad_text(self) -> str:
        return self.controls.engine.routing_text() if self.controls is not None else ""

    def open_controls_editor(self) -> None:
        if self.controls is None:
            return
        panel = self.controls.open_editor()
        if panel is None:
            return
        win = self.window()
        if hasattr(win, "attach_side_panel"):
            win.attach_side_panel(panel)
        else:                                # screen popped out: a floating panel
            panel.setParent(None)
            panel.setWindowFlag(Qt.Tool, True)
            panel.show()

    def multitouch(self) -> None:
        self.flash("multi-touch gestures: not implemented yet (WIP)")

    def screenshot(self) -> None:
        """Save what we render (VNC) preferring adb screencap for exactness."""
        shots = Path(self.store.global_settings.resolved_screenshots_dir())
        shots.mkdir(parents=True, exist_ok=True)
        png = shots / f"{self.inst.name}_{time.strftime('%Y%m%d_%H%M%S')}.png"
        # 1) fast path: our own VNC frame
        if not self.native and self.display._img is not None:
            if self.display._img.save(str(png), "PNG"):
                self.flash(f"screenshot: {png.name} (VNC frame)")
                return
        # 2) fallback: adb screencap == exact guest surface
        try:
            self.adb.screencap(str(png))
            self.flash(f"screenshot: {png.name} (adb screencap)")
        except (AdbError, OSError) as e:
            self.flash(f"screenshot failed: {e}")

    def install_apk(self, path="") -> None:
        """Install one APK, or several selected together as base + splits."""
        if not path:
            path, _ = QFileDialog.getOpenFileNames(
                self, "Install APK (select base + splits for split APKs)", "",
                "APK files (*.apk);;All files (*)")
        if not path:
            return
        paths = [path] if isinstance(path, str) else list(path)
        if len(paths) == 1 and self._install_via_share(paths[0]):
            return
        self._install_adb(paths)

    def _install_adb(self, paths: list) -> None:
        """adb install (several files = base + splits): the route for splits, no shared folder
        or a guest that is not reachable through the controls channel."""
        self.flash(f"installing {Path(paths[0]).name}"
                   + (f" + {len(paths) - 1} splits" if len(paths) > 1 else "") + "...")
        def job():
            out = self.adb.install(paths, timeout=600)
            return (f"install: {Path(paths[0]).name}: "
                    f"{out.splitlines()[-1] if out else 'ok'}")
        th = _CallThread(job, self)
        th.done.connect(lambda s: self.flash(s))
        th.failed.connect(lambda e: self.flash(f"install failed: {e}"))
        th.start()
        self._adb_threads.append(th)

    # -- host -> guest commands through the guest's own agent (NOTES 10ah.3) ---------------
    def _save_guest_links(self) -> None:
        """The box's "Never for this instance": remember it in instances.conf."""
        for i in self.store.instances():
            if i.name == self.inst.name:
                i.guest_links = "never"
        try:
            self.store.save()
        except OSError:
            pass

    def _on_vibrate(self, raw: bytes) -> None:
        """hcall 30: the guest's Vibrator -> rumble on the pads of this tab, as HD-Player does
        when `bst.enable_gamepad_detection` and `bst.enable_gamepad_vibration` are set (NOTES 10ai.2).
        Every call restarts the pads' rumble (SDL replaces the running one), so a flood of calls
        costs one SDL call each and never queues."""
        from .guestlink import props_flag, vibrate_ms
        ms = vibrate_ms(raw)
        if ms is None or self.controls is None or getattr(self.inst, "gamepad", "auto") == "off":
            return
        now = time.monotonic()
        if now - self._vib_checked > 5.0:               # the props file is tiny, but not per call
            self._vib_checked = now
            try:
                f = qemu_engine.serial_log_path(self.inst).with_name(f"{self.inst.name}.bst.props")
                text = f.read_text(encoding="utf-8", errors="replace")
                self._vib_on = (props_flag(text, "bst.enable_gamepad_vibration") and
                                props_flag(text, "bst.enable_gamepad_detection"))
            except OSError:
                self._vib_on = True
        if self._vib_on:
            self.controls.engine.vibrate(ms)

    def _agent(self):
        """The guest's own file agent (Android 13's BstCommandProcessor, gcall 0x419/0x41a) as a
        blocking callable for transfer.py, or None (other images, no channel yet)."""
        if str(getattr(self.inst, "image", "")).startswith("Tiramisu") and self._guest_ready():
            return self.guestlink.agent_blocking
        return None

    def _guest_ready(self) -> bool:
        gl = self.guestlink
        return gl is not None and gl.ch.is_open and qemu_engine.is_running(self.inst)

    def _install_via_share(self, apk: str) -> bool:
        """One .apk through the shared folder and gcall 0x3ef (the guest installs it itself,
        no adb transfer); False = not possible here, the caller installs over adb. The result
        is the guest's own (hcall 38)."""
        share = self._shared_folder()
        if not (share and self._guest_ready() and apk.lower().endswith(".apk")):
            return False
        if self.inst.shared_folder_ro:      # the guest's agent writes an icon into the share
            return False
        from . import activity, transfer
        name, inst = Path(apk).name, self.inst.name
        box: dict = {}

        def job():
            box["hdir"], box["rel"] = transfer.stage_apk(
                self.adb, share, apk, log=lambda t: activity.append(inst, "install: " + t))
            return "staged"

        def staged(_s: str) -> None:
            hdir = box["hdir"]

            t0 = time.time()

            def result(st, err, pkg) -> None:
                from .guestlink import NOT_SENT
                # With no answer (timeout, a reply too long to read) the guest may still be
                # reading the APK: leave the folder to the stale-staging sweep. Removed when the
                # guest answered, or when QEMU never sent the request.
                if st is not None or err == NOT_SENT:
                    transfer.rmtree(hdir)
                if st == 0:        # the agent writes the icon just after it answers
                    for ms in (0, 1500, 6000):
                        QTimer.singleShot(ms, lambda: transfer.remove_install_icon(share, pkg, t0))
                if st is None:
                    self.flash(f"install: {name}: the guest did not answer (shared folder)")
                elif st == 0:
                    self.flash(f"install: {name}: installed{' as ' + pkg if pkg else ''} "
                               "(by the guest, through the shared folder)")
                else:
                    self.flash(f"install: {name}: the guest could not install it "
                               f"(status {st}{': ' + err if err else ''})")
            if self.guestlink is None or not self.guestlink.install_apk(box["rel"], result):
                transfer.rmtree(hdir)
                self.flash(f"install: {name}: no channel to the guest, using adb")
                self._install_adb([apk])
        th = _CallThread(job, self)
        th.done.connect(staged)
        th.failed.connect(lambda e: (self.flash(f"install: shared folder not used ({e}), using adb"),
                                     self._install_adb([apk])))
        self.flash(f"installing {name} through the shared folder...")
        th.start()
        self._adb_threads.append(th)
        return True

    def open_url_in_guest(self, url: str = "") -> None:
        """Open a web address in Android's browser (gcall 0x3f4)."""
        if not url:
            url, ok = QInputDialog.getText(self.window(), "Open in Android",
                                           "Web address to open in Android (http or https):")
            if not ok:
                return
        url = url.strip()
        from .guestlink import url_check
        info, why = url_check(url, allow_private=True)
        if info is None:
            self.flash(f"open in Android: not sent ({why})")
        elif not self._guest_ready() or not self.guestlink.open_url(url):
            self.flash("open in Android: the game-controls channel is not connected yet")
        else:
            self.flash("sent the address to Android's browser")

    def launch_app(self, pkg: str = "") -> None:
        """Launch an app by package name (gcall 0x3f3); its launcher activity comes from adb."""
        from .guestlink import PKG_RE, parse_launcher_activity
        if not pkg:
            pkg, ok = QInputDialog.getText(self.window(), "Launch app",
                                           "Package name (e.g. com.android.settings):")
            if not ok:
                return
        pkg = pkg.strip()
        if not PKG_RE.fullmatch(pkg) or len(pkg) > 200:
            self.flash("launch: not a package name")
            return
        if not self._guest_ready():
            self.flash("launch: the game-controls channel is not connected yet")
            return

        def job():
            out = self.adb.shell("cmd", "package", "resolve-activity", "--brief", "-c",
                                 "android.intent.category.LAUNCHER", pkg, timeout=30)
            act = parse_launcher_activity(out, pkg)
            if not act:
                raise AdbError(f"{pkg} has no launcher activity")
            return act

        def go(act: str) -> None:
            if self.guestlink is None or not self.guestlink.launch(
                    pkg, act, lambda st: self.flash(
                        f"launch: {pkg}: " + ("started" if st == 0 else
                                              "no answer" if st is None else f"failed ({st})"))):
                self.flash("launch: the game-controls channel is not connected")
        th = _CallThread(job, self)
        th.done.connect(go)
        th.failed.connect(lambda e: self.flash(f"launch: {e}"))
        th.start()
        self._adb_threads.append(th)

    def stop_app(self, pkg: str = "") -> None:
        """Force-stop an app by package name (gcall 0x409)."""
        from .guestlink import PKG_RE
        if not pkg:
            pkg, ok = QInputDialog.getText(self.window(), "Stop app",
                                           "Package name to force-stop:")
            if not ok:
                return
        pkg = pkg.strip()
        if not PKG_RE.fullmatch(pkg) or len(pkg) > 200:
            self.flash("stop: not a package name")
        elif not self._guest_ready() or not self.guestlink.stop_app(
                pkg, lambda st: self._stop_check(pkg, st)):
            self.flash("stop: the game-controls channel is not connected yet")

    def _stop_check(self, pkg: str, st) -> None:
        """The 0x409 answer is not proof (Android 11 says 0 and keeps the process, NOTES
        10ak.3): look for the package's process over adb and `am force-stop` it when it is
        still there. Also when the call failed or got no answer."""
        def job() -> str:
            try:
                return self.adb.ensure_stopped(pkg)
            except AdbError:
                if st == 0:
                    raise
                return "failed" if st is not None else "no answer"

        th = _CallThread(job, self)
        th.done.connect(lambda r: self.flash(f"stop: {pkg}: {r}"))
        th.failed.connect(lambda e: self.flash(f"stop: {pkg}: {e}"))
        th.start()
        self._adb_threads.append(th)

    # -- the guest's language follows the global setting (NOTES 10ah.3) -------------------
    def _locale_marker(self) -> Path:
        from . import paths
        return paths.LOGS_DIR / f"{self.inst.name}.locale"

    def _disk_stamp(self) -> str:
        """Identifies this instance's /data disk, so a re-created disk gets the language again."""
        try:
            from .qemu_engine import resolve_data_disk
            d = resolve_data_disk(self.inst, self.store.global_settings, create=False)
            return str(d.stat().st_ctime_ns) if d is not None else ""
        except OSError:
            return ""

    def apply_locale(self, retries: int = 20) -> None:
        """After boot: when the global `locale` setting differs from what was applied to this
        instance's /data last (marker file), send gcall 0x3ea SetLocale. A setting that never
        left the default is only recorded, so an Android-side language choice is not undone."""
        from .guestlink import normalize_locale
        want = normalize_locale(self.store.global_settings.locale)
        if not want:
            return
        marker = self._locale_marker()
        stamp = self._disk_stamp()
        try:
            had = marker.read_text(encoding="ascii").strip()
        except OSError:
            had = ""
        have = had.split("|")[0] if had.endswith("|" + stamp) else ""
        if have == want:
            return
        if not have and want == "en-US":
            self._write_locale_marker(marker, want, stamp)
            return
        if not self._guest_ready():
            if retries > 0:
                QTimer.singleShot(3000, lambda: self.apply_locale(retries - 1))
            return

        def done(st) -> None:
            if st == 0:
                self._write_locale_marker(marker, want, stamp)
                self.flash(f"Android language set to {want}")
            else:
                self.flash(f"Android language {want}: " + ("no answer" if st is None
                                                           else f"failed ({st})"))
        self.guestlink.set_locale(want, done)

    @staticmethod
    def _write_locale_marker(marker: Path, want: str, stamp: str) -> None:
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(f"{want}|{stamp}", encoding="ascii")
        except OSError:
            pass

    def files(self) -> None:
        """File transfer window for this instance (one per pane, re-raised if open)."""
        from .files import FileTransferDialog
        dlg = getattr(self, "_files_dlg", None)
        if dlg is not None and dlg.isVisible():
            dlg.raise_()
            dlg.activateWindow()
            return
        self._files_dlg = FileTransferDialog(self.adb, self.inst.name, self.window(),
                                             shared_folder=self._shared_folder(),
                                             shared_folder_ro=bool(self.inst.shared_folder_ro),
                                             agent=self._agent)
        self._files_dlg.setAttribute(Qt.WA_DeleteOnClose)
        self._files_dlg.destroyed.connect(lambda *_: setattr(self, "_files_dlg", None))
        self._files_dlg.show()

    def _shared_folder(self) -> str:
        """The host folder the running instance was given (NOTES 10ab), "" if none."""
        from .qemu_engine import shared_folder_for
        return shared_folder_for(self.inst) or ""

    def import_files(self, paths=None) -> None:
        """Import host files into Android where the gallery and file pickers see them
        (via the shared folder when the guest has it mounted, else adb)."""
        if not paths:
            paths, _ = QFileDialog.getOpenFileNames(
                self, "Import files into Android (pictures and videos go to the gallery)")
        paths = [p for p in (paths or []) if Path(p).exists()]
        if not paths:
            return
        from . import activity, transfer
        share = self._shared_folder()
        name = self.inst.name
        agent = self._agent() if share else None          # decided here, on the GUI thread
        self.flash(f"importing {len(paths)} item(s)...")

        def job():
            return transfer.import_files(self.adb, share, paths,
                                         log=lambda t: activity.append(name, "import: " + t),
                                         agent=agent)
        th = _CallThread(job, self)
        th.done.connect(lambda s: self.flash(s))
        th.failed.connect(lambda e: self.flash(f"import failed: {e}"))
        th.start()
        self._adb_threads.append(th)

    def drop_files(self, paths: list[str]) -> None:
        """Files dropped on the player: APKs are installed (several together = base +
        splits), everything else is imported (pictures/videos to the gallery, the rest to
        Download)."""
        apks = [p for p in paths if p.lower().endswith(".apk") and Path(p).is_file()]
        rest = [p for p in paths if p not in apks and Path(p).exists()]
        if apks:
            self.install_apk(apks)
        if rest:
            self.import_files(rest)

    # -- root (Magisk) ------------------------------------------------------------------
    def root(self) -> None:
        """Install Magisk (Kitsune) on this instance, or remove it. Restarts the instance."""
        from . import magisk
        if getattr(self, "_root_busy", False):
            self.flash("root: already working on it...")
            return
        if not qemu_engine.is_running(self.inst):
            self.flash("root: start the instance first")
            return
        name = self.inst.name
        if self.inst.magisk:
            if QMessageBox.question(
                    self, "Remove Magisk",
                    f"Remove Magisk from {name}?\n\nThe Magisk app, modules and root grants "
                    "are deleted and the instance restarts.") != QMessageBox.Yes:
                return
            self._run_root(lambda log: magisk.uninstall(self.adb, log), rooted=False)
            return

        have = magisk.cached_apk() is not None
        if QMessageBox.question(
                self, "Root with Magisk",
                f"Root {name} with Kitsune Magisk {magisk.APK_VERSION}?\n\n"
                + ("" if have else "The APK is downloaded once from github.com/AndnixSH/"
                   "KitsuneMagisk (checked against a pinned SHA-256).\n\n") +
                "Magisk is started from OpenStacks' boot ramdisk (the shared system image "
                "is not modified) and the Magisk app is installed; apps then ask for root "
                "through Magisk. adb shell keeps root. The instance restarts once.\n\n"
                "Remove it again with the same button.") != QMessageBox.Yes:
            return
        self._run_root(lambda log: magisk.install(self.adb, magisk.ensure_apk(log), log),
                       rooted=True)

    def _run_root(self, job, rooted: bool) -> None:
        self._root_busy = True
        th = _CallThread(None, self)

        def work():
            job(th.progress.emit)
            th.progress.emit("syncing and restarting...")
            try:
                self.adb.shell("sync", timeout=30)
            except AdbError:
                pass
            return "ok"
        th._fn = work
        th.progress.connect(lambda s: self.flash(f"root: {s}"))
        th.done.connect(lambda _: self._root_restart(rooted))
        th.failed.connect(self._root_failed)
        th.start()
        self._adb_threads.append(th)

    def _root_failed(self, err: str) -> None:
        self._root_busy = False
        QMessageBox.warning(self, "Root", f"{self.inst.name}: {err}")
        self.flash(f"root failed: {err}")

    def _root_restart(self, rooted: bool) -> None:
        self.inst.magisk = rooted               # props: BlueStacks su off when rooted
        self.store.update(self.inst)
        self._root_busy = False
        win = self.window()
        if hasattr(win, "restart_instance"):
            win.restart_instance(self.inst, after_boot=self._root_after_boot if rooted
                                 else lambda pane: pane.flash("Magisk removed"))

    @staticmethod
    def _root_after_boot(pane: "PlayerPane") -> None:
        from . import magisk
        th = _CallThread(None, pane)

        def work():
            pane.adb._connected = False
            if not pane.adb.wait_boot(timeout=600):
                raise AdbError("the instance did not finish booting")
            time.sleep(3)                    # magiskd boot-complete hook
            return magisk.finish(pane.adb, th.progress.emit)
        th._fn = work
        th.progress.connect(lambda s: pane.flash(f"root: {s}"))
        th.done.connect(lambda v: (pane.flash(f"rooted: Magisk {v}"),
                                   QMessageBox.information(
                                       pane, "Rooted", f"{pane.inst.name} is rooted "
                                       f"(Magisk {v}). Open the Magisk app to manage root "
                                       "access and modules.")))
        th.failed.connect(pane._root_failed)
        th.start()
        pane._adb_threads.append(th)

    def _on_notification(self, n: dict) -> None:
        title, body = describe(n, self.inst.name)
        shown = notifier().show(title, body)
        from . import activity
        what = " - ".join(p for p in (str(n.get("appName") or n.get("packageName") or "?"),
                                      body.replace("\n", ": ")) if p)
        activity.append(self.inst.name, f"notification: {what}"
                        + ("" if shown else " (repeat, not shown again)"), guest=True)

    def flash(self, text: str, guest: bool = False) -> None:
        """Status bar + activity log. guest=True: caused by something in Android (a link an app
        asked for...): rate-limited apart from what the user did."""
        self.statusChanged.emit(text)
        from . import activity
        activity.append(self.inst.name, text, guest=guest)
        QTimer.singleShot(4000, self._emit_status)   # fade back to standard text


class _CallThread(QThread):
    """One-off async helper running blocking adb work off the GUI thread."""
    done = Signal(str)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self._fn())
        except Exception as e:                 # adb errors etc.
            self.failed.emit(str(e))


RAIL_W, BTN, ICON = 40, 34, 20          # side panel: width, button size, icon size (px)
BTN_MIN, ICON_MIN, GAP = 24, 16, 3      # the tools shrink to this when the window is short


class RailScroll(QScrollArea):
    """The tool group of the side panel: no scroll bars; it tells the window when its height
    changes (the buttons shrink to fit) and shows small arrows when it still overflows."""

    def __init__(self, parent, on_resize):
        super().__init__(parent)
        self._on_resize = on_resize
        from .icons import icon
        self.up = QLabel(self)
        self.down = QLabel(self)
        for lb, nm in ((self.up, "chevron_up"), (self.down, "chevron_down")):
            lb.setPixmap(icon(nm, px=12).pixmap(12, 12))
            lb.setFixedSize(self.width() or 30, 12)
            lb.setAlignment(Qt.AlignCenter)
            lb.setAttribute(Qt.WA_TransparentForMouseEvents)
            lb.hide()
        self.verticalScrollBar().valueChanged.connect(lambda _v: self.arrows())
        self.verticalScrollBar().rangeChanged.connect(lambda _a, _b: self.arrows())

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        self.up.setGeometry(0, 0, self.width(), 12)
        self.down.setGeometry(0, self.height() - 12, self.width(), 12)
        self._on_resize()
        self.arrows()

    def arrows(self) -> None:
        sb = self.verticalScrollBar()
        self.up.setVisible(sb.value() > 0)
        self.down.setVisible(sb.value() < sb.maximum())
        self.up.raise_()
        self.down.raise_()


class PlayerWindow(ChromeMixin, QMainWindow):
    """Window shell: instance tabs + shared side panel + status bar, with the themed title bar.

    Two layouts of the same window (Settings > Player layout, or the menu): "complex" = the tab
    bar, one tab per instance (and the Screen / Console / Diagnostics / Activity views of each);
    "simple" = one instance per window like a phone: no tab bars, the Android screen fills the
    window, the logs come from the menu. Side panel, actions and shortcuts are the same."""

    settingsRequested = Signal(str)       # the side panel's gear: open this instance's settings
    layoutChanged = Signal(str)           # simple | complex (the menu switched it)

    def __init__(self, store: Store, parent=None, layout: str = ""):
        super().__init__(parent)
        self.setObjectName("playerWin")
        mode = layout or getattr(store.global_settings, "player_layout", "simple")
        self.layout_mode = mode if mode in ("simple", "complex") else "simple"
        self.store = store
        self._acting_pane = None            # set while a shortcut from a screen runs (10ao.8.3)
        from . import hotfix
        hotfix.configure(store.global_settings)      # online_refresh / follow_lib_updates (10aj.6)
        self.setWindowTitle("OpenStacks Player")
        self.resize(1280, 760)

        self.tabs = QTabWidget(self)
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.tabCloseRequested.connect(self._close_tab)
        self.tabs.currentChanged.connect(self._on_current_tab)
        self._bg_threads: list[_CallThread] = []
        self._build_sidebar()
        bar = PlayerTitleBar(self)
        self.setMenuWidget(bar)
        self.chrome_setup(bar)
        bar.backClicked.connect(self._title_back)
        bar.menuClicked.connect(self._show_menu)
        bar.collapseClicked.connect(self.toggle_side_panel)
        from PySide6.QtGui import QShortcut
        QShortcut(QKeySequence("Esc"), self, activated=self._leave_fullscreen)
        self._was_max = False
        self._rail_user_hidden = False
        self.statusBar().setSizeGripEnabled(False)
        from . import theme
        theme.register_window(self)
        self.setAcceptDrops(True)       # files dropped anywhere on the player -> the VM
        # Android helpers without rail buttons (the rail's height is already at its limit,
        # NOTES 10ag.3): right-click a tab, or the shortcuts (NOTES 10ah.3)
        bar = self.tabs.tabBar()
        bar.setContextMenuPolicy(Qt.CustomContextMenu)
        bar.customContextMenuRequested.connect(self._tab_menu)
        for key, method, tip in (("Ctrl+L", "open_url_in_guest", "Open a web address in Android"),
                                 ("Ctrl+Shift+L", "launch_app", "Launch an app by package name")):
            act = QAction(tip, self)
            act.setShortcut(QKeySequence(key))
            act.triggered.connect(lambda _=False, m=method: self._with_pane(m))
            self.addAction(act)
        # size/position per instance (winstate.py, NOTES 10ag.3): saved a moment after the
        # last move/resize; Linux has no WM_SIZING, the aspect is corrected after a resize
        self._geo_save = QTimer(self, singleShot=True, interval=600)
        self._geo_save.timeout.connect(self._save_geometry)
        self._snap = QTimer(self, singleShot=True, interval=300)
        self._snap.timeout.connect(self._snap_aspect)
        self._snap_size = None
        self._own_resize = False
        self._geo_pane = None
        notifier().clicked.connect(self._bring_to_front)     # an Android notification
        self.statusBar().showMessage("OpenStacks player ready - launch an instance from the manager.")
        self.apply_theme()
        self._apply_layout_mode()

    def _bring_to_front(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    # -- drag & drop: Explorer -> current instance -------------------------------------
    @staticmethod
    def _dropped_web_url(md) -> str:
        """An http(s) address dragged from a browser (a link or the address bar), "" if none."""
        from .guestlink import safe_url
        for u in md.urls():
            if not u.isLocalFile() and safe_url(u.toString(), allow_private=True):
                return u.toString()
        t = md.text().strip() if md.hasText() else ""
        return t if "\n" not in t and safe_url(t, allow_private=True) else ""

    def dragEnterEvent(self, ev) -> None:
        md = ev.mimeData()
        if (md.hasUrls() or md.hasText()) and self.current_pane() is not None:
            ev.acceptProposedAction()

    def dragMoveEvent(self, ev) -> None:
        self.dragEnterEvent(ev)

    def dropEvent(self, ev) -> None:
        pane = self.current_pane()
        paths = [u.toLocalFile() for u in ev.mimeData().urls() if u.isLocalFile()]
        if pane is not None and paths:
            ev.acceptProposedAction()
            pane.drop_files(paths)
            return
        url = self._dropped_web_url(ev.mimeData())
        if pane is not None and url:
            ev.acceptProposedAction()
            pane.open_url_in_guest(url)           # the user dropped it themselves: no prompt

    # -- sidebar ---------------------------------------------------------------------
    # One registry for both layouts: tools (top of the panel), then volume / microphone /
    # camera, then settings, and Android navigation anchored to the bottom
    _TOOLS = (
        # (method, icon, tooltip, shortcut)
        ("rotate", "rotate", "Rotate screen", "Ctrl+Shift+R"),
        ("screenshot", "screenshot", "Take a screenshot", "Ctrl+S"),
        ("install_apk", "install_apk", "Install APK", "Ctrl+I"),
        ("files", "files", "Files: move files in and out of the VM "
         "(or drop files on the window)", "Ctrl+Shift+F"),
        ("import_files", "import", "Import files into Android: pictures and videos appear "
         "in the gallery, other files in Download", "Ctrl+Shift+I"),
        ("root", "root", "Root this instance with Magisk / remove Magisk", ""),
        ("pop_screen", "pop_screen", "Pop the screen out into its own window / bring it back",
         "Ctrl+Shift+P"),
        ("keymap", "keymap", "Game controls: key mapping and gamepad", ""),
        ("multitouch", "multitouch", "Multi-touch gestures (coming soon)", ""),
    )
    _NAV = (
        ("nav_back", "back", "Back", ""),
        ("nav_home", "home", "Home", ""),
        ("nav_recents", "recents", "Recent apps", ""),
    )

    def _ricon(self, name: str):
        """A side panel icon at the panel's current icon size (one size for every state)."""
        from .icons import icon
        return icon(name, px=getattr(self, "_icon_px", ICON))

    def _rescale_rail(self) -> None:
        """Fit the tool buttons to the height they have: shrink (down to BTN_MIN) before the
        group has to scroll. Android Back / Home / Recents and settings stay full size."""
        if not hasattr(self, "_rail_scroll"):
            return
        tools = [b for k, b in self._rail_buttons.items()
                 if b.parent() is not self.sidebar and not b.isHidden()]
        n = len(tools)
        if not n:
            return
        h = self._rail_scroll.viewport().height()
        size = (h - (n - 1) * GAP) // n if h > 0 else BTN
        size = max(BTN_MIN, min(BTN, size))
        px = max(ICON_MIN, min(ICON, size - 14))
        redraw = px != self._icon_px
        self._icon_px = px
        for b in tools:
            b.setFixedSize(size, size)
            b.setIconSize(QSize(px, px))
        if redraw:
            self._refresh_icons()
        self._rail_scroll.arrows()

    def _refresh_icons(self) -> None:
        """Every panel icon at one size: the tools at the current (shrunk) size, the pinned
        buttons (settings, Back / Home / Recents) at the full size."""
        from .icons import icon
        for b in self._rail_buttons.values():
            act = b.defaultAction()
            name = act.property("ostIcon") if act is not None else None
            if name:
                pinned = b.parent() is self.sidebar
                act.setIcon(icon(name, px=ICON if pinned else self._icon_px))

    def _build_sidebar(self) -> None:
        self._icon_px = ICON

        rail = QWidget(self)
        rail.setObjectName("sideRail")
        rail.setFixedWidth(RAIL_W)
        outer = QVBoxLayout(rail)
        outer.setContentsMargins(3, 6, 3, 6)
        outer.setSpacing(GAP)
        # The tools sit in a scroll area: stacked they used to be the window's minimum height,
        # so a short window could not keep the guest's aspect. Now the window can be as short
        # as the Android buttons plus a few tools; the tools scroll with the wheel (10ak.5).
        tools = QWidget(rail)
        col = QVBoxLayout(tools)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(GAP)
        scroll = RailScroll(rail, self._rescale_rail)
        scroll.setObjectName("sideRailScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setMinimumHeight(2 * BTN_MIN + GAP)
        scroll.setWidget(tools)
        scroll.viewport().setAutoFillBackground(False)
        tools.setAutoFillBackground(False)
        outer.addWidget(scroll, 1)
        self._rail_scroll = scroll
        self._rail_buttons: dict[str, QToolButton] = {}

        def button(method: str, icon_name: str, tip: str, key: str,
                   slot=None, into=None) -> QToolButton:
            act = QAction(self._ricon(icon_name), tip, self)
            act.setProperty("ostIcon", icon_name)   # redrawn on a theme change
            if key:
                act.setShortcut(QKeySequence(key))
                tip = f"{tip} ({key})"
            act.setToolTip(tip)
            act.triggered.connect(slot or (lambda _=False, m=method: self._with_pane(m)))
            self.addAction(act)                 # shortcuts work even without focus
            b = QToolButton(rail if into is not None else tools)
            b.setDefaultAction(act)
            b.setIconSize(QSize(ICON, ICON))
            b.setFixedSize(BTN, BTN)
            b.setToolButtonStyle(Qt.ToolButtonIconOnly)
            b.setAutoRaise(True)
            b.setFocusPolicy(Qt.NoFocus)        # clicks never take the keyboard from the screen
            (into if into is not None else col).addWidget(b, 0, Qt.AlignHCenter)
            self._rail_buttons[method] = b
            return b

        # Alt+Enter works from the Android screen too (QEMU only knows combinations with a
        # modifier, see Engine.hot_code); F11 and Esc act when the window itself has focus
        button("fullscreen", "fullscreen", "Full screen (F11 or Alt+Enter; Esc leaves)",
               "Alt+Enter", lambda _=False: self.toggle_fullscreen())
        for extra in ("F11", "Alt+Return"):          # Qt's "Enter" is the keypad key only
            ex = QAction("Full screen", self)
            ex.setShortcut(QKeySequence(extra))
            ex.triggered.connect(lambda _=False: self.toggle_fullscreen())
            self.addAction(ex)
        for method, ic, tip, key in self._TOOLS:
            button(method, ic, tip, key)
        self._vol_btn = button("volume", "volume", "Volume / mute", "",
                               lambda _=False: self._volume_popup())
        self._mic_btn = button("mic", "mic_off", "Microphone", "",
                               lambda _=False: self._toggle_mic())
        self._cam_btn = button("cam", "cam_off", "Camera", "",
                               lambda _=False: self._toggle_cam())
        # VNC display only: switch input between VNC and adb
        b = button("input_mode", "input", "Input: VNC (click to switch to ADB)", "",
                   lambda _=False: self._toggle_input_mode())
        self.act_input_mode = b.defaultAction()
        col.addStretch(1)
        sep = QFrame(rail)
        sep.setObjectName("railSep")
        sep.setFixedHeight(1)
        outer.addWidget(sep)
        button("settings", "gear", "Instance settings", "", lambda _=False: self._instance_settings(),
               into=outer)
        for method, ic, tip, key in self._NAV:      # Android navigation: always visible
            button(method, ic, tip, key, into=outer)

        # tabs + rail side by side
        holder = QWidget(self)
        row = QHBoxLayout(holder)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        row.addWidget(self.tabs, 1)
        row.addWidget(rail)
        self.setCentralWidget(holder)
        self.sidebar = rail
        self._side_row = row

    # -- chrome: theme, layout mode, title bar, menu, full screen -----------------------------
    def apply_theme(self) -> None:
        """Palette for everything the stylesheet does not name (consoles, menus), the icons in
        the theme's colours, and the border colour of the window."""
        from . import theme
        from .icons import icon
        self.setPalette(theme.palette(theme.tokens()))
        self._refresh_icons()
        if hasattr(self, "_vol_btn"):
            pane = self.current_pane()
            if pane is not None:
                self._vol_btn.defaultAction().setIcon(
                    self._ricon("volume_muted" if pane.inst.muted else "volume"))
                self._show_mic()
                self._show_cam()
        self.chrome_recolor()
        for pane in self._panes():
            pane.apply_display_bg()
        self.update()

    def _apply_layout_mode(self) -> None:
        simple = self.layout_mode == "simple"
        self.tabs.setTabsClosable(not simple)
        self.tabs.tabBar().setVisible(not simple or self.tabs.count() > 1)
        for pane in self._panes():
            pane.tabs.tabBar().setVisible(not simple)
        self._update_titles()

    def set_layout_mode(self, mode: str) -> None:
        """Menu: switch this window between the two layouts and remember it as the setting."""
        if mode not in ("simple", "complex") or mode == self.layout_mode:
            return
        self.layout_mode = mode
        self.store.global_settings.player_layout = mode
        try:
            self.store.save()
        except OSError:
            pass
        self._apply_layout_mode()
        self.layoutChanged.emit(mode)
        pane = self.current_pane()
        if pane is not None:
            QTimer.singleShot(0, lambda: self.fit_to_screen(pane))

    def _update_titles(self) -> None:
        from .manager_ui import android_label
        pane = self.current_pane()
        if self.layout_mode == "simple" and pane is not None:
            self.chrome_bar.set_titles(pane.inst.name,
                                       android_label(getattr(pane.inst, "image", "")))
            self.setWindowTitle(f"{pane.inst.name} - OpenStacks")
        else:
            self.chrome_bar.set_titles("OpenStacks Player", "")
            self.setWindowTitle("OpenStacks Player")

    def _title_back(self) -> None:
        """Back button of the title bar: from a log view to the screen, else Android back."""
        pane = self.current_pane()
        if pane is not None and pane.tabs.currentIndex() != 0:
            pane.tabs.setCurrentIndex(0)
            return
        self._with_pane("nav_back")

    def _instance_settings(self) -> None:
        pane = self.current_pane()
        if pane is None:
            self.statusBar().showMessage("No instance tab focused.", 3000)
            return
        self.settingsRequested.emit(pane.inst.name)

    def _show_menu(self) -> None:
        """The menu button: everything that has no button of its own."""
        m = QMenu(self)
        m.setObjectName("mgrMenu")
        pane = self.current_pane()
        simple = self.layout_mode == "simple"
        for text, method in (("Open web address in Android...\tCtrl+L", "open_url_in_guest"),
                             ("Launch app by package name...\tCtrl+Shift+L", "launch_app"),
                             ("Force-stop app by package name...", "stop_app")):
            m.addAction(text, lambda meth=method: self._with_pane(meth)).setEnabled(pane is not None)
        m.addSeparator()
        if pane is not None:
            views = m.addMenu("Logs and views")
            for i, text in enumerate(("Screen", "Console (boot log)", "Diagnostics (QEMU log)",
                                      "Activity log")):
                views.addAction(text, lambda i=i, p=pane: p.tabs.setCurrentIndex(i))
            if not pane.native:
                m.addAction(f"Input: {'ADB' if pane.input_bridge is pane.vnc_input else 'VNC'} instead",
                            self._toggle_input_mode)
        m.addAction("Full screen\tF11", self.toggle_fullscreen)
        m.addAction("Hide side panel" if self.sidebar.isVisible() else "Show side panel",
                    self.toggle_side_panel)
        m.addSeparator()
        lay = m.addMenu("Player layout")
        for mode, text in (("simple", "Simple: one window per instance"),
                           ("complex", "Complex: tabs in one window")):
            a = lay.addAction(text, lambda md=mode: self.set_layout_mode(md))
            a.setCheckable(True)
            a.setChecked(self.layout_mode == mode)
        m.addAction("Instance settings...", self._instance_settings).setEnabled(pane is not None)
        m.addAction("OpenStacks settings...", self._app_settings)
        m.aboutToHide.connect(m.deleteLater)
        b = self.chrome_bar.btns["menu"]
        m.popup(b.mapToGlobal(b.rect().bottomLeft()))

    def _app_settings(self) -> None:
        from .settings import SettingsDialog
        SettingsDialog(self.store, self).exec()
        self.layout_mode = getattr(self.store.global_settings, "player_layout", self.layout_mode)
        self._apply_layout_mode()

    def toggle_side_panel(self) -> None:
        pane = self.current_pane()
        show = not self.sidebar.isVisible()
        self.sidebar.setVisible(show)
        self._rail_user_hidden = not show
        self.chrome_bar.set_collapsed(not show)
        if pane is not None:                  # keep the Android screen at the guest's aspect
            QTimer.singleShot(0, lambda: self.fit_to_screen(pane))

    def toggle_fullscreen(self) -> None:
        """No title bar, side panel or status bar; Esc / F11 / the menu come back."""
        if self.isFullScreen():
            self._leave_fullscreen()
            return
        self._was_max = self.isMaximized()
        self._fs_rail = self.sidebar.isVisible()
        self.sidebar.hide()
        self.statusBar().hide()
        self.showFullScreen()

    def _leave_fullscreen(self) -> None:
        if not self.isFullScreen():
            return
        self.sidebar.setVisible(self._fs_rail)
        self.statusBar().show()
        self.showMaximized() if self._was_max else self.showNormal()

    def setVisible(self, visible: bool) -> None:
        if visible and hasattr(self, "chrome_bar"):
            self.chrome_before_show()
        super().setVisible(visible)

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        self.chrome_paint()

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        self.chrome_shown()

    def attach_side_panel(self, panel: QWidget) -> None:
        """Dock a panel (the controls editor) at the window's right edge, BlueStacks-style."""
        self._side_row.addWidget(panel)
        panel.show()
        panel.closed.connect(lambda: self._side_row.removeWidget(panel))

    def changeEvent(self, ev) -> None:
        """Light/dark switch (system or Settings > Theme): redraw the rail icons, which are
        painted in the palette's text colour."""
        from PySide6.QtCore import QEvent
        if ev.type() == QEvent.WindowStateChange and hasattr(self, "chrome_bar"):
            self.chrome_apply()
        if ev.type() == QEvent.PaletteChange and hasattr(self, "_rail_buttons"):
            self._refresh_icons()
            pane = self.current_pane()
            if pane is not None:
                self._vol_btn.defaultAction().setIcon(
                    self._ricon("volume_muted" if pane.inst.muted else "volume"))
        super().changeEvent(ev)

    # -- pane helpers -----------------------------------------------------------------
    def _host_actions(self) -> list:
        """The window's actions that have a shortcut (Ctrl+L, Ctrl+S, Ctrl+Shift+R ...)."""
        return [a for a in self.actions() if not a.shortcut().isEmpty()]

    def _on_hotkey(self, pane, seq: str) -> None:
        """QEMU saw a registered shortcut typed into the screen of `pane` (NOTES 10ao.6)."""
        if self.tabs.indexOf(pane) < 0:                # closed meanwhile
            return
        if pane is not self.current_pane() and pane.screen_window is None:
            return
        for a in self._host_actions():
            if a.shortcut().toString() == seq:
                def run(a=a, pane=pane) -> None:
                    if self.tabs.indexOf(pane) < 0:    # closed before the queued call ran
                        return
                    self._acting_pane = pane           # the pane that sent it, not the tab in front
                    try:
                        a.trigger()
                    finally:
                        self._acting_pane = None
                QTimer.singleShot(0, run)              # not inside the channel's read slot
                return

    def current_pane(self) -> Optional[PlayerPane]:
        w = self.tabs.currentWidget()
        return w if isinstance(w, PlayerPane) else None

    def _tab_menu(self, pos) -> None:
        from PySide6.QtWidgets import QMenu
        bar = self.tabs.tabBar()
        i = bar.tabAt(pos)
        w = self.tabs.widget(i) if i >= 0 else None
        if not isinstance(w, PlayerPane):
            return
        m = QMenu(self)
        for text, method in (("Open web address in Android...\tCtrl+L", "open_url_in_guest"),
                             ("Launch app by package name...\tCtrl+Shift+L", "launch_app"),
                             ("Force-stop app by package name...", "stop_app")):
            m.addAction(text, lambda meth=method, pane=w: getattr(pane, meth)())
        m.exec(bar.mapToGlobal(pos))

    def _with_pane(self, method: str) -> None:
        pane = self._acting_pane or self.current_pane()     # a shortcut typed into a popped-out screen
        self._acting_pane = None
        if pane is None:
            self.statusBar().showMessage("No instance tab focused.", 3000)
            return
        getattr(pane, method)()

    def _volume_popup(self) -> None:
        """BlueStacks-style: the speaker button opens a slider with a mute toggle."""
        from .icons import icon
        pane = self.current_pane()
        if pane is None:
            self.statusBar().showMessage("No instance tab focused.", 3000)
            return
        inst = pane.inst
        pop = QFrame(self, Qt.Popup)
        pop.setFrameShape(QFrame.StyledPanel)
        lay = QVBoxLayout(pop)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)
        pct = QLabel(f"{inst.volume}%", pop)
        pct.setAlignment(Qt.AlignHCenter)
        slider = QSlider(Qt.Vertical, pop)
        slider.setRange(0, 100)
        slider.setValue(int(inst.volume))
        slider.setFixedHeight(140)
        mute = QToolButton(pop)
        mute.setCheckable(True)
        mute.setChecked(bool(inst.muted))
        mute.setAutoRaise(True)
        mute.setIconSize(QSize(20, 20))

        def show_mute():
            mute.setIcon(icon("volume_muted" if inst.muted else "volume", px=20))
            mute.setToolTip("Unmute" if inst.muted else "Mute")
            self._vol_btn.defaultAction().setIcon(
                self._ricon("volume_muted" if inst.muted else "volume"))

        def save():
            self.store.update(inst)
            pane.apply_volume()

        apply_later = QTimer(pop)
        apply_later.setSingleShot(True)
        apply_later.setInterval(120)          # a drag sends a few updates, not hundreds
        apply_later.timeout.connect(save)

        def on_value(v: int):
            inst.volume = v
            pct.setText(f"{v}%")
            if inst.muted and v > 0:          # moving the slider unmutes
                inst.muted = False
                mute.setChecked(False)
                show_mute()
            apply_later.start()

        def on_mute(on: bool):
            inst.muted = on
            show_mute()
            save()

        slider.valueChanged.connect(on_value)
        mute.toggled.connect(on_mute)
        show_mute()
        lay.addWidget(pct)
        lay.addWidget(slider, 0, Qt.AlignHCenter)
        lay.addWidget(mute, 0, Qt.AlignHCenter)
        pop.adjustSize()
        b = self._vol_btn
        pos = b.mapToGlobal(b.rect().topLeft())
        pop.move(pos.x() - pop.width() - 4, pos.y() - pop.height() // 2 + b.height() // 2)
        pop.show()

    def _toggle_mic(self) -> None:
        pane = self.current_pane()
        if pane is None:
            self.statusBar().showMessage("No instance tab focused.", 3000)
            return
        if qemu_engine.is_running(pane.inst) and qemu_engine.audio_driver_for(pane.inst) == "none":
            pane.flash("microphone unavailable: no sound server was found when this instance started")
            return
        pane.inst.microphone = not pane.inst.microphone
        self.store.update(pane.inst)
        pane.apply_microphone()
        pane.flash("microphone " + ("on" if pane.inst.microphone else "off"))

    def _toggle_cam(self) -> None:
        pane = self.current_pane()
        if pane is None:
            self.statusBar().showMessage("No instance tab focused.", 3000)
            return
        pane.inst.camera = not pane.inst.camera
        self.store.update(pane.inst)
        pane.apply_camera()
        dev = pane.inst.camera_device or "system default camera"
        pane.flash("camera " + (f"on ({dev})" if pane.inst.camera else "off"))

    def _show_cam(self) -> None:
        """Rail button: slashed camera = off, camera = on, camera + red dot = in use."""
        from .icons import icon
        pane = self.current_pane()
        if pane is None:
            return
        on, live = bool(pane.inst.camera), pane.cam_shown()
        name = "cam_live" if live else "cam" if on else "cam_off"
        act = self._cam_btn.defaultAction()
        act.setProperty("ostIcon", name)
        act.setIcon(self._ricon(name))
        dev = pane.inst.camera_device or "system default"
        act.setToolTip(f"Camera: in use by an app ({dev}; click to turn off)" if live else
                       f"Camera: on, idle ({dev}; click to turn off)" if on else
                       "Camera: off (click to let apps use the host camera)")

    def _show_gamepad(self) -> None:
        """The game-controls button's tooltip carries where the gamepads go right now."""
        pane = self.current_pane()
        act = self._rail_buttons["keymap"].defaultAction()
        tip = "Game controls: key mapping and gamepad"
        text = pane.gamepad_text() if pane is not None else ""
        act.setToolTip(f"{tip}\n{text}" if text else tip)

    def _show_mic(self) -> None:
        """Rail button: slashed mic = off, mic = on, mic + red dot = an app is recording."""
        from .icons import icon
        pane = self.current_pane()
        if pane is None:
            return
        no_sound = (qemu_engine.is_running(pane.inst)
                    and qemu_engine.audio_driver_for(pane.inst) == "none")
        on, live = bool(pane.inst.microphone) and not no_sound, pane._mic_shown() and not no_sound
        name = "mic_live" if live else "mic" if on else "mic_off"
        act = self._mic_btn.defaultAction()
        act.setProperty("ostIcon", name)
        act.setIcon(self._ricon(name))
        act.setToolTip("Microphone: in use by an app (click to turn off)" if live else
                       "Microphone: on, idle (click to turn off)" if on else
                       "Microphone: off (click to let apps use the host microphone)")
        if no_sound:
            act.setToolTip("Microphone: unavailable (no sound server found, the instance has no audio)")

    def _toggle_input_mode(self) -> None:
        pane = self.current_pane()
        if pane is None:
            return
        new = "vnc" if pane.input_bridge is pane.adb_input else "adb"
        pane.set_input_mode(new)
        self.act_input_mode.setToolTip(
            f"Input: {new.upper()} (click to switch to {'VNC' if new == 'adb' else 'ADB'})")
        pane.flash(f"input pipeline switched to {new}")

    def _on_current_tab(self, idx: int) -> None:
        if self._geo_save.isActive() and self._geo_pane is not None:
            # a move/resize still waiting to be saved belongs to the tab that was in front
            self._geo_save.stop()
            self._save_geometry(self._geo_pane)
        self._with_pane("refresh_adb")
        pane = self.current_pane()
        self._update_titles()
        if pane is not None and pane._status:
            self.statusBar().showMessage(pane._status)       # this tab's text, at once
        self._show_mic()
        self._show_cam()
        if pane is not None and pane.controls is not None:
            from .controls import gamepad
            gamepad.claim(pane.controls.engine)      # the pads follow the tab in front
        self._show_gamepad()
        # the VNC/ADB input toggle only applies to the VNC display
        if pane is not None:
            from .icons import icon
            self._rail_buttons["input_mode"].setVisible(not pane.native)
            self._rescale_rail()
            self._vol_btn.defaultAction().setIcon(
                self._ricon("volume_muted" if pane.inst.muted else "volume"))
            QTimer.singleShot(0, lambda: self._restore_geometry(pane, move=False)
                              or self.fit_to_screen(pane))

    def _close_tab(self, idx: int) -> None:
        w = self.tabs.widget(idx)
        if isinstance(w, PlayerPane):
            stop = False
            if qemu_engine.is_running(w.inst):
                box = QMessageBox(self)
                box.setWindowTitle("Close instance")
                box.setText(f"Shut down {w.inst.name}?")
                box.setInformativeText("Keep running closes only this tab; the instance "
                                       "stays up and can be reopened from the manager.")
                b_stop = box.addButton("Shut down", QMessageBox.DestructiveRole)
                box.addButton("Keep running", QMessageBox.AcceptRole)
                b_cancel = box.addButton(QMessageBox.Cancel)
                box.setDefaultButton(b_stop)
                box.exec()
                if box.clickedButton() is b_cancel:
                    return
                stop = box.clickedButton() is b_stop
            w.shutdown()
            if stop:
                inst = w.inst
                th = _CallThread(lambda: "ok" if qemu_engine.shutdown(inst) else "")
                th.done.connect(lambda ok, n=inst.name: self.statusBar().showMessage(
                    f"{n} shut down" if ok == "ok" else f"{n}: QEMU did not stop", 5000))
                th.start()
                self._bg_threads.append(th)
        self.tabs.removeTab(idx)

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32" and getattr(self, "_chrome_win", False):
            res = self.chrome_native(int(message))        # frame hidden, caption / borders
            if res is not None:
                return res
        msg = _win_msg(message)
        paths = _dropped_paths(msg) if msg is not None and msg.message == _WM_COPYDATA else None
        if msg is not None and msg.message == _WM_EXITSIZEMOVE:
            for pane in self._panes():
                _size_loop(pane.display, False)
        if paths:                     # dropped on a native screen: its pane, else the current
            sender = int(msg.wParam or 0)
            target = self.current_pane()
            for pane in self._panes():
                host = getattr(pane.display, "_hwnd", 0) if pane.native else 0
                if host and sender and (host == sender
                                        or ctypes.windll.user32.IsChild(host, sender)):
                    target = pane
                    break
            if target is not None:
                target.drop_files(paths)
            return True, 1
        if msg is not None and (msg.message == _WM_SIZING or (
                msg.message == _WM_ENTERSIZEMOVE and _sizing_by_mouse(int(msg.hWnd)))):
            # a press on the resize border starts Windows' size loop: hold the picture from
            # there (the first WM_SIZING is one step late); WM_SIZING covers keyboard sizing
            pane = self.current_pane()
            if pane is not None and pane.screen_window is None:
                _size_loop(pane.display, True)
        if msg is not None and msg.message == _WM_SIZING:
            # dragging an edge keeps the Android screen at the guest's aspect (no letterbox
            # strips growing on one side); never touch winId() here, see ScreenWindow
            a = self._aspect_chrome()
            if a is not None and _keep_aspect(msg, int(msg.hWnd), *a):
                return True, 1
        return super().nativeEvent(event_type, message)

    # -- window size: aspect while resizing, per-instance memory (NOTES 10ag.3) ------------
    def _screen_area(self, pane: Optional["PlayerPane"]):
        """The widget the Android screen fills (the instance tab's page), or None when the
        window size does not follow the screen (popped out, maximized, full screen)."""
        if pane is None or pane.screen_window is not None or self.isMaximized() \
                or self.isFullScreen() or self.isMinimized():
            return None
        area = pane.tabs.currentWidget()
        if area is None or area.width() < 10 or area.height() < 10 or area is not pane.display:
            return None           # a log view is showing: the window does not follow the aspect
        return area

    def _aspect_chrome(self):
        """(guest w, guest h, chrome w, chrome h) for WM_SIZING; chrome in physical px."""
        pane = self.current_pane()
        area = self._screen_area(pane)
        if area is None:
            return None
        gw, gh = pane._screen_size()
        dpr = self.devicePixelRatioF()
        chrome_h = self.height() - area.height()
        chrome_w = self.width() - area.width()
        min_h = max(self.minimumSizeHint().height(), self.minimumHeight()) - chrome_h
        min_w = max(self.minimumSizeHint().width(), self.minimumWidth()) - chrome_w
        return (gw, gh, round(chrome_w * dpr), round(chrome_h * dpr),
                round(max(0, min_h) * dpr), round(max(0, min_w) * dpr))

    def _geo_changed(self) -> None:
        """Remember whose geometry changed: the tab in front when it did, not when the timer
        fires (a tab switch inside the 600 ms must not save one instance's size for another)."""
        pane = self.current_pane()
        if pane is not None and not self._geo_save.isActive():
            self._geo_pane = pane
        self._geo_save.start()

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        if self.isVisible():
            self._geo_changed()
            if sys.platform != "win32" and not self._own_resize:
                self._snap.start()

    def moveEvent(self, ev) -> None:
        super().moveEvent(ev)
        if self.isVisible():
            self._geo_changed()

    def _snap_aspect(self) -> None:
        """Linux (no WM_SIZING): after a hand resize settles, bring the other side in line
        with the one the user changed most."""
        pane = self.current_pane()
        area = self._screen_area(pane)
        if area is None:
            return
        gw, gh = pane._screen_size()
        aw, ah = area.width(), area.height()
        chrome_w = self.width() - aw
        min_w = max(self.minimumSizeHint().width(), self.minimumWidth()) - chrome_w
        tw, th = snap_target(aw, ah, self._snap_size, gw, gh, max(0, min_w))
        self._snap_size = (tw, th)
        if (tw, th) != (aw, ah):
            self._resize_area(area, tw, th)

    def _resize_area(self, area, tw: int, th: int) -> None:
        self._own_resize = True
        try:
            self.resize(self.width() - area.width() + int(tw),
                        self.height() - area.height() + int(th))
        finally:
            self._own_resize = False

    def _save_geometry(self, pane: Optional["PlayerPane"] = None) -> None:
        from . import winstate
        if pane is None:
            pane = self.current_pane()
        from shiboken6 import isValid
        if pane is None or pane is not self._geo_pane or not isValid(pane):
            return                       # the tab changed meanwhile: not this one's size
        if pane.screen_window is not None or self.isMinimized() or not self.isVisible():
            return
        old = winstate.get(pane.inst.name)
        if self.isMaximized() or self.isFullScreen():
            if old is not None:
                winstate.put(pane.inst.name, old["x"], old["y"], old["h"], True)
            return
        area = self._screen_area(pane)
        if area is None:
            return
        fg = self.frameGeometry()
        winstate.put(pane.inst.name, fg.x(), fg.y(), area.height(), False)

    def _restore_geometry(self, pane: "PlayerPane", move: bool, tries: int = 0) -> bool:
        """Size (and with move, position) from the instance's saved entry. False = none
        saved; the caller fits the window instead."""
        from PySide6.QtGui import QGuiApplication
        from . import winstate
        from shiboken6 import isValid
        if not isValid(pane) or not isValid(self):
            return True                     # closed while a retry was waiting
        entry = winstate.get(pane.inst.name)
        if entry is None:
            return False
        if pane.screen_window is not None or self.isFullScreen():
            return True
        want_max = bool(entry["max"] and move)
        if self.isMaximized():
            return True
        area = pane.tabs.currentWidget()
        if area is None or area.width() < 10 or area.height() < 10:
            if tries < 10:                  # not laid out yet
                QTimer.singleShot(50, lambda: self._restore_geometry(pane, move, tries + 1))
            return True
        gw, gh = pane._screen_size()
        fg, g = self.frameGeometry(), self.geometry()
        cw, ch = self.width() - area.width(), self.height() - area.height()
        screens = QGuiApplication.screens()
        avail = [(r.x(), r.y(), r.width(), r.height())
                 for r in (sc.availableGeometry() for sc in screens)]
        prim = screens.index(QGuiApplication.primaryScreen()) \
            if QGuiApplication.primaryScreen() in screens else 0
        if not move:                      # a tab switch: size only, from where it is now
            entry = dict(entry, x=fg.x(), y=fg.y())
        # the frame: with the frame hidden (Windows custom chrome) Qt's frameGeometry is not
        # the window's real outline, so it adds nothing
        fdw, fdh = ((0, 0) if getattr(self, "_chrome_win", False) and self._chrome_on
                    else (fg.width() - g.width(), fg.height() - g.height()))
        x, y, sw, sh = winstate.place(entry, gw, gh, (cw + fdw, ch + fdh), avail, prim)
        self._resize_area(area, sw, sh)
        self._snap_size = (sw, sh)
        if move or (x, y) != (fg.x(), fg.y()):
            self._move_frame_to(x, y)
        if want_max:                        # the normal geometry first: un-maximizing returns to it
            self.showMaximized()
        return True

    def _move_frame_to(self, x: int, y: int, tries: int = 0, last=None, expect=None) -> None:
        """Put the window's FRAME at (x, y). On Windows move() does that; on X11 it places the
        client area, and every restart then crept up by a title bar (the saved position is the
        frame's). So after the move, once the window manager has decorated the window, the
        frame is measured and the move repeated with the difference (winstate.corrected_move).
        `expect` is where the frame should be after our last correction; a frame somewhere
        else means the user dragged the window meanwhile, and the correcting stops."""
        from . import winstate
        from shiboken6 import isValid
        if not isValid(self):
            return
        if last is None:
            last = (x, y)
            self.move(x, y)
        if sys.platform == "win32" or self.isMaximized() or self.isFullScreen():
            return
        fg, g = self.frameGeometry(), self.geometry()
        decorated = fg.height() > g.height() or fg.width() > g.width() or fg.y() < g.y()
        if not decorated and tries < 12:        # the manager has not framed the window yet
            QTimer.singleShot(100, lambda: self._move_frame_to(x, y, tries + 1, last))
            return
        if expect is not None and (abs(fg.x() - expect[0]) > 4 or abs(fg.y() - expect[1]) > 4):
            return                              # the user moved the window: leave it
        nxt = winstate.corrected_move((x, y), (fg.x(), fg.y()), last)
        if nxt is not None and tries < 12 and abs(nxt[0] - x) < 300 and abs(nxt[1] - y) < 300:
            self.move(*nxt)
            exp = (fg.x() + nxt[0] - last[0], fg.y() + nxt[1] - last[1])
            QTimer.singleShot(150, lambda: self._move_frame_to(x, y, tries + 1, nxt, exp))

    def fit_to_screen(self, pane: Optional["PlayerPane"] = None) -> None:
        """Resize the window so the Screen tab has exactly the guest's aspect ratio (no
        letterbox strips), keeping the current screen height where it fits on the desktop."""
        pane = pane or self.current_pane()
        if pane is None or pane.screen_window is not None or self.isMaximized() \
                or self.isFullScreen():
            return
        gw, gh = pane._screen_size()
        disp = pane.display
        if disp.width() < 10 or disp.height() < 10:
            return
        chrome_w = self.width() - disp.width()
        chrome_h = self.height() - disp.height()
        avail = self.screen().availableGeometry() if self.screen() else None
        max_w = (avail.width() * 0.9 if avail else 1600) - chrome_w
        max_h = (avail.height() * 0.9 if avail else 900) - chrome_h
        # keep the current screen height (landscape) or width (portrait), within the desktop
        th = min(max(disp.height(), 360), max_h)
        tw = th * gw / gh
        if tw > max_w:
            tw, th = max_w, max_w * gh / gw
        self.resize(int(round(tw)) + chrome_w, int(round(th)) + chrome_h)

    def restart_instance(self, inst: Instance, after_boot=None) -> None:
        """Stop QEMU, start it again with fresh props, reopen the tab; after_boot(pane)
        runs once the new pane exists (it should wait for the guest itself)."""
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, PlayerPane) and w.inst.name == inst.name:
                w.shutdown()
                self.tabs.removeTab(i)
                break
        self.statusBar().showMessage(f"restarting {inst.name}...")

        def job():
            qemu_engine.shutdown(inst)
            res = qemu_engine.start(inst, self.store.global_settings)
            if not res.ok:
                raise RuntimeError(res.error or "; ".join(res.warnings) or "start failed")
            return "ok"
        th = _CallThread(job, self)

        def started(_):
            pane = self.open_instance(inst)
            if after_boot:
                after_boot(pane)
        th.done.connect(started)
        th.failed.connect(lambda e: QMessageBox.critical(self, "Restart failed",
                                                         f"{inst.name}: {e}"))
        th.start()
        self._bg_threads.append(th)

    # -- manager-facing API -------------------------------------------------------------
    def open_instance(self, inst: Instance) -> PlayerPane:
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, PlayerPane) and w.inst.name == inst.name:
                self.tabs.setCurrentIndex(i)
                return w
        pane = PlayerPane(inst, self.store, self)
        # only the tab in front writes to the shared status bar (a background tab's refresh
        # used to overwrite it with its own instance, NOTES 10ao.3)
        pane.statusChanged.connect(
            lambda text, p=pane: self.statusBar().showMessage(text) if p is self.current_pane() else None)
        pane.micChanged.connect(lambda on, live, p=pane: self._on_mic_changed(p))
        if pane.controls is not None:
            # keys typed into the native screen never reach Qt: QEMU is told the shortcuts
            eng = pane.controls.engine
            eng.set_hotkeys([a.shortcut().toString() for a in self._host_actions()])
            eng.hotkey.connect(lambda seq, p=pane: self._on_hotkey(p, seq))
        pane.camChanged.connect(lambda p=pane: self._on_mic_changed(p))
        pane.gamepadChanged.connect(lambda p=pane: self._show_gamepad() if p is self.current_pane() else None)
        pane.tabs.tabBar().setVisible(self.layout_mode != "simple")
        i = self.tabs.addTab(pane, QIcon(), inst.name)
        self.tabs.setTabToolTip(i, f"{inst.name}: adb {inst.adb_port}, "
                                   f"vnc {inst.vnc_port}, {inst.resolution}@{inst.dpi}dpi")
        self.tabs.setCurrentIndex(i)
        self._apply_layout_mode()
        pane.apply_display_bg()
        pane.start()
        pane.refresh_adb()
        # after the layout settles: the instance's saved size (and position, for the window's
        # first tab), else fitted to the guest's aspect
        first = self.tabs.count() == 1
        QTimer.singleShot(0, lambda: self._restore_geometry(pane, move=first)
                          or self.fit_to_screen(pane))
        return pane

    def apply_microphone(self, inst: Instance) -> None:
        """Manager-facing: the instance's microphone setting changed."""
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, PlayerPane) and w.inst.name == inst.name:
                w.inst.microphone = inst.microphone
                w.apply_microphone()

    def apply_camera(self, inst: Instance) -> None:
        """Manager-facing: the instance's camera setting changed."""
        for p in self._panes():
            if p.inst.name == inst.name:
                p.inst.camera, p.inst.camera_device = inst.camera, inst.camera_device
                p.apply_camera()

    def apply_clipboard(self, inst: Instance) -> None:
        """Manager-facing: the instance's clipboard sharing setting changed."""
        for p in self._panes():
            if p.inst.name == inst.name:
                p.inst.clipboard = inst.clipboard
                p.inst.guest_links = getattr(inst, "guest_links", "ask")
                p.apply_clipboard()

    def apply_gamepad(self, inst: Instance) -> None:
        """Manager-facing: the instance's gamepad setting changed."""
        for i in range(self.tabs.count()):
            w = self.tabs.widget(i)
            if isinstance(w, PlayerPane) and w.inst.name == inst.name:
                w.inst.gamepad = inst.gamepad
                w.apply_gamepad()

    def _on_mic_changed(self, pane: PlayerPane) -> None:
        i = self.tabs.indexOf(pane)
        if i >= 0:      # recording / filming: a dot on the tab so it shows from another tab
            marks = [m for m, on in (("mic", pane._mic_shown()), ("cam", pane.cam_shown())) if on]
            self.tabs.setTabText(i, pane.inst.name + ("  ● " + " ".join(marks) if marks else ""))
        if pane is self.current_pane():
            self._show_mic()
            self._show_cam()

    def close_quietly(self) -> None:
        """Close without asking (the manager is exiting and stops every instance itself)."""
        self._quiet_close = True
        self.close()

    def _panes(self) -> list[PlayerPane]:
        return [w for w in (self.tabs.widget(i) for i in range(self.tabs.count()))
                if isinstance(w, PlayerPane)]

    def closeEvent(self, ev) -> None:
        if self._geo_save.isActive():
            self._geo_save.stop()
            self._save_geometry()
        panes = self._panes()
        running = [p.inst for p in panes if qemu_engine.is_running(p.inst)]
        stop = False
        if running and not getattr(self, "_quiet_close", False):
            names = ", ".join(i.name for i in running)
            box = QMessageBox(self)
            box.setWindowTitle("Close player")
            box.setIcon(QMessageBox.Question)
            box.setText(f"Shut down {'all running instances' if len(running) > 1 else names}?")
            box.setInformativeText(
                (f"Running: {names}.\n\n" if len(running) > 1 else "")
                + "Keep running closes only this window; the instances stay up and can be "
                  "reopened from the manager.")
            b_stop = box.addButton("Shut down" + (" all" if len(running) > 1 else ""),
                                   QMessageBox.DestructiveRole)
            box.addButton("Keep running", QMessageBox.AcceptRole)
            b_cancel = box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(b_stop)
            box.exec()
            if box.clickedButton() is b_cancel:
                ev.ignore()
                return
            stop = box.clickedButton() is b_stop
        self._quiet_close = False
        for p in panes:
            p.shutdown()
        self.tabs.clear()                     # reopening from the manager starts fresh tabs
        if stop:
            th = _CallThread(lambda: ",".join(i.name for i in running
                                              if not qemu_engine.shutdown(i)), None)
            th.done.connect(lambda bad: bad and QMessageBox.warning(
                None, "OpenStacks", f"QEMU did not stop: {bad}"))
            th.start()
            self._bg_threads.append(th)
        super().closeEvent(ev)


def main() -> None:
    """python -m openstacks.player - opens the manager which can spawn players."""
    from .manager import run_manager     # late import: avoid cycle
    raise SystemExit(run_manager())


if __name__ == "__main__":
    main()
