"""Game controls for one player pane: the engine, the foreground app, overlay, menu.

The game in front decides which controls file applies, like BlueStacks: the session polls
the guest's resumed activity over adb and loads that package's `.cfg` (store.py) when it
changes. With no local file, BlueStacks' own file for the game is downloaded (cloud.py).
"""
from __future__ import annotations

import re
import threading
import time
from typing import Optional

from PySide6.QtCore import QObject, QRect, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QMenu

from .. import paths
from ..qemu_engine import ENGINE, controls_port
from . import cloud, store
from .bscfg import ControlsFile
from . import padnative
from .engine import Engine
from .runtime import Pan
from .overlay import Overlay

_RESUMED = re.compile(r"(?:mResumedActivity|topResumedActivity)[:=].*? u\d+ ([\w.]+)/")
_ROTATION = re.compile(r"^rotation ([0-3])\s*$", re.M)


class PackageWatch(QThread):
    """Polls the guest's foreground package and display rotation (adb dumpsys) every
    1.5 s."""
    package = Signal(str)
    rotation = Signal(int)           # the guest's display rotation, every poll
    home = Signal(str)               # the guest's HOME activity's package (once)
    polled = Signal(str, int)        # every poll: foreground package, rotation (-1 = unknown)

    def __init__(self, adb, is_running, parent=None):
        super().__init__(parent)
        self.adb = adb
        self.is_running = is_running
        self._stop = False
        self._last = None
        self._home_known = False

    def _resolve_home(self) -> None:
        """The package the guest resolves HOME to (rotation.py), once per watch."""
        try:
            out = self.adb.shell("cmd", "package", "resolve-activity", "--brief", "-a",
                                 "android.intent.action.MAIN", "-c",
                                 "android.intent.category.HOME", timeout=5) or ""
        except Exception:
            return
        self._home_known = True
        m = re.search(r"^([\w.]+)/", out.strip().splitlines()[-1] if out.strip() else "", re.M)
        if m:
            self.home.emit(m.group(1))

    def run(self) -> None:
        while not self._stop:
            pkg = None
            if self.is_running():
                if not self._home_known and self._last is not None:
                    self._resolve_home()
                try:
                    out = self.adb.shell("sh", "-c", "dumpsys activity activities | grep -E "
                                         "'mResumedActivity|topResumedActivity'; "
                                         "dumpsys display | grep -m1 mOverrideDisplayInfo | "
                                         "grep -o -E 'rotation [0-3]'",
                                         timeout=5)
                    m = _RESUMED.search(out or "")
                    pkg = m.group(1) if m else None
                    r = _ROTATION.search(out or "")
                    if r:
                        self.rotation.emit(int(r.group(1)))
                    if pkg:
                        self.polled.emit(pkg, int(r.group(1)) if r else -1)
                except Exception:
                    pkg = None
            if pkg and pkg != self._last:
                self._last = pkg
                self.package.emit(pkg)
            for _ in range(15):
                if self._stop:
                    return
                time.sleep(0.1)

    def stop(self) -> None:
        self._stop = True
        self.wait(3000)


