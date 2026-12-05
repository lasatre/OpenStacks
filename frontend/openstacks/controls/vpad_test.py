"""Test hook: a scriptable SDL virtual game controller inside the front-end process.

SDL's joystick state is per process, so a pad scripted from outside cannot reach the real
app. With `OST_VIRTUAL_PAD=<port>` set, gamepad.py starts `serve()`: a localhost TCP
listener taking one command per line, driving a virtual pad that SDL maps like an Xbox
controller (the app then treats it as any other pad):

    attach | detach          plug / unplug the pad
    b <n> <0|1>              SDL_GameControllerButton n (A=0 B=1 X=2 Y=3 BACK=4 GUIDE=5
                             START=6 LSTICK=7 RSTICK=8 LB=9 RB=10 UP=11 DOWN=12 LEFT=13 RIGHT=14)
    a <n> <value>            SDL_GameControllerAxis n (LX LY RX RY LT RT), -32768..32767;
                             triggers rest at -32768 (0 is half pressed)
    setting <auto|controls|android>
                             the Gamepad routing of every open player tab (in memory only,
                             not saved to instances.conf)
    launch <instance name>   start that instance and open its player tab (manager.launch_by_name)
    owner <instance name>    give the pads to that tab's engine (as selecting the tab does)
    native <package> <0|1>   as an "N" line from QEMU (hcall 22: enableNativeGamePad of an app),
                             for packages no image reports a flag for
    rumbles | rumbles clear  the rumble requests the pad received (SDL calls the virtual pad's
                             rumble callback with (low, high) at the start, and (0, 0) when the
                             duration ran out or was cancelled): "ok 65535,65535 0,0"
    ping                     answers "ok"

Replies "ok" or "err ...". Not used in normal runs.
"""
from __future__ import annotations

import ctypes
import socket
import threading

_JOYSTICK_TYPE_GAMECONTROLLER = 1


class _VirtualDesc(ctypes.Structure):
    """SDL_VirtualJoystickDesc (SDL 2.0.16+, version 1): the callbacks make rumble testable."""
    _fields_ = [("version", ctypes.c_uint16), ("type", ctypes.c_uint16),
                ("naxes", ctypes.c_uint16), ("nbuttons", ctypes.c_uint16),
                ("nhats", ctypes.c_uint16), ("vendor_id", ctypes.c_uint16),
                ("product_id", ctypes.c_uint16), ("padding", ctypes.c_uint16),
                ("button_mask", ctypes.c_uint32), ("axis_mask", ctypes.c_uint32),
                ("name", ctypes.c_char_p), ("userdata", ctypes.c_void_p),
                ("Update", ctypes.c_void_p), ("SetPlayerIndex", ctypes.c_void_p),
                ("Rumble", ctypes.c_void_p), ("RumbleTriggers", ctypes.c_void_p),
                ("SetLED", ctypes.c_void_p), ("SendEffect", ctypes.c_void_p)]


_RUMBLE_CB = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_uint16, ctypes.c_uint16)
_started = False


def _bridge():
    """A QObject living in the GUI thread: the listener thread must not touch widgets."""
    from PySide6.QtCore import QObject, Signal

    class Bridge(QObject):
        setting = Signal(str)
        native = Signal(str)
        owner = Signal(str)
        launch = Signal(str)

        def __init__(self):
            super().__init__()
            self.setting.connect(self._apply)
            self.native.connect(self._native)
            self.owner.connect(self._owner)
            self.launch.connect(self._launch)

        def _launch(self, name: str) -> None:
            from PySide6.QtWidgets import QApplication
            for w in QApplication.topLevelWidgets():
                if hasattr(w, "launch_by_name"):
                    w.launch_by_name(name)

        def _owner(self, name: str) -> None:
            from PySide6.QtWidgets import QApplication
            from . import gamepad
            for w in QApplication.topLevelWidgets():
                for pane in w.findChildren(QObject):
                    inst = getattr(pane, "inst", None)
                    if getattr(pane, "controls", None) is not None and getattr(inst, "name", "") == name:
                        gamepad.claim(pane.controls.engine)

        def _native(self, text: str) -> None:
            from PySide6.QtWidgets import QApplication
            for w in QApplication.topLevelWidgets():
                for pane in w.findChildren(QObject):
                    if getattr(pane, "controls", None) is not None and hasattr(pane, "_gamepad_chosen"):
                        pane.controls.engine._on_line("N " + text)

        def _apply(self, mode: str) -> None:
            from PySide6.QtWidgets import QApplication
            for w in QApplication.topLevelWidgets():
                for pane in w.findChildren(QObject):
                    if getattr(pane, "controls", None) is not None and hasattr(pane, "_gamepad_chosen"):
                        e = pane.controls.engine     # in memory only: never saved to instances.conf
                        e.gamepad_setting = mode
                        e.update_route()
    return Bridge()


