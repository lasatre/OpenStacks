"""OpenStacks instance manager - the BlueStacks-multi-instance analogue.

QMainWindow laid out like a multi-instance manager (look and colours: manager_ui.py):
  * toolbar: Select all, Sort by, Search,
  * a scrolling list of instance rows (checkbox, thumbnail, name, Android version,
    Start/Stop, settings, clone, delete, expand for details),
  * bottom bar: + Instance, batch Start/Stop/Delete of the checked rows, app Settings, About,
  * double-click a row opens-or-focuses the instance's player tab (PlayerWindow).

Run via:  python -m openstacks.manager
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from dataclasses import replace
from typing import Optional

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QProgressDialog,
                               QFormLayout, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QMainWindow, QMenu, QMessageBox, QPushButton,
                               QScrollArea, QSpinBox, QVBoxLayout, QWidget)

from . import __version__, paths
from .manager_ui import (TOKENS, InstanceRow, TitleBar, _tool, android_label, android_rank,
                         retint, statusbar_stylesheet, stylesheet)
from .adb import Adb, AdbError
from .config import Instance, KNOWN_DEVICES, Store
from .qemu_engine import ENGINE as qemu_engine


def brand_is_dark() -> bool:
    from . import brand
    return brand.is_dark()


def run_app() -> QApplication:
    """QApplication with the shared QEMU-engine + Store singletons ready."""
    if QApplication.instance() is None:
        # Linux: no OpenGL behind the app's back (NOTES 10ad: Qt Multimedia's frame conversion
        # made a GLX context and Qt aborted when GLX had no driver); set before any window
        from .camera import cpu_frame_conversion
        cpu_frame_conversion()
    app = QApplication.instance() or QApplication([])
    app.setOrganizationName("OpenStacks")
    from . import brand
    brand.apply(app)
    store = Store()        # ensure instances.conf is parsed once
    brand.apply_theme(app, store.global_settings.theme)
    from . import clipboard
    clipboard.install_hook()           # tells text copied before we started from newer copies
    try:                               # frame files of QEMUs stopped while no front-end ran
        from .qemu_engine import ENGINE, sweep_stale_camera_shm
        sweep_stale_camera_shm(ENGINE.is_running)
    except Exception:                  # noqa: BLE001 - housekeeping never blocks the start
        pass
    return app


# -- thumbnail generation ---------------------------------------------------------

def make_thumb_placeholder(inst: Instance, running: bool,
                           max_w: int = 128, max_h: int = 72, name: bool = True) -> QPixmap:
    """Simple painted placeholder: resolution box + name + state dot (name=False: no name,
    for the small thumbnail of a list row)."""
    w, h = inst.res_wh()
    pm = QPixmap(max_w, max_h)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    # brand colors: indigo tile, teal/indigo accents when running
    p.setPen(QColor(running and "#6366F1" or "#3a3d5c"))
    p.setBrush(QColor(running and "#272463" or "#1E1B4B"))
    p.drawRoundedRect(6, 6, max_w - 13, max_h - 13, 6, 6)
    p.setPen(QColor(running and "#FFFFFF" or "#A5B4FC"))
    if name:
        p.drawText(QRect(8, 10, max_w - 18, 20), Qt.AlignCenter, inst.name)
    p.setPen(QColor("#8b8fc7"))
    p.drawText(QRect(8, max_h - 30, max_w - 18, 14),
               Qt.AlignCenter, f"{w}x{h} @{inst.dpi}")
    p.setBrush(QColor(running and "#2DD4BF" or "#555b66"))
    p.setPen(Qt.NoPen)
    p.drawEllipse(8, 8, 8, 8)
    p.end()
    return pm


# Running instances' thumbnails (NOTES 10af.2): a raw `adb exec-out screencap` (works with
# the native display, where QEMU has no frame of its own: GR_READBACK=0), at most one fetch in
# flight per instance and one every THUMB_INTERVAL seconds, only while the manager is visible.
THUMB_INTERVAL = 5.0
THUMB_W = 256                 # 2x the list's 128x72 icon, for high-DPI screens


def thumb_from_raw(w: int, h: int, fmt: int, pixels: bytes, max_w: int = THUMB_W):
    """Scaled-down QImage of a raw screencap, or None for a frame not worth showing (an
    unknown pixel format, or an all-dark frame: the boot screen or a screen that is off).
    QImage only: this runs in a worker thread, where QPixmap must not be used."""
    qfmt = {1: QImage.Format_RGBA8888, 2: QImage.Format_RGBX8888,
            5: QImage.Format_ARGB32}.get(fmt)       # 5 = BGRA bytes = ARGB32 little-endian
    if qfmt is None:
        return None
    img = QImage(pixels, w, h, w * 4, qfmt)
    small = img.scaled(max_w, max_w * 9 // 16, Qt.KeepAspectRatio,     # fits the 16:9 box
                       Qt.SmoothTransformation).convertToFormat(QImage.Format_RGB32)
    gray = small.convertToFormat(QImage.Format_Grayscale8)
    bits = gray.constBits()
    lum = bytes(bits)[:gray.bytesPerLine() * gray.height()]
    if not lum or max(lum) < 16:
        return None
    return small


class _ThumbThread(QThread):
    """Fetches one screenshot thumbnail via adb (raw screencap, scaled here)."""
    done = Signal(str, object)          # instance name, QImage|None

    def __init__(self, inst: Instance, adb: Adb, parent=None):
        super().__init__(parent)
        self.inst, self.adb = inst, adb

    def run(self) -> None:
        img = None
        try:
            w, h, fmt, px = self.adb.screencap_raw(timeout=10)
            img = thumb_from_raw(w, h, fmt, px)
        except Exception:                   # adb offline, booting etc. -> keep what we have
            img = None
        self.done.emit(self.inst.name, img)


# -- dialogs ------------------------------------------------------------------------

class _PortEdit(QLineEdit):
    """Digits only, at most five of them, and the whole value is selected when it gets focus (a
    click into the pre-filled port used to append: 5555 + 5601 = 55555601, NOTES 10ao.2)."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        from PySide6.QtCore import QRegularExpression
        from PySide6.QtGui import QRegularExpressionValidator
        self.setMaxLength(5)
        self.setValidator(QRegularExpressionValidator(QRegularExpression(r"\d{0,5}"), self))

    def focusInEvent(self, e) -> None:
        super().focusInEvent(e)
        QTimer.singleShot(0, self.selectAll)