class ControlsSession(QObject):
    status = Signal(str)
    editor_requested = Signal()
    _fetch_done = Signal(str, str)       # package, cloud.fetch result (from a worker thread)
    gamepad_chosen = Signal(str)         # the menu picked a gamepad routing setting
    home_requested = Signal()            # gamepad Guide while the pads go to Android

    def __init__(self, inst, adb, display, parent=None, download=lambda: True):
        super().__init__(parent)
        self.inst = inst
        self.download = download         # Settings > "Download game controls"
        self._fetches: set[str] = set()
        self.adb = adb
        self.display = display
        self.package = ""
        self.cfg_path = None
        self.engine = Engine(controls_port(inst), self,
                             token=lambda: ENGINE.channel_token(inst.name))
        self.engine.status.connect(self.status)
        self.engine.text.connect(self._type_text)
        self.engine.home.connect(self.home_requested)
        self.engine.changed.connect(lambda: self.overlay.update())
        self.engine.gamepad_setting = self._gamepad_setting()
        self.watch = PackageWatch(adb, lambda: ENGINE.is_running(inst), self)
        self.watch.package.connect(self._on_package)
        self.watch.rotation.connect(self._on_guest_rotation)
        self._rot_mismatch = 0
        # home screen back to its rotation after a portrait app (rotation.py, NOTES 10ag.1)
        from ..rotation import HomeRotation
        self.home_rotation = HomeRotation(
            self._send_now, enabled=not str(getattr(inst, "image", "")).startswith("Nougat"))
        self.watch.polled.connect(self.home_rotation.on_poll)
        self.watch.home.connect(self.home_rotation.on_home_package)
        self._fetch_done.connect(self._fetched)
        self.overlay = Overlay(self._screen_rect, self._overlay_controls, self._aiming,
                               lambda: self.display.window())
        self.editor = None
        self._view = QTimer(self, interval=250)
        self._view.timeout.connect(self._sync_view)

    # -- lifecycle
    def start(self) -> None:
        self.engine.start()
        self.watch.start()
        self.overlay.start()
        self._view.start()

    def stop(self) -> None:
        if self.editor is not None:
            self.editor.dirty = False
            self.editor.close_editor()
        self._view.stop()
        self._fetch_done.disconnect()
        self.watch.stop()
        self.overlay.stop()
        self.overlay.deleteLater()
        self.engine.stop()

    def _send_now(self, line: str) -> bool:
        """One controls-channel line, written at once; False when the channel is closed."""
        if not self.engine.ch.is_open:
            return False
        self.engine.ch.send(line)
        self.engine.ch.flush()
        return True

    # -- gamepad routing (padnative.py)
    def _gamepad_setting(self) -> str:
        v = getattr(self.inst, "gamepad", padnative.GAMEPAD_AUTO)
        return v if v in padnative.GAMEPAD_MODES else padnative.GAMEPAD_AUTO

    def apply_gamepad(self) -> None:
        """The instance's Gamepad setting (Auto / Game controls / Android) changed."""
        self.engine.gamepad_setting = self._gamepad_setting()
        self.engine.update_route()
        self.status.emit(self.engine.routing_text())

    # -- geometry
    def _screen_rect(self) -> Optional[QRect]:
        d = self.display
        if not d.isVisible() or not d.window().isVisible() or d.window().isMinimized():
            return None
        if getattr(d, "_container", True) is None:      # nothing embedded yet
            return None
        r = d._target_rect() if hasattr(d, "_target_rect") else d.rect()
        return QRect(d.mapToGlobal(r.topLeft()), r.size())

    def _sync_view(self) -> None:
        r = self._screen_rect()
        if r is None:
            return
        w, h = self.inst.res_wh()
        if getattr(self.display, "rotation", lambda: 0)() & 1:
            w, h = h, w
        self.engine.set_geometry(r.width(), r.height(), w, h)

    def _overlay_controls(self) -> list[dict]:
        if not self.engine.enabled or not self.engine.scheme:
            return []
        # only controls whose conditions hold (a Smart scheme shows what the screen allows)
        return [c.raw for c in self.engine.controls if c.active]

    def _aiming(self) -> bool:
        return any(isinstance(c, Pan) and c.captures_mouse() for c in self.engine.controls)

    # -- the game in front
    def _on_guest_rotation(self, rot: int) -> None:
        """Repair a rotation the guest never reported (hcal 7). Android 7 reports only
        after its rotation animation, and a rotation made before the display is ready
        (Lawnchair going portrait at boot) has none: the window stayed landscape while
        the guest drew portrait, sideways. Two polls in a row (~3 s) leave a normal
        report time to arrive first."""
        if rot == self.engine.orient or not self.engine.ch.is_open:
            self._rot_mismatch = 0
            return
        self._rot_mismatch += 1
        if self._rot_mismatch >= 2:
            self._rot_mismatch = 0
            self.engine.ch.send(f"o {rot}")
            self.engine.ch.flush()

    def _on_package(self, pkg: str) -> None:
        self.package = pkg
        self.engine.package = pkg
        self.reload()
        self.engine.update_route()       # also while the editor holds the controls
        self._maybe_fetch(pkg)

    def _maybe_fetch(self, pkg: str, force: bool = False) -> None:
        """Ask BlueStacks for this game's controls when we have no local file (ours or an
        installed BlueStacks one): the first time, and then now and then for updates."""
        if not pkg or pkg in self._fetches or store.local(pkg):
            return
        if not force and (not self.download() or not cloud.due(pkg)):
            return
        self._fetches.add(pkg)
        if not self.engine.scheme:
            self.status.emit(f"game controls: looking for BlueStacks' controls for {pkg}...")

        def work() -> None:              # a daemon thread: never holds up closing
            result = cloud.fetch(pkg)
            try:
                self._fetch_done.emit(pkg, result)   # queued to the GUI thread
            except RuntimeError:
                pass                     # the session is gone
        threading.Thread(target=work, name=f"controls-fetch {pkg}", daemon=True).start()

    def _fetched(self, pkg: str, result: str) -> None:
        self._fetches.discard(pkg)
        if pkg != self.package:
            return
        if result in ("new", "updated"):
            self.reload()
            self.status.emit(self.describe() + (" (downloaded from BlueStacks)"
                                                if result == "new" else
                                                " (updated from BlueStacks)"))
        elif result == "same":
            self.status.emit(self.describe() + " (BlueStacks' file is up to date)")
        elif not self.engine.scheme:
            self.status.emit(self.describe() + {
                "offline": " (downloads are turned off in Settings)",
                "none": " (BlueStacks has none either)",
                "error": " (could not reach BlueStacks; will retry later)"}.get(result, ""))

    def reload(self, keep_disabled: bool = False) -> None:
        if self.editor is not None and not keep_disabled:
            return                       # the editor owns the controls until it closes
        path = store.find(self.package)
        cfg = None
        if path:
            try:
                cfg = ControlsFile.load(path)
            except (OSError, ValueError) as e:
                self.status.emit(f"game controls: {path.name}: {e}")
        self.cfg_path = path
        self.engine.load(cfg)
        if self.editor is not None:
            self.engine.set_enabled(False)
        self.overlay.sync()
        self.status.emit(self.describe())

    def describe(self) -> str:
        e = self.engine
        if not e.scheme:
            return f"game controls: none for {self.package or 'this app'}"
        s = (f"game controls: {self.package} - scheme '{e.scheme.name}', "
             f"{len(e.controls)} controls")
        if e.unsupported:
            s += " (not yet supported: " + ", ".join(
                f"{n} {t}" for t, n in sorted(e.unsupported.items())) + ")"
        if e.scheme.smart:
            s += "; on-screen detection pending"   # the engine reports the outcome
        return s

    # -- the controls editor
    def open_editor(self):
        """The editor side panel for the game in front (None if no game is known)."""
        if self.editor is not None:
            return self.editor
        if not self.package:
            self.status.emit("game controls: open a game first")
            return None
        from .editor import ControlsEditor
        self._was_enabled = self.engine.enabled
        self.engine.set_enabled(False)
        self.overlay.wanted, self._overlay_was = False, self.overlay.wanted
        self.overlay.sync()
        self.editor = ControlsEditor(self)
        self.editor.closed.connect(self._editor_closed)
        return self.editor

    def _editor_closed(self) -> None:
        ed, self.editor = self.editor, None
        if ed is not None:
            ed.setParent(None)
            ed.deleteLater()
        self.engine.set_enabled(getattr(self, "_was_enabled", True))
        self.overlay.wanted = getattr(self, "_overlay_was", True)
        self.reload()

    def _type_text(self, text: str) -> None:
        try:
            self.adb.shell("input", "text", text.replace(" ", "%s"), timeout=10)
        except Exception:
            pass

    # -- the sidebar button's menu
    def menu(self, parent) -> QMenu:
        m = QMenu(parent)
        e = self.engine
        m.addAction("Controls editor...", lambda: self.editor_requested.emit())
        m.addSeparator()
        a = m.addAction("Game controls on")
        a.setCheckable(True)
        a.setChecked(e.enabled)
        a.toggled.connect(e.set_enabled)
        a = m.addAction("Show key overlay")
        a.setCheckable(True)
        a.setChecked(self.overlay.wanted)
        a.toggled.connect(self._set_overlay)
        if e.cfg and len(e.cfg.schemes) > 1:
            sm = m.addMenu("Control scheme")
            g = QActionGroup(sm)
            for s in e.cfg.schemes:
                act = sm.addAction(s.name + ("  (smart)" if s.smart else ""))
                act.setCheckable(True)
                act.setChecked(e.scheme is s)
                g.addAction(act)
                act.triggered.connect(lambda _=False, n=s.name: self._pick_scheme(n))
        gm = m.addMenu("Gamepad goes to")
        gg = QActionGroup(gm)
        for mode in padnative.GAMEPAD_MODES:
            act = gm.addAction(padnative.GAMEPAD_LABELS[mode] + (
                "  (Android for controller games, else game controls)"
                if mode == padnative.GAMEPAD_AUTO else ""))
            act.setCheckable(True)
            act.setChecked(e.gamepad_setting == mode)
            gg.addAction(act)
            act.triggered.connect(lambda _=False, v=mode: self.gamepad_chosen.emit(v))
        gi = gm.addAction(e.routing_text())
        gi.setEnabled(False)
        m.addSeparator()
        info = m.addAction(self.describe())
        info.setEnabled(False)
        m.addSeparator()
        if store.bluestacks_dirs():
            m.addAction("Import controls from BlueStacks", self._import_bluestacks)
        if cloud.valid_package(self.package) and not store.local(self.package):
            m.addAction("Check BlueStacks for this game's controls",
                        lambda: self._maybe_fetch(self.package, force=True))
        m.addAction("Open controls folder", self._open_folder)
        m.addAction("Reload controls", self.reload)
        return m

    def _set_overlay(self, on: bool) -> None:
        self.overlay.wanted = on
        self.overlay.sync()

    def _pick_scheme(self, name: str) -> None:
        cfg = self.engine.cfg
        if cfg is None:
            return
        cfg.select(name)
        self.engine.load(cfg, name)
        if self.cfg_path and self.cfg_path.parent == paths.CONTROLS_DIR:
            try:
                cfg.save()                        # remember the choice (our copy only)
            except OSError:
                pass
        self.status.emit(self.describe())

    def _import_bluestacks(self) -> None:
        copied, skipped = store.import_bluestacks()
        self.status.emit(f"game controls: imported {copied} file(s) from BlueStacks"
                         + (f", kept {skipped} existing" if skipped else ""))
        self.reload()

    def _open_folder(self) -> None:
        paths.CONTROLS_DIR.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(paths.CONTROLS_DIR)))