class VirtualPad:
    def __init__(self, sdl):
        self.sdl = sdl
        self.bridge = None
        self.index = -1
        self.iid = -1                    # SDL instance id (what Gamepads reports as the pad id)
        self.joy = None
        self.rumbles: list[tuple[int, int]] = []     # (low, high) per callback, in order
        self._rumble_cb = _RUMBLE_CB(self._on_rumble)
        sdl.SDL_JoystickAttachVirtual.argtypes = [ctypes.c_int] * 4
        sdl.SDL_JoystickAttachVirtual.restype = ctypes.c_int
        sdl.SDL_JoystickDetachVirtual.argtypes = [ctypes.c_int]
        sdl.SDL_JoystickOpen.argtypes = [ctypes.c_int]
        sdl.SDL_JoystickOpen.restype = ctypes.c_void_p
        sdl.SDL_JoystickClose.argtypes = [ctypes.c_void_p]
        sdl.SDL_JoystickSetVirtualButton.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint8]
        sdl.SDL_JoystickSetVirtualAxis.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int16]
        sdl.SDL_JoystickInstanceID.argtypes = [ctypes.c_void_p]

    def _on_rumble(self, _ud, low: int, high: int) -> int:
        self.rumbles.append((low, high))
        return 0

    def attach(self) -> str:
        if self.joy:
            return "err already attached"
        if hasattr(self.sdl, "SDL_JoystickAttachVirtualEx"):
            d = _VirtualDesc()
            d.version = 1
            d.type = _JOYSTICK_TYPE_GAMECONTROLLER
            d.naxes, d.nbuttons, d.nhats = 6, 15, 0
            d.name = b"OpenStacks virtual pad"
            d.Rumble = ctypes.cast(self._rumble_cb, ctypes.c_void_p).value
            self.sdl.SDL_JoystickAttachVirtualEx.argtypes = [ctypes.POINTER(_VirtualDesc)]
            self.sdl.SDL_JoystickAttachVirtualEx.restype = ctypes.c_int
            self.index = self.sdl.SDL_JoystickAttachVirtualEx(ctypes.byref(d))
        else:
            self.index = self.sdl.SDL_JoystickAttachVirtual(_JOYSTICK_TYPE_GAMECONTROLLER, 6, 15, 0)
        if self.index < 0:
            return "err attach failed"
        self.joy = self.sdl.SDL_JoystickOpen(self.index)
        if self.joy:
            self.iid = self.sdl.SDL_JoystickInstanceID(self.joy)
            # a trigger at rest is the axis minimum, not its centre
            for ax in (4, 5):
                self.sdl.SDL_JoystickSetVirtualAxis(self.joy, ax, -32768)
        return "ok" if self.joy else "err open failed"

    def detach(self) -> str:
        if not self.joy:
            return "err not attached"
        self.sdl.SDL_JoystickClose(self.joy)
        self.sdl.SDL_JoystickDetachVirtual(self.index)
        self.joy, self.index, self.iid = None, -1, -1
        return "ok"

    def command(self, text: str) -> str:
        p = text.split()
        try:
            if p[0] == "ping":
                return "ok"
            if p[0] == "attach":
                return self.attach()
            if p[0] == "detach":
                return self.detach()
            if p[0] == "rumbles":
                if len(p) > 1 and p[1] == "clear":
                    self.rumbles.clear()
                    return "ok"
                return "ok " + " ".join(f"{a},{b}" for a, b in self.rumbles)
            if p[0] == "native" and len(p) == 3 and p[2] in ("0", "1") and self.bridge:
                self.bridge.native.emit(f"{p[2]} {p[1]}")
                return "ok"
            if p[0] == "launch" and len(p) == 2 and self.bridge:
                self.bridge.launch.emit(p[1])
                return "ok"
            if p[0] == "owner" and len(p) == 2 and self.bridge:
                self.bridge.owner.emit(p[1])
                return "ok"
            if p[0] == "setting" and p[1] in ("auto", "controls", "android"):
                if self.bridge is None:
                    return "err no bridge"
                self.bridge.setting.emit(p[1])
                return "ok"
            if not self.joy:
                return "err not attached"
            if p[0] == "b":
                self.sdl.SDL_JoystickSetVirtualButton(self.joy, int(p[1]), int(p[2]) & 1)
                return "ok"
            if p[0] == "a":
                v = max(-32768, min(32767, int(p[2])))
                self.sdl.SDL_JoystickSetVirtualAxis(self.joy, int(p[1]), v)
                return "ok"
        except (IndexError, ValueError):
            pass
        return "err bad command"


def serve(sdl, port: int) -> None:
    """Start the listener once per process (a second Gamepads in the same process skips it)."""
    global _started
    if _started:
        return
    srv = socket.socket()
    try:
        srv.bind(("127.0.0.1", port))
    except OSError:
        return
    _started = True
    srv.listen(2)
    pad = VirtualPad(sdl)
    try:
        pad.bridge = _bridge()           # serve() runs in the GUI thread (Gamepads.__init__)
    except Exception:
        pad.bridge = None

    def loop():
        while True:
            conn, _ = srv.accept()
            with conn, conn.makefile("rw", encoding="ascii", newline="\n") as f:
                for text in f:
                    f.write(pad.command(text) + "\n")
                    f.flush()

    threading.Thread(target=loop, name="vpad-test", daemon=True).start()