class InstanceEditDialog(QDialog):
    """Create / edit an instance (name, cpus, ram, dpi, resolution, adb port,
    pci device set flags, extra -append tokens)."""

    def __init__(self, inst: Instance | None = None, parent=None,
                 suggested_adb_port: int = 5555, store: Store | None = None):
        super().__init__(parent)
        self._store = store
        self._inst = inst
        self.setWindowTitle("Edit instance" if inst else "New instance")
        i = inst or Instance()
        form = QFormLayout(self)

        self.ed_name = QLineEdit(i.name)
        self.ed_name.setPlaceholderText("Pie64-style name (letters/digits/_)")

        from . import images
        self.cb_image = QComboBox()
        have = set(images.installed_images())
        for info in images.catalog():
            state = "ready" if info.name in have else f"download {info.size / 2**20:,.0f} MB"
            self.cb_image.addItem(f"Android {info.android} - {info.name} ({state})", info.name)
        k = self.cb_image.findData(i.image)
        self.cb_image.setCurrentIndex(k if k >= 0 else self.cb_image.findData("Pie64"))
        self.cb_image.setEnabled(inst is None)
        form.addRow("Name", self.ed_name)
        form.addRow("Android", self.cb_image)

        self.sp_cpus = QSpinBox()
        self.sp_cpus.setRange(1, 32)
        self.sp_cpus.setValue(i.cpus)
        form.addRow("vCPUs", self.sp_cpus)

        self.sp_ram = QSpinBox()
        self.sp_ram.setRange(256, 65536)
        self.sp_ram.setSuffix(" MB")
        self.sp_ram.setValue(i.ram_mb)
        form.addRow("RAM", self.sp_ram)

        self.ed_res = QLineEdit(i.resolution)
        self.ed_res.setPlaceholderText("WxH e.g. 1600x900")
        form.addRow("Resolution", self.ed_res)

        self.sp_dpi = QSpinBox()
        self.sp_dpi.setRange(120, 640)
        self.sp_dpi.setValue(i.dpi)
        form.addRow("DPI", self.sp_dpi)

        self.ed_adbport = _PortEdit(str(i.adb_port if inst else suggested_adb_port))
        self.ed_adbport.setToolTip("1024-65535, not used by another instance (the monitor, game "
                                   "controls and camera ports of other instances count too)")
        form.addRow("ADB host port", self.ed_adbport)

        self.ed_devices = QLineEdit(i.devices)
        self.ed_devices.setToolTip(f"CSV of PCI device set flags; known: {', '.join(KNOWN_DEVICES)}")
        form.addRow("PCI devices", self.ed_devices)

        self.cb_renderer = QComboBox()
        self.cb_renderer.addItem("Open renderer (gfxstream)", "gfxstream")
        if "bluestacks" in paths.RENDERERS:     # Windows only
            self.cb_renderer.addItem("BlueStacks (needs BlueStacks 5 installed)", "bluestacks")
        k = self.cb_renderer.findData(getattr(i, "renderer", "gfxstream"))
        self.cb_renderer.setCurrentIndex(max(k, 0))
        if len(paths.RENDERERS) > 1:
            form.addRow("GPU renderer", self.cb_renderer)
        else:
            self.cb_renderer.hide()

        self.cb_cpu = QComboBox()
        self.cb_cpu.addItem("Compatible (default)", "compatible")
        self.cb_cpu.addItem("Host CPU (AVX-512 etc.)", "host")
        self.cb_cpu.setCurrentIndex(max(0, self.cb_cpu.findData(i.cpu_model)))
        self.cb_cpu.setToolTip(
            "Compatible: a fixed feature set (SSE4, AVX2, ...) that boots the same on every PC. "
            "Host: the guest sees your CPU's own features (AVX-512, VAES, ...). Tested on AMD "
            "Zen 4 with Android 9 and 13; try it if a game wants more instructions, and go back "
            "to Compatible if anything misbehaves. Takes effect at the next start.")
        form.addRow("CPU model", self.cb_cpu)

        self.cb_bstver = QComboBox()
        self.cb_bstver.addItem("BlueStacks 5.21.550 (default)", "")
        self.cb_bstver.addItem("BlueStacks 5.22.296 (newer game rules)", "5.22.296.1002")
        k = self.cb_bstver.findData(i.bst_version)
        if k < 0 and i.bst_version:
            self.cb_bstver.addItem(i.bst_version, i.bst_version)
            k = self.cb_bstver.count() - 1
        self.cb_bstver.setCurrentIndex(max(0, k))
        self.cb_bstver.setToolTip(
            "The BlueStacks version the guest is told it runs on. BlueStacks' per-game rules "
            "(game fixes, hotfix list) are switched on by version; 5.22 enables the newer ones, "
            "including Vulkan settings this emulator has no support for. Takes effect at the next start.")
        form.addRow("Reported version", self.cb_bstver)

        self.ck_notes = QCheckBox("Show Android notifications on the desktop")
        self.ck_notes.setChecked(bool(getattr(i, "notifications", True)))
        form.addRow("Notifications", self.ck_notes)

        self.ck_mic = QCheckBox("Let Android apps use the host microphone")
        self.ck_mic.setChecked(bool(getattr(i, "microphone", False)))
        self.ck_mic.setToolTip("Off by default. Applies at once to a running instance; the "
                               "player shows an indicator while an app is recording.")
        form.addRow("Microphone", self.ck_mic)

        # camera (NOTES 10ad): Off / the system default / one of the host's cameras
        self.cb_camera = QComboBox()
        self.cb_camera.addItem("Off", None)
        try:
            from .camera import default_camera, list_cameras
            cams, dflt = list_cameras(), default_camera()
        except Exception:                     # no Qt Multimedia: only Off / Default
            cams, dflt = [], ""
        self.cb_camera.addItem("System default camera" + (f" ({dflt})" if dflt else ""), "")
        for c in cams:
            self.cb_camera.addItem(c, c)
        want = getattr(i, "camera_device", "") or ""
        if want and want not in cams:
            self.cb_camera.addItem(f"{want} (not connected)", want)
        self.cb_camera.setCurrentIndex(
            max(0, self.cb_camera.findData(want)) if getattr(i, "camera", False) else 0)
        self.cb_camera.setToolTip(
            "Off by default. Android apps see a back and a front camera; both show this host "
            "camera. It is opened only while an app uses it, and the player shows an "
            "indicator then. Applies at once to a running instance.")
        form.addRow("Camera", self.cb_camera)

        self.cb_gamepad = QComboBox()
        self.cb_gamepad.addItem("Auto: Android for controller games, else game controls",
                                "auto")
        self.cb_gamepad.addItem("Game controls: gamepad buttons are key-mapping inputs", "controls")
        self.cb_gamepad.addItem("Android: a real controller inside Android", "android")
        self.cb_gamepad.setCurrentIndex(max(0, self.cb_gamepad.findData(
            getattr(i, "gamepad", "auto"))))
        self.cb_gamepad.setToolTip(
            "Where a connected gamepad goes. It is never both: in Android mode the guest sees "
            "a 'BlueStacks Virtual Gamepad' and the game controls get nothing.")
        form.addRow("Gamepad", self.cb_gamepad)

        # shared clipboard (NOTES 10ae)
        self.cb_clip = QComboBox()
        self.cb_clip.addItem("Both ways", "both")
        self.cb_clip.addItem("Host to Android only", "to_android")
        self.cb_clip.addItem("Android to host only", "to_host")
        self.cb_clip.addItem("Off", "off")
        self.cb_clip.setCurrentIndex(max(0, self.cb_clip.findData(
            getattr(i, "clipboard", "both"))))
        self.cb_clip.setToolTip(
            "Copy and paste text between Windows/Linux and Android (text only, up to 4000 "
            "characters host to Android). The host clipboard only reaches the instance you "
            "are working in. Needs the native display.")
        form.addRow("Clipboard", self.cb_clip)

        # links an Android app asks to open in the host's browser (hcall 26, NOTES 10ah.5)
        self.cb_links = QComboBox()
        self.cb_links.addItem("Ask me each time", "ask")
        self.cb_links.addItem("Never", "never")
        self.cb_links.setCurrentIndex(max(0, self.cb_links.findData(
            getattr(i, "guest_links", "ask"))))
        self.cb_links.setToolTip(
            "What happens when an Android app asks to open a web address in your browser. "
            "Ask shows the site and the address first (http and https only, never a local or "
            "private network address); Never ignores the request. Links you open yourself from "
            "the player (Ctrl+L, dropping a link) are not affected.")
        form.addRow("Links from Android", self.cb_links)

        # shared folder (NOTES 10ab): a host folder (removable drives too) that Android
        # mounts at /mnt/windows/BstSharedFolder; also speeds up Import / Files transfers
        self.ed_share = QLineEdit(getattr(i, "shared_folder", "") or "")
        self.ed_share.setPlaceholderText("off - choose a folder or a drive to share it")
        b_share = QPushButton("Browse...")
        b_share.clicked.connect(self._pick_share)
        b_clear = QPushButton("Off")
        b_clear.setToolTip("Stop sharing a folder")
        b_clear.clicked.connect(lambda: self.ed_share.setText(""))
        self.ck_share_ro = QCheckBox("Read-only for Android: apps can open the files but "
                                     "not change, add or delete them")
        self.ck_share_ro.setChecked(bool(getattr(i, "shared_folder_ro", False)))
        share_row = QHBoxLayout()
        share_row.addWidget(self.ed_share, 1)
        share_row.addWidget(b_share)
        share_row.addWidget(b_clear)
        share_box = QVBoxLayout()
        share_box.addLayout(share_row)
        share_box.addWidget(self.ck_share_ro)
        hint = QLabel("In Android: <b>/mnt/windows/BstSharedFolder</b> (file managers and apps "
                      "that take a path). Takes effect at the next start of the instance.")
        hint.setWordWrap(True)
        share_box.addWidget(hint)
        form.addRow("Shared folder", share_box)

        self.ed_append = QLineEdit(i.extra_append)
        self.ed_append.setPlaceholderText("extra kernel args / KEY=VALUE props for -append")
        form.addRow("Extra -append", self.ed_append)

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def port_problem(self) -> str:
        """Empty when the ADB port is fine, else the message to show (nothing is saved then)."""
        from .config import parse_port
        try:
            port = parse_port(self.ed_adbport.text(), "ADB port")
        except ValueError as e:
            return str(e)
        if self._store is None:
            return ""
        if self._inst is not None and port == self._inst.adb_port:
            return ""                    # not changed: not judged (its other ports may already overlap)
        if self._inst is None:
            # a new instance: its VNC/monitor ports are chosen at creation, so judge only ADB
            who = self._store._taken_ports().get(port)
            return f"ADB port {port} is already used by {who}" if who else ""
        probe = replace(self._inst, adb_port=port)
        return "\n".join(self._store.changed_port_problems(self._inst, probe))

    def accept(self) -> None:
        msg = self.port_problem()
        if msg:
            QMessageBox.critical(self, "Invalid port", msg)
            self.ed_adbport.setFocus()
            return
        super().accept()

    def _pick_share(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Folder to share with Android",
                                             self.ed_share.text().strip())
        if d:
            self.ed_share.setText(os.path.normpath(d))

    def apply_to(self, inst: Instance) -> None:
        inst.name = self.ed_name.text().strip()
        inst.cpus = int(self.sp_cpus.value())
        inst.ram_mb = int(self.sp_ram.value())
        inst.resolution = self.ed_res.text().strip() or "1600x900"
        inst.dpi = int(self.sp_dpi.value())
        try:
            inst.adb_port = int(self.ed_adbport.text().strip())
        except ValueError:
            pass                     # accept() has refused anything that is not a valid port
        inst.devices = self.ed_devices.text().strip()
        inst.extra_append = self.ed_append.text().strip()
        inst.renderer = self.cb_renderer.currentData()
        inst.cpu_model = self.cb_cpu.currentData()
        inst.bst_version = self.cb_bstver.currentData() or ""
        inst.notifications = self.ck_notes.isChecked()
        inst.microphone = self.ck_mic.isChecked()
        cam = self.cb_camera.currentData()
        inst.camera = cam is not None
        if cam is not None:                   # Off keeps the last chosen device
            inst.camera_device = cam
        inst.gamepad = self.cb_gamepad.currentData() or "auto"
        inst.clipboard = self.cb_clip.currentData() or "both"
        inst.guest_links = self.cb_links.currentData() or "ask"
        share = self.ed_share.text().strip()
        inst.shared_folder = os.path.normpath(share) if share else ""
        inst.shared_folder_ro = self.ck_share_ro.isChecked()
        if self.cb_image.isEnabled():
            inst.image = self.cb_image.currentData()


# -- main window ---------------------------------------------------------------------

class ManagerWindow(QMainWindow):
    micFailed = Signal(str)             # set-microphone worker -> GUI thread
    updateFound = Signal(object)        # update-check thread -> GUI thread (NOTES 10aj.3)
    statusMsg = Signal(str)             # launch worker (hotfix refresh) -> status bar

    def __init__(self, parent=None):
        super().__init__(parent)
        self.store = Store()
        # the shutdown's guest sync uses the configured adb (NOTES 10af.1)
        qemu_engine.adb_path = self.store.global_settings.resolved_adb_path() or None
        from . import hotfix
        hotfix.configure(self.store.global_settings)    # online_refresh etc. for image installs too
        self.statusMsg.connect(lambda m: self.statusBar().showMessage(m, 15000))
        qemu_engine.status = self.statusMsg.emit
        try:                    # a 0.5.0 clone got another instance's ports (NOTES 10ao.8)
            fixed = self.store.repair_ports(qemu_engine.is_running)
        except (ValueError, OSError):
            fixed = []
        if fixed:
            self._announce_port_repair(fixed)
        self.setWindowTitle("OpenStacks")            # also the taskbar / Alt+Tab text
        # own themed title bar unless OST_NATIVE_FRAME=1 (or the platform can't move a
        # frameless window: TitleBar.moveFailed -> _go_native)
        self._frameless = os.environ.get("OST_NATIVE_FRAME", "") != "1"
        # Windows: keep the real window styles (resize, Aero Snap, animations) and hide the
        # frame in nativeEvent (winframe.py); elsewhere: a frameless window moved/resized by
        # the window system (startSystemMove / startSystemResize)
        self._winframe = self._frameless and sys.platform == "win32"
        if self._frameless and not self._winframe:
            self.setWindowFlag(Qt.FramelessWindowHint, True)
        self.resize(780, 600)
        self._want_size = QSize(780, 600)
        self.setMinimumSize(430, 340)

        self._rows: dict[str, InstanceRow] = {}
        self._current = ""
        self._compact = self._tiny = False
        self.setCentralWidget(self._build_ui())
        self.statusBar().setSizeGripEnabled(False)
        self._edge_cursor = False
        self._apply_frame()
        QApplication.instance().installEventFilter(self)

        self.statusBar().showMessage("Tip: double-click an instance to open its player; tick several to start, stop or delete them together.")
        self.micFailed.connect(lambda m: self.statusBar().showMessage(m, 8000))
        self._player = None          # PlayerWindow, created lazily
        self._thumbs: dict[str, QPixmap] = {}
        self._thumb_pending: set[str] = set()
        self._thumb_threads: list[_ThumbThread] = []
        self._thumb_due: dict[str, float] = {}     # instance -> monotonic time of next fetch
        self._threads: list[QThread] = []

        self.refresh()
        QTimer.singleShot(400, self._preflight)
        QTimer.singleShot(2500, self._start_update_check)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(2000)      # gentle running-state refresh

    # -- update notice ---------------------------------------------------------------------
    def _build_update_bar(self, parent) -> QWidget:
        bar = QWidget(parent)
        bar.setObjectName("mgrUpdate")
        row = QHBoxLayout(bar)
        row.setContentsMargins(14, 6, 10, 6)
        self._update_label = QLabel(bar)
        self._update_label.setOpenExternalLinks(True)
        self._update_label.setTextFormat(Qt.RichText)
        row.addWidget(self._update_label, 1)
        close = QPushButton("Dismiss", bar)
        close.setFlat(True)
        close.clicked.connect(self._dismiss_update)
        row.addWidget(close)
        bar.setVisible(False)
        self._update_tag = ""
        self.updateFound.connect(self._show_update)
        return bar

    def _start_update_check(self) -> None:
        g = self.store.global_settings
        if not g.update_check:
            return
        import threading
        from . import updatecheck
        threading.Thread(target=lambda: self.updateFound.emit(updatecheck.check(g)),
                         name="update-check", daemon=True).start()

    def _show_update(self, rel) -> None:
        if not rel:
            return
        import html
        self._update_tag = rel["tag"]
        self._update_label.setText(
            f"OpenStacks {html.escape(rel['tag'])} is available - "
            f"<a href=\"{html.escape(rel['url'])}\">release page</a>")
        self._update_bar.setVisible(True)

    def _dismiss_update(self) -> None:
        from . import updatecheck
        updatecheck.dismiss(self._update_tag)
        self._update_bar.setVisible(False)

    # -- layout ----------------------------------------------------------------------------
    def _build_ui(self) -> QWidget:
        from . import brand
        root = QWidget(self)
        root.setObjectName("mgrRoot")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        self.title_bar = TitleBar("OpenStacks", root)
        self.title_bar.helpClicked.connect(self._about)
        self.title_bar.menuClicked.connect(self._show_menu)
        self.title_bar.minimizeClicked.connect(self.showMinimized)
        self.title_bar.maximizeClicked.connect(self._toggle_maximize)
        self.title_bar.closeClicked.connect(self.close)
        self.title_bar.moveFailed.connect(self._go_native)
        self.title_bar.system_caption = self._winframe     # Windows moves it by HTCAPTION
        lay.addWidget(self.title_bar)
        self._update_bar = self._build_update_bar(root)
        lay.addWidget(self._update_bar)

        # toolbar: Select all | Sort by | Search
        bar = QWidget(root)
        bar.setObjectName("mgrBar")
        tb = QHBoxLayout(bar)
        tb.setContentsMargins(14, 10, 14, 8)
        tb.setSpacing(10)
        self.cb_all = QCheckBox("Select all", bar)
        self.cb_all.clicked.connect(self._select_all)
        tb.addWidget(self.cb_all)
        tb.addStretch(1)
        self.sort_box = QComboBox(bar)
        self.sort_box.setObjectName("sortBox")
        for label, key in (("Sort by: Name", "name"), ("Sort by: Status", "status"),
                           ("Sort by: Android", "android"), ("Sort by: Created", "created")):
            self.sort_box.addItem(label, key)
        self.sort_box.currentIndexChanged.connect(lambda _i: self._layout_rows(force=True))
        tb.addWidget(self.sort_box)
        self.search = QLineEdit(bar)
        self.search.setObjectName("search")
        self.search.setPlaceholderText("Search")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self._layout_rows(force=True))
        tb.addWidget(self.search)
        lay.addWidget(bar)

        # the list
        self.scroll = QScrollArea(root)
        self.scroll.setObjectName("mgrScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        holder = QWidget()
        holder.setObjectName("mgrList")
        self._rows_lay = QVBoxLayout(holder)
        self._rows_lay.setContentsMargins(0, 0, 0, 0)
        self._rows_lay.setSpacing(0)
        self._empty = QLabel(holder)
        self._empty.setAlignment(Qt.AlignCenter)
        self._empty.setProperty("muted", True)
        self._empty.setContentsMargins(0, 40, 0, 0)
        self._rows_lay.addWidget(self._empty)
        self._rows_lay.addStretch(1)
        self.scroll.setWidget(holder)
        lay.addWidget(self.scroll, 1)

        # bottom bar: + Instance, batch actions | version, Settings, About
        bot = QWidget(root)
        bot.setObjectName("mgrBottom")
        bl = QHBoxLayout(bot)
        bl.setContentsMargins(14, 10, 14, 10)
        bl.setSpacing(8)
        self.btn_new = QPushButton("+ Instance", bot)
        self.btn_new.setObjectName("primary")
        self.btn_new.setToolTip("Create a new instance")
        self.btn_new.clicked.connect(self._new)
        bl.addWidget(self.btn_new)
        self.batch_btns: dict[str, QPushButton] = {}
        for key, text, tip, slot in (
                ("start", "Start", "Start the ticked instances", self._batch_start),
                ("stop", "Stop", "Shut down the ticked instances", self._batch_stop),
                ("delete", "Delete", "Delete the ticked instances", self._batch_delete)):
            b = QPushButton(text, bot)
            b.setObjectName("secondary")
            b.setProperty("danger", key == "delete")
            b.setToolTip(tip)
            b.clicked.connect(slot)
            bl.addWidget(b)
            self.batch_btns[key] = b
        bl.addStretch(1)
        ver = QLabel(f"OpenStacks v{__version__}", bot)
        ver.setProperty("muted", True)
        bl.addWidget(ver)
        lay.addWidget(bot)
        self._apply_theme(root)
        self._update_batch()
        return root

    def _apply_theme(self, root=None) -> None:
        from . import brand
        root = root or self.centralWidget()
        dark = brand.is_dark()
        self._tokens = TOKENS["dark" if dark else "light"]
        root.setStyleSheet(stylesheet(self._tokens))
        self.title_bar.retint(self._tokens["icon"])
        if getattr(self, "_dwm_done", False):
            self._win_dwm()
        self.title_bar.set_maximized(self.isMaximized(), self._tokens["icon"])
        self.statusBar().setStyleSheet(statusbar_stylesheet(self._tokens))
        self.update()
        for r in self._rows.values():
            r.retint(self._tokens["icon"])

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        compact, tiny = self.width() < 640, self.width() < 560
        if (compact, tiny) != (self._compact, self._tiny):
            self._compact, self._tiny = compact, tiny
            for r in self._rows.values():
                r.set_compact(compact, tiny)
            pass

    # -- frameless window --------------------------------------------------------------------
    EDGE = 5                                    # px of the window edge that resizes

    def _show_menu(self) -> None:
        m = QMenu(self)
        m.setObjectName("mgrMenu")
        m.setStyleSheet(stylesheet(self._tokens))
        m.addAction("OpenStacks settings...", self._app_settings)
        m.addAction("About OpenStacks", self._about)
        b = self.title_bar.btns["menu"]
        m.popup(b.mapToGlobal(b.rect().bottomLeft()))
        m.aboutToHide.connect(m.deleteLater)

    def _toggle_maximize(self) -> None:
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def _go_native(self) -> None:
        """The platform refused a system move: give the window its normal frame back."""
        if not self._frameless:
            return
        self._frameless = False
        geo = self.geometry()
        self.setWindowFlag(Qt.FramelessWindowHint, False)
        self.show()
        self.setGeometry(geo)
        self._apply_frame()

    def _apply_frame(self) -> None:
        fl = self._frameless
        self.title_bar.setVisible(fl)
        m = 1 if fl and not self._winframe and not (self.isMaximized() or self.isFullScreen()) else 0
        self.setContentsMargins(m, m, m, m)          # room for the 1 px outline (paintEvent)
        if hasattr(self, "_tokens"):
            self.title_bar.set_maximized(self.isMaximized(), self._tokens["icon"])
        self.update()

    def paintEvent(self, ev) -> None:
        super().paintEvent(ev)
        if self._frameless and not self._winframe \
                and not (self.isMaximized() or self.isFullScreen()):
            p = QPainter(self)
            p.setPen(QColor(self._tokens["border"]))
            p.drawRect(self.rect().adjusted(0, 0, -1, -1))
            p.end()

    def _edges_at(self, gpos) -> Qt.Edges:
        pos = self.mapFromGlobal(gpos)
        r, e = self.rect(), self.EDGE
        edges = Qt.Edges()
        if pos.x() < e:
            edges |= Qt.LeftEdge
        if pos.x() >= r.width() - e:
            edges |= Qt.RightEdge
        if pos.y() < e:
            edges |= Qt.TopEdge
        if pos.y() >= r.height() - e:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def _edge_shape(edges) -> Qt.CursorShape:
        h = bool(edges & (Qt.LeftEdge | Qt.RightEdge))
        v = bool(edges & (Qt.TopEdge | Qt.BottomEdge))
        if h and v:
            diag = bool(edges & Qt.LeftEdge) == bool(edges & Qt.TopEdge)
            return Qt.SizeFDiagCursor if diag else Qt.SizeBDiagCursor
        return Qt.SizeHorCursor if h else Qt.SizeVerCursor

    def eventFilter(self, obj, ev) -> bool:
        """Edge / corner resize of the frameless window (system resize: snapping, Wayland
        and X11 handled by the window system). No margins while maximized."""
        t = ev.type()
        if (not self._frameless or self._winframe or t not in (QEvent.MouseMove, QEvent.MouseButtonPress)
                or not isinstance(obj, QWidget) or obj.window() is not self
                or self.isMaximized() or self.isFullScreen()):
            if self._edge_cursor and not (self._frameless and t == QEvent.MouseMove):
                QApplication.restoreOverrideCursor()
                self._edge_cursor = False
            return False
        edges = self._edges_at(ev.globalPosition().toPoint())
        if not edges:
            if self._edge_cursor:
                QApplication.restoreOverrideCursor()
                self._edge_cursor = False
            return False
        if t == QEvent.MouseMove and not self._edge_cursor:
            QApplication.setOverrideCursor(QCursor(self._edge_shape(edges)))
            self._edge_cursor = True
        elif t == QEvent.MouseMove:
            QApplication.changeOverrideCursor(QCursor(self._edge_shape(edges)))
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            wh = self.windowHandle()
            if wh is not None and wh.startSystemResize(edges):
                return True
        return False

    def nativeEvent(self, event_type, message):
        if self._winframe and bytes(event_type) == b"windows_generic_MSG":
            from . import winframe
            res = winframe.handle(self, int(message))
            if res is not None:
                return res
        return super().nativeEvent(event_type, message)

    def _win_dwm(self) -> None:
        if not self._winframe:
            return
        from . import winframe
        c = QColor(self._tokens["border"])
        winframe.apply_dwm(int(self.winId()), brand_is_dark(), (c.red(), c.green(), c.blue()))

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        if self._winframe and not getattr(self, "_dwm_done", False):
            self._dwm_done = True
            from . import winframe
            winframe.refresh_frame(int(self.winId()))      # first WM_NCCALCSIZE with our hook
            self._win_dwm()
            # the window was created for client + frame; with the frame gone, ask for the size again
            QTimer.singleShot(0, lambda: None if self.isMaximized() else self.resize(self._want_size))

    def _app_settings(self) -> None:
        from .settings import SettingsDialog
        SettingsDialog(self.store, self).exec()

    def _about(self) -> None:
        from . import brand
        dlg = QDialog(self)
        dlg.setWindowTitle("About OpenStacks")
        lay = QVBoxLayout(dlg)
        logo = QLabel(dlg)
        logo.setPixmap(brand.logo(96, stacked=True))
        logo.setAlignment(Qt.AlignCenter)
        lay.addWidget(logo)
        text = QLabel(dlg)
        text.setTextFormat(Qt.RichText)
        text.setWordWrap(True)
        text.setOpenExternalLinks(True)
        text.setText(
            f"<p align=center><b>OpenStacks {__version__}</b><br>"
            "Licensed under the GNU GPL v2.0 or later<br>"
            "<a href='https://github.com/lasatre/OpenStacks'>github.com/lasatre/OpenStacks</a></p>"
            "<p>Runs de-bloated BlueStacks 5 Android images through QEMU"
            "<p>Not affiliated with or endorsed by BlueStacks or now.gg. BlueStacks 5 must "
            "be installed for its renderer.</p>"
            "<p><b>Third-party software</b>: QEMU (GPL-2.0), Qt / PySide6 (LGPL-3.0), "
            "7-Zip (LGPL-2.1), Sora font (OFL-1.1); downloaded on demand: Lawnchair "
            "(GPL-3.0), Kitsune Magisk (GPL-3.0), Android platform-tools (Google). "
            "See THIRD-PARTY.md.</p>")
        lay.addWidget(text)
        bb = QDialogButtonBox(QDialogButtonBox.Close, parent=dlg)
        bb.rejected.connect(dlg.reject)
        lay.addWidget(bb)
        dlg.resize(460, 0)
        dlg.exec()

    # -- first-run prerequisite check ------------------------------------------------------
    def _preflight(self) -> None:
        from . import checks
        problems = checks.run(self.store.global_settings, self.store.instances())
        if not problems:
            return
        box = QMessageBox(self)
        box.setWindowTitle("OpenStacks setup")
        box.setIcon(QMessageBox.Warning)
        box.setText("Some things OpenStacks needs are missing:")
        box.setInformativeText("\n\n".join(f"\u2022 {p.title}: {p.detail}" for p in problems))
        fix = None
        if any(p.key == "adb" and p.fixable for p in problems):
            fix = box.addButton("Download platform-tools", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if fix is not None and box.clickedButton() is fix:
            self._download_adb()

    def _download_adb(self) -> None:
        from . import checks
        dlg = QProgressDialog("Downloading Android platform-tools from Google...", "", 0, 0, self)
        dlg.setWindowTitle("OpenStacks setup")
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        dlg.show()

        def done(path):
            dlg.close()
            self.statusBar().showMessage(f"adb ready: {path}", 8000)

        def failed(msg):
            dlg.close()
            QMessageBox.warning(self, "OpenStacks setup", f"platform-tools download failed: {msg}")
        th = _LaunchThread(checks.download_platform_tools, self)
        th.done.connect(done)
        th.failed.connect(failed)
        th.start()
        self._threads.append(th)

    def changeEvent(self, ev) -> None:            # light/dark switch; maximize/restore
        if ev.type() == QEvent.WindowStateChange and hasattr(self, "title_bar"):
            self._apply_frame()
        if ev.type() == QEvent.PaletteChange and hasattr(self, "title_bar"):
            from . import brand
            self._apply_theme()
        super().changeEvent(ev)

    # -- helpers --------------------------------------------------------------------------
    def _selected_name(self) -> Optional[str]:
        """The row last clicked / acted on (what the single-instance actions work on)."""
        return self._current if self._current in self._rows else None

    def _announce_port_repair(self, msgs: list[str]) -> None:
        """Status bar, each instance's activity log, and one dialog (not modal) listing what moved:
        a changed ADB port breaks `adb connect` lines and scripts (NOTES 10ao.9)."""
        from . import activity
        for m in msgs:
            name, _, text = m.partition(": ")
            if name in self.store._instances:
                activity.append(name, text)
        QTimer.singleShot(0, lambda: self.statusBar().showMessage("; ".join(msgs), 20000))

        def show() -> None:
            box = QMessageBox(QMessageBox.Information, "Ports changed", "Some instances shared ports "
                              "with another instance and were given new ones:", QMessageBox.Ok, self)
            box.setInformativeText("\n".join(msgs) + "\n\nIf you connect to an instance with adb or "
                                   "another tool, use its new ADB port (shown in the list).")
            box.setAttribute(Qt.WA_DeleteOnClose)
            box.show()
        QTimer.singleShot(300, show)

    def _is_running(self, name: str) -> bool:
        return qemu_engine.is_running(name)

    # -- list rendering ---------------------------------------------------------------------
    def _activate(self, name=None) -> None:
        """Double-click: boot the instance if it is stopped, then show its player."""
        if name:
            self._set_current(name)
        self._launch()

    def _set_current(self, name: str) -> None:
        self._current = name
        for n, r in self._rows.items():
            r.set_current(n == name)

    def _on(self, fn):
        """Row signal -> the unchanged single-instance action, on that row."""
        def slot(name: str) -> None:
            self._set_current(name)
            fn()
        return slot

    def _make_row(self, name: str) -> InstanceRow:
        r = InstanceRow(name, self.scroll.widget())
        r.picked.connect(self._set_current)
        r.activated.connect(self._activate)
        r.checkedChanged.connect(lambda _n, _on: self._update_batch())
        r.startStop.connect(self._on(self._start_stop))
        r.openPlayer.connect(self._on(self._open_player))
        r.settings.connect(self._on(self._edit_settings))
        r.cloneReq.connect(self._on(self._clone))
        r.deleteReq.connect(self._on(self._delete))
        r.setDefault.connect(self._on(self._set_default))
        r.set_compact(self._compact, self._tiny)
        r.retint(self._tokens["icon"])
        return r

    def _start_stop(self) -> None:
        name = self._selected_name()
        if name and qemu_engine.state(name) == "running":
            self._stop()
        elif name:
            self._launch()

    def refresh(self) -> None:
        insts = self.store.instances()
        names = [i.name for i in insts]
        for gone in [n for n in self._rows if n not in names]:     # deleted / renamed away
            r = self._rows.pop(gone)
            self._rows_lay.removeWidget(r)
            r.deleteLater()
        default = self.store.default_name()
        self._order = {n: k for k, n in enumerate(names)}
        for inst in insts:
            state = qemu_engine.state(inst.name)        # stopped | running | stopping
            running = state != "stopped"
            err = "; ".join(inst.validate())
            if not running:                 # a stopped instance shows its placeholder again
                self._thumbs.pop(inst.name, None)
                self._thumb_due.pop(inst.name, None)
            pm = self._thumbs.get(inst.name)
            dpr = self.devicePixelRatioF()
            if pm is None:
                small = make_thumb_placeholder(inst, running, 160, 90, name=False)
                big = make_thumb_placeholder(inst, running, 416, 234)
            else:
                small = big = pm
            small = self._fit(small, InstanceRow.THUMB, dpr)
            big = self._fit(big, InstanceRow.BIG_THUMB, dpr)
            row = self._rows.get(inst.name)
            if row is None:
                row = self._rows[inst.name] = self._make_row(inst.name)
                if not self._current:
                    self._current = inst.name
            row.update_row(
                state=state, android=android_label(inst.image), is_default=inst.name == default,
                err=err, pixmap=small, big_pixmap=big, tooltip=err or
                f"{inst.name}: adb 127.0.0.1:{inst.adb_port}",
                facts={"Android": android_label(inst.image) + f"  ({inst.image})",
                       "Display": f"{inst.resolution} @ {inst.dpi} dpi",
                       "CPU / RAM": f"{inst.cpus} vCPU · {inst.ram_mb} MB",
                       "ADB": f"127.0.0.1:{inst.adb_port}", "VNC": str(inst.vnc_port),
                       "Status": state.capitalize()})
            row.set_current(inst.name == self._current)
            if state == "running":
                self._maybe_fetch_thumb(inst)
        self._layout_rows()
        self._update_batch()

    @staticmethod
    def _fit(pm: QPixmap, size: QSize, dpr: float) -> QPixmap:
        out = pm.scaled(int(size.width() * dpr), int(size.height() * dpr),
                        Qt.KeepAspectRatio, Qt.SmoothTransformation)
        out.setDevicePixelRatio(dpr)
        return out

    def _sorted_names(self) -> list[str]:
        key = self.sort_box.currentData()
        names = list(self._rows)
        by_created = lambda n: self._order.get(n, 0)
        if key == "status":                 # running first, then name
            names.sort(key=lambda n: (qemu_engine.state(n) == "stopped", n.lower()))
        elif key == "android":
            names.sort(key=lambda n: (android_rank(self.store.get_instance(n).image), n.lower()))
        elif key == "created":
            names.sort(key=by_created)
        else:
            names.sort(key=str.lower)
        return names

    def _layout_rows(self, force: bool = False) -> None:
        """Order + filter the rows. Widgets are re-inserted only when the order changed: doing
        it every tick would swallow clicks."""
        names = self._sorted_names()
        needle = self.search.text().strip().lower()
        shown = [n for n in names if needle in n.lower()]
        sig = (tuple(names), tuple(shown))
        if force or sig != getattr(self, "_layout_sig", None):
            self._layout_sig = sig
            for n in names:
                self._rows_lay.removeWidget(self._rows[n])
            for k, n in enumerate(names):
                self._rows_lay.insertWidget(k, self._rows[n])
            for n in names:
                self._rows[n].setVisible(n in shown)
            for k, n in enumerate(shown):
                self._rows[n].set_alt(k % 2 == 1)
        self._empty.setVisible(not shown)
        self._empty.setText("No instances yet. Press + Instance to create one." if not names
                            else "No instance matches the search.")

    # -- selection / batch ---------------------------------------------------------------------
    def _checked(self) -> list[str]:
        return [n for n in self._sorted_names() if self._rows[n].check.isChecked()]

    def _select_all(self, on: bool) -> None:
        needle = self.search.text().strip().lower()
        for n, r in self._rows.items():
            if needle in n.lower():
                r.check.setChecked(on)

    def _update_batch(self) -> None:
        if not hasattr(self, "batch_btns"):
            return
        sel = self._checked()
        running = [n for n in sel if qemu_engine.state(n) == "running"]
        stopped = [n for n in sel if qemu_engine.state(n) == "stopped"]
        for key, group in (("start", stopped), ("stop", running), ("delete", stopped)):
            b = self.batch_btns[key]
            b.setEnabled(bool(group))
            b.setText(b.text().split(" (")[0] + (f" ({len(group)})" if group else ""))
        shown = [r for r in self._rows.values() if not r.isHidden()]
        all_on = bool(shown) and all(r.check.isChecked() for r in shown)
        if self.cb_all.isChecked() != all_on:
            self.cb_all.setChecked(all_on)

    def _batch_start(self) -> None:
        for n in [n for n in self._checked() if qemu_engine.state(n) == "stopped"]:
            self._launch(n)

    def _batch_stop(self) -> None:
        for n in [n for n in self._checked() if qemu_engine.state(n) == "running"]:
            self._stop(n)

    def _batch_delete(self) -> None:
        for n in [n for n in self._checked() if qemu_engine.state(n) == "stopped"]:
            self._delete(n)             # each asks (with its delete-data box) as before

    def _maybe_fetch_thumb(self, inst: Instance) -> None:
        """Start a thumbnail fetch for a running instance when one is due (throttled, see
        THUMB_INTERVAL; it used to be fetched once, right after launch, i.e. the black boot
        screen, and kept)."""
        import time
        now = time.monotonic()
        if inst.name in self._thumb_pending or now < self._thumb_due.get(inst.name, 0.0) \
                or not self.isVisible() or self.isMinimized():
            return
        self._thumb_pending.add(inst.name)
        self._thumb_due[inst.name] = now + THUMB_INTERVAL
        adb = Adb(port=inst.adb_port,
                  adb_path=self.store.global_settings.resolved_adb_path() or None)
        th = _ThumbThread(inst, adb, self)
        th.done.connect(self._thumb_ready)
        # one QThread per fetch (every 5 s per instance): freed when it ends, not kept
        # as a child of the window for the session (NOTES 10af.9)
        th.finished.connect(lambda t=th: self._thumb_threads.remove(t)
                            if t in self._thumb_threads else None)
        th.finished.connect(th.deleteLater)
        th.start()
        self._thumb_threads.append(th)

    def _thumb_ready(self, name: str, img) -> None:
        self._thumb_pending.discard(name)
        if img is not None and not img.isNull() and qemu_engine.state(name) == "running":
            pm = QPixmap.fromImage(img)
            self._thumbs[name] = pm                         # scaled per use in refresh()
            self.refresh()

    # -- actions ----------------------------------------------------------------------------
    def _launch(self, name: str = "") -> None:
        name = name or self._selected_name()
        if not name:
            self.statusBar().showMessage("Select an instance first.", 5000)
            return
        inst = self.store.get_instance(name)
        if self._is_running(name):
            self._open_player()
            return
        self.statusBar().showMessage(f"Launching {name}...", 10000)
        def job():
            res = qemu_engine.start(inst, self.store.global_settings)
            return res
        self._run_async(job, lambda res, n=name: self._launched(res, n))

    def _launched(self, res, name: str = "") -> None:
        if not res.ok:
            msg = res.error or "\n".join(res.warnings)
            print(f"[openstacks] launch failed: {msg}", file=sys.stderr, flush=True)
            QMessageBox.critical(self, "Launch failed", msg)
        else:
            for w in res.warnings:
                self.statusBar().showMessage(w, 8000)
        self.refresh()
        if res.ok:
            self._open_player(name)

    def handle_request(self, req: dict) -> None:
        """A second OpenStacks start forwarded its request (single.py, NOTES 10am.3)."""
        self.setWindowState(self.windowState() & ~Qt.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()
        name = req.get("launch")
        if isinstance(name, str) and name:
            self.launch_by_name(name)

    def terminate_app(self) -> None:
        """SIGTERM / SIGINT (Linux): leave cleanly - windows closed, threads joined by Qt's exit -
        but do not stop the instances: a QEMU is its own session and keeps running (the next
        start adopts it), exactly as when the app is killed. Closing the manager through its X
        button is what stops them."""
        self._terminating = True
        self.close()

    def launch_by_name(self, name: str) -> None:
        """Select an instance and launch it (OpenStacks.exe --launch <name>)."""
        if name in self._rows:
            self._set_current(name)
            self._launch()
            return
        QMessageBox.warning(self, "OpenStacks", f"No instance named {name!r}.")

    def _stop(self, name: str = "") -> None:
        name = name or self._selected_name()
        if not name or not self._is_running(name):
            return
        def job():
            return qemu_engine.shutdown(self.store.get_instance(name))

        def done(ok):
            self.statusBar().showMessage("stopped" if ok else "still running (check QEMU)", 5000)
            self.refresh()
        self._run_async(job, done)
        QTimer.singleShot(150, self.refresh)      # show STOPPING right away

    def _clone(self) -> None:
        name = self._selected_name()
        if not name:
            return
        new, ok = QInputDialog.getText(self, "Clone instance",
                                       f"New name for <{name}>:", text=f"{name}_clone")
        if not ok or not new.strip():
            return
        new = new.strip()
        try:
            self.store.clone(name, new)
        except (ValueError, KeyError) as e:
            QMessageBox.critical(self, "Clone failed", str(e))
        self.refresh()

    def _delete(self, name: str = "") -> None:
        name = name or self._selected_name()
        if not name:
            return
        if self._is_running(name):
            QMessageBox.warning(self, "Running", f"Stop '{name}' before deleting.")
            return
        size = self.store.instance_data_size(name)
        box = QMessageBox(QMessageBox.Question, "Delete instance",
                          f"Delete the instance '{name}'?", QMessageBox.Yes | QMessageBox.No,
                          self)
        box.setDefaultButton(QMessageBox.No)
        box.setInformativeText("Its configuration is removed. Its disks and data stay on the "
                               "computer unless you tick the box below.")
        gb = size / 2**30
        label = (f"Also delete this instance's disks and data ({gb:.1f} GB)" if size >= 2**20
                 else "Also delete this instance's disks and data")
        ck = QCheckBox(label)
        ck.setChecked(False)
        folder = self.store.instance_dir(name)
        ck.setEnabled(folder is not None)         # an empty folder can go too
        if folder is not None:
            ck.setToolTip(str(folder))
            box.setInformativeText(box.informativeText() +
                                   f"\n\nFolder: {folder}\nOnly this folder is touched.")
        box.setCheckBox(ck)
        if box.exec() != QMessageBox.Yes:
            return
        if self._is_running(name):                 # it may have been started meanwhile
            QMessageBox.warning(self, "Running", f"Stop '{name}' before deleting.")
            return
        try:
            freed = self.store.delete(name, delete_data=ck.isChecked(),
                                     running=self._is_running(name))
            if freed:
                self.statusBar().showMessage(f"{name}: deleted, {freed / 2**30:.1f} GB freed", 8000)
        except (KeyError, ValueError, OSError) as e:
            QMessageBox.critical(self, "Delete failed", str(e))
        self.refresh()

    def _new(self) -> None:
        dlg = InstanceEditDialog(suggested_adb_port=self.store.suggest_adb_port(),
                                 parent=self, store=self.store)
        if dlg.exec() != QDialog.Accepted:
            return
        inst = Instance()
        dlg.apply_to(inst)
        errs = inst.validate()
        if errs:
            QMessageBox.critical(self, "Invalid", "\n".join(errs))
            return
        from . import images
        if inst.image not in images.installed_images():
            if not self._install_image(inst.image, inst.name):
                return
        try:
            self.store.create(inst.name, cpus=inst.cpus, ram_mb=inst.ram_mb,
                              dpi=inst.dpi, resolution=inst.resolution,
                              adb_port=inst.adb_port, devices=inst.devices,
                              extra_append=inst.extra_append, image=inst.image,
                              data_disk="", cpu_model=inst.cpu_model,
                              bst_version=inst.bst_version)
        except ValueError as e:
            QMessageBox.critical(self, "Create failed", str(e))
        self.refresh()

    def _install_image(self, image: str, instance: str = "") -> bool:
        """Download + prepare an engine image with a progress dialog. True = ready.
        Stages and the outcome also go to the instance's Activity log."""
        from . import activity, images

        def log(text: str) -> None:
            if instance:
                activity.append(instance, f"image {image}: {text}")
        info = images.image_info(image)
        if QMessageBox.question(
                self, "Download Android image",
                f"{image} (Android {info.android}) is not on this PC yet.\n\n"
                f"Download it from BlueStacks' servers ({info.size / 2**20:,.0f} MB, "
                f"about {info.size * 4 / 2**30:.1f} GB on disk once unpacked)?") \
                != QMessageBox.Yes:
            return False
        dlg = QProgressDialog(f"Downloading {image}...", "Cancel", 0, 1000, self)
        dlg.setWindowTitle("Preparing Android image")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        th = _ImageInstallThread(image, self)
        result = {"ok": False, "err": ""}
        labels = {"download": "Downloading", "verify": "Verifying", "unpack": "Unpacking",
                  "assets": "Preparing kernel and disks"}

        last_stage = {"s": ""}

        def on_progress(stage, done, total):
            if stage != last_stage["s"]:
                last_stage["s"] = stage
                log(labels.get(stage, stage))
            name = labels.get(stage, stage.capitalize())
            if stage == "download" and total:
                name += f" {done / 2**20:,.0f} / {total / 2**20:,.0f} MB"
            dlg.setLabelText(f"{name} - {image}")
            dlg.setValue(int(1000 * done / total) if total else 0)

        def on_ok(_path):
            result["ok"] = True
            dlg.close()

        def on_fail(msg):
            result["err"] = msg
            dlg.close()

        th.progress.connect(on_progress)
        th.finished_ok.connect(on_ok)
        th.failed.connect(on_fail)
        dlg.canceled.connect(th.cancel)
        log(f"download from BlueStacks' servers ({info.size / 2**20:,.0f} MB)")
        th.start()
        dlg.exec()
        th.wait()
        log("ready" if result["ok"] else f"FAILED: {result['err'] or 'cancelled'}")
        if not result["ok"]:
            box = QMessageBox(QMessageBox.Warning, "Image not ready",
                              f"{image}: {result['err'] or 'cancelled'}", QMessageBox.Ok, self)
            box.setTextInteractionFlags(Qt.TextSelectableByMouse)   # URL / path to copy
            box.exec()
        return result["ok"]

    def _set_default(self) -> None:
        name = self._selected_name()
        if not name:
            return
        try:
            self.store.set_default(name)
            self.statusBar().showMessage(f"default instance is now {name}", 5000)
        except KeyError as e:
            QMessageBox.critical(self, "Failed", str(e))
        self.refresh()

    def _edit_settings(self) -> None:
        name = self._selected_name()
        if not name:
            return
        inst = self.store.get_instance(name)
        dlg = InstanceEditDialog(inst, self, store=self.store)
        dlg.ed_name.setDisabled(True)     # rename not offered (ports/engines indirection)
        if dlg.exec() != QDialog.Accepted:
            return
        from dataclasses import fields
        work = replace(inst)                 # validate a copy: a rejected dialog changes nothing
        dlg.apply_to(work)
        errs = [e for e in work.validate() if e not in work.port_range_errors()]
        errs += self.store.changed_port_problems(inst, work)
        if errs:
            QMessageBox.critical(self, "Invalid", "\n".join(errs))
            return
        from .qemu_engine import shared_folder_valid
        if work.shared_folder and not shared_folder_valid(work.shared_folder):
            QMessageBox.critical(self, "Shared folder",
                                 f"{work.shared_folder!r} is not a full folder path.\n"
                                 "Use something like D:\\ or C:\\Users\\me\\Shared "
                                 "(a bare drive letter such as D: is not enough).")
            return
        if work.shared_folder and not Path(work.shared_folder).is_dir():
            ans = QMessageBox.question(
                self, "Shared folder",
                f"{work.shared_folder} does not exist right now (an unplugged drive?).\n"
                "Keep it? It is attached whenever it exists when the instance starts.")
            if ans != QMessageBox.Yes:
                return
        share_changed = ((work.shared_folder, work.shared_folder_ro)
                         != (inst.shared_folder, inst.shared_folder_ro))
        for f in fields(work):
            setattr(inst, f.name, getattr(work, f.name))
        try:
            self.store.update(inst)
        except ValueError as e:
            QMessageBox.critical(self, "Invalid", str(e))
            return
        if share_changed and qemu_engine.is_running(inst):
            self.statusBar().showMessage(
                f"{inst.name}: the shared folder changes at the next start of the instance",
                8000)
        # the microphone setting reaches a running instance at once, with or without a player
        # window (the player also re-sends it on a restart and corrects a device that drifts)
        if qemu_engine.is_running(inst):
            qemu_engine.set_microphone(
                inst, bool(inst.microphone),
                lambda ok, msg: None if ok else self.micFailed.emit(msg))
        if qemu_engine.is_running(inst):
            qemu_engine.set_camera(
                inst, bool(inst.camera),
                lambda ok, msg: None if ok else self.micFailed.emit(msg))
        if self._player is not None:
            self._player.apply_microphone(inst)
            self._player.apply_camera(inst)
            self._player.apply_gamepad(inst)
            self._player.apply_clipboard(inst)
            self._player._with_pane("refresh_adb")  # force status text refresh
        self.refresh()

    # -- player -----------------------------------------------------------------------------
    def _open_player(self, name: str = "") -> None:
        name = name or self._selected_name()
        if not name:
            return
        from .player import PlayerWindow            # late import avoids the cycle
        if self._player is None:
            self._player = PlayerWindow(self.store)
        if self._player.isVisible():
            self._player.raise_()
        else:
            self._player.show()
        self._player.open_instance(self.store.get_instance(name))

    # -- async plumbing -------------------------------------------------------------------------
    def _run_async(self, fn, on_done) -> None:
        th = _LaunchThread(fn, self)
        th.done.connect(on_done)
        th.failed.connect(lambda e: QMessageBox.critical(self, "Error", e))
        th.start()
        self._threads.append(th)

    def closeEvent(self, ev) -> None:
        running = [i.name for i in self.store.instances() if self._is_running(i.name)]
        if self._player is not None:
            self._player.close_quietly()          # the manager decides: stop everything
        if running and not getattr(self, "_terminating", False):
            self.statusBar().showMessage(f"Shutting down {', '.join(running)}...")
            QApplication.processEvents()
            _shutdown_all(self.store)
        super().closeEvent(ev)
        QApplication.quit()


class _ImageInstallThread(QThread):
    """images.install_image() off the GUI thread (download, extract, patch, assets)."""
    progress = Signal(str, object, object)     # stage, done, total (can exceed 2^31)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, image: str, parent=None):
        super().__init__(parent)
        self.image = image
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        from . import images
        try:
            out = images.install_image(self.image,
                                       progress=lambda st, d, t: self.progress.emit(st, d, t),
                                       cancel=lambda: self._cancel)
            self.finished_ok.emit(str(out))
        except images.Cancelled:
            self.failed.emit("cancelled (the partial download is kept and resumes next time)")
        except Exception as e:                   # network, disk, 7-Zip ...
            self.failed.emit(str(e))


class _LaunchThread(QThread):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self._fn())
        except Exception as e:                  # QemuNotFoundError etc.
            self.failed.emit(str(e))


def _shutdown_all(store: Store) -> None:
    """Instance manager closed: no UI is left to use the VMs, stop them all, in parallel
    (each one's guest sync and quit takes a moment; NOTES 10af.9)."""
    import threading

    def one(inst):
        try:
            if qemu_engine.is_running(inst):
                qemu_engine.shutdown(inst)
        except Exception:                      # never block the exit
            pass
    threads = [threading.Thread(target=one, args=(i,), daemon=True) for i in store.instances()]
    for t in threads:
        t.start()
    from .qemu_engine import SHUTDOWN_ALL_WAIT
    t_end = time.monotonic() + SHUTDOWN_ALL_WAIT        # all in parallel: one budget
    for t in threads:
        t.join(max(0.0, t_end - time.monotonic()))
    # still there (a hung adb or monitor): QEMUs this process launched are killed rather
    # than left running without a front-end (NOTES 10af.11)
    for obj in list(qemu_engine.instances.values()):
        try:
            if obj.is_running():
                obj.proc.kill()
        except OSError:
            pass


def run_manager(launch: str = "") -> int:
    """The app: one per user. A second start forwards `launch` (or just "show the window") to the
    running one and returns at once. SIGTERM/SIGINT end the app cleanly (not the instances)."""
    import signal
    from PySide6.QtCore import QTimer
    from . import single
    app = run_app()
    req = {"launch": launch} if launch else {"show": True}
    if single.forward(req):
        return 0
    win = ManagerWindow()
    listener = single.Listener(win.handle_request, parent=app)
    if not listener.listen():
        print("[openstacks] single-instance socket unavailable; running without it",
              file=sys.stderr, flush=True)
    win.show()
    if launch:
        QTimer.singleShot(600, lambda: win.launch_by_name(launch))
    stop = {"flag": False}
    if not sys.platform.startswith("win"):
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: stop.__setitem__("flag", True))
    tick = QTimer(app)                  # lets Python run its signal handlers in Qt's event loop
    tick.timeout.connect(lambda: win.terminate_app() if stop["flag"] else None)
    tick.start(200)
    code = app.exec()
    listener.close()
    return code


def main() -> None:
    raise SystemExit(run_manager())


if __name__ == "__main__":
    main()
