"""New / Edit instance dialog (NOTES 10ap.3).

A short default view (name, Android version, CPU cores, memory, resolution, DPI) and an
"Advanced settings" area that holds every other option, in sections. The widget names and
apply_to() are those of the old single-form dialog, so saving writes the same keys.
"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QFileDialog,
                               QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QRadioButton, QScrollArea, QSpinBox,
                               QVBoxLayout, QWidget)

from . import icons, paths
from .config import KNOWN_DEVICES, RES_RE, Instance, Store

# (label, value) presets; each is offered only when the host can give it
CPU_PRESETS = (("Low", 1), ("Medium", 2), ("High", 4), ("Ultra", 8))
RAM_PRESETS = (("Low", 1), ("Medium", 2), ("High", 4), ("Ultra", 8), ("Extreme", 16))   # GB
RES_PRESETS = ((960, 540), (1280, 720), (1600, 900), (1920, 1080), (2560, 1440))        # landscape
DPI_PRESETS = (160, 240, 320)
MAX_HEIGHT = 680                         # the dialog stays under this (advanced area scrolls)


def host_cpus() -> int:
    return max(1, os.cpu_count() or 1)


def host_ram_mb() -> int | None:
    """Installed RAM in MB, or None when unknown (then presets above 8 GB are not offered)."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            ("total", ctypes.c_ulonglong), ("avail", ctypes.c_ulonglong),
                            ("tp", ctypes.c_ulonglong), ("ap", ctypes.c_ulonglong),
                            ("tv", ctypes.c_ulonglong), ("av", ctypes.c_ulonglong),
                            ("ae", ctypes.c_ulonglong)]
            ms = MS()
            ms.l = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return int(ms.total // 2**20)
        else:
            with open("/proc/meminfo", encoding="ascii") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        return int(line.split()[1]) // 1024
    except (OSError, ValueError, AttributeError):
        pass
    return None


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


def _label(text: str, muted: bool = False, heading: bool = False, wrap: bool = True) -> QLabel:
    lb = QLabel(text)
    lb.setWordWrap(wrap)
    if muted:
        lb.setProperty("muted", True)
    if heading:
        lb.setProperty("heading", True)
    return lb


class InstanceEditDialog(QDialog):
    """Create / edit an instance. Simple view on top, Advanced settings below."""

    def __init__(self, inst: Instance | None = None, parent=None,
                 suggested_adb_port: int = 5555, store: Store | None = None):
        super().__init__(parent)
        self._store = store
        self._inst = inst
        i = inst or Instance()
        self.setFixedWidth(580)

        root = QVBoxLayout(self)
        root.setContentsMargins(24, 18, 24, 18)
        root.setSpacing(10)

        # -- simple view -----------------------------------------------------------------------
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(12)
        root.addLayout(form)

        self.ed_name = QLineEdit(i.name)
        self.ed_name.setPlaceholderText("Pie64-style name (letters/digits/_)")
        form.addRow("Name", self.ed_name)

        from . import images
        self.cb_image = QComboBox()
        have = set(images.installed_images())
        from . import netpolicy
        for info in images.catalog():
            if info.name in have:
                state = "ready"
            elif netpolicy.allowed("images"):
                state = f"download {info.size / 2**20:,.0f} MB"
            elif info.name in images.bluestacks_images():
                state = "from the installed BlueStacks"
            else:
                state = "needs an image file"
            self.cb_image.addItem(f"Android {info.android} - {info.name} ({state})", info.name)
        k = self.cb_image.findData(i.image)
        self.cb_image.setCurrentIndex(k if k >= 0 else self.cb_image.findData("Pie64"))
        self.cb_image.setEnabled(inst is None)
        if inst is not None:
            self.cb_image.setToolTip("The Android version is fixed when an instance is created.")
        self.cb_image.currentIndexChanged.connect(lambda _i: self._update_title())
        form.addRow("Android version", self.cb_image)

        # where the image comes from when it is not on this PC yet (NOTES 10aq): the download, the
        # BlueStacks installed here, or an installer file the user fetched elsewhere
        self.cb_source = QComboBox()
        self._source_path = ""
        self._form = form
        form.addRow("Image source", self.cb_source)
        self.cb_image.currentIndexChanged.connect(lambda _i: self._refresh_source())
        self.cb_source.activated.connect(self._source_picked)
        self._refresh_source(have)

        # exact values (in Advanced): the presets below read and write these
        self.sp_cpus = QSpinBox()
        self.sp_cpus.setRange(1, 32)
        self.sp_cpus.setValue(i.cpus)
        self.sp_ram = QSpinBox()
        self.sp_ram.setRange(256, 65536)
        self.sp_ram.setSuffix(" MB")
        self.sp_ram.setValue(i.ram_mb)
        self.ed_res = QLineEdit(i.resolution)
        self.ed_res.setPlaceholderText("WxH e.g. 1600x900")
        self.sp_dpi = QSpinBox()
        self.sp_dpi.setRange(120, 640)
        self.sp_dpi.setValue(i.dpi)

        self.cb_cpus = QComboBox()
        for name, n in CPU_PRESETS:
            if n <= host_cpus():
                self.cb_cpus.addItem(f"{name} ({n} core{'s' if n > 1 else ''})", n)
        self.cb_cpus.addItem("Custom", None)
        self.cb_cpus.setToolTip(f"Virtual CPU cores. This PC has {host_cpus()}; more cores than the "
                                "games need only slow the PC down.")
        self.cb_cpus.activated.connect(self._cpu_picked)
        form.addRow("CPU cores", self.cb_cpus)

        self.cb_mem = QComboBox()
        total = host_ram_mb()
        for name, gb in RAM_PRESETS:
            if (total is None and gb <= 8) or (total is not None and gb * 1024 <= total):
                self.cb_mem.addItem(f"{name} ({gb} GB)", gb * 1024)
        self.cb_mem.addItem("Custom", None)
        self.cb_mem.setToolTip("Memory given to Android" + (
            f" (this PC has {total / 1024:.0f} GB)." if total else "."))
        self.cb_mem.activated.connect(self._mem_picked)
        form.addRow("Memory", self.cb_mem)

        res_row = QHBoxLayout()
        res_row.setSpacing(8)
        self.cb_orient = QComboBox()
        self.cb_orient.addItem("Landscape", "landscape")
        self.cb_orient.addItem("Portrait", "portrait")
        self.cb_size = QComboBox()
        self.cb_orient.activated.connect(lambda _i: self._res_picked())
        self.cb_size.activated.connect(self._size_picked)
        res_row.addWidget(self.cb_orient, 1)
        res_row.addWidget(self.cb_size, 1)
        form.addRow("Resolution", res_row)

        dpi_row = QHBoxLayout()
        dpi_row.setSpacing(18)
        self._dpi_group = QButtonGroup(self)
        self._dpi_radios: dict[int, QRadioButton] = {}
        for d in DPI_PRESETS:
            rb = QRadioButton(str(d))
            self._dpi_group.addButton(rb, d)
            self._dpi_radios[d] = rb
            rb.toggled.connect(lambda on, d=d: on and self.sp_dpi.setValue(d))
            dpi_row.addWidget(rb)
        dpi_row.addStretch(1)
        form.addRow("DPI", dpi_row)

        # -- advanced toggle + area ------------------------------------------------------------
        self.btn_adv = QPushButton("Advanced settings")
        self.btn_adv.setProperty("link", True)
        self.btn_adv.setCursor(Qt.PointingHandCursor)
        self.btn_adv.setAutoDefault(False)
        self.btn_adv.setIconSize(QSize(14, 14))
        self.btn_adv.clicked.connect(lambda: self.set_advanced(not self.advanced_shown()))
        root.addWidget(self.btn_adv, 0, Qt.AlignLeft)

        self.adv = QScrollArea()
        self.adv.setWidgetResizable(True)
        self.adv.setFrameShape(QFrame.NoFrame)
        self.adv.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.adv.setVisible(False)
        holder = QWidget()
        self._adv_lay = QVBoxLayout(holder)
        self._adv_lay.setContentsMargins(0, 0, 16, 0)
        self._adv_lay.setSpacing(6)
        self.adv.setWidget(holder)
        root.addWidget(self.adv, 1)
        self._build_advanced(i, inst, suggested_adb_port)

        # -- bottom row ------------------------------------------------------------------------
        sep = QFrame()
        sep.setObjectName("dlgSep")
        root.addWidget(sep)
        bottom = QHBoxLayout()
        bottom.setSpacing(10)
        self.sp_count = QSpinBox()
        self.sp_count.setRange(1, 10)
        self.sp_count.setFixedWidth(64)
        self.sp_count.setToolTip("Create several instances at once: name, name_2, name_3, ...")
        bottom.addStretch(1)
        if inst is None:
            bottom.addWidget(_label("Instance count", muted=True, wrap=False))
            bottom.addWidget(self.sp_count)
        else:
            self.sp_count.setVisible(False)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok = QPushButton("Create" if inst is None else "Save")
        self.btn_ok.setDefault(True)
        self.btn_ok.clicked.connect(self.accept)
        bottom.addWidget(self.btn_cancel)
        bottom.addWidget(self.btn_ok)
        root.addLayout(bottom)

        # keep presets and exact values in step
        self.sp_cpus.valueChanged.connect(lambda _v: self._sync_cpu())
        self.sp_ram.valueChanged.connect(lambda _v: self._sync_mem())
        self.ed_res.textChanged.connect(lambda _t: self._sync_res())
        self.sp_dpi.valueChanged.connect(lambda _v: self._sync_dpi())
        self._sync_cpu()
        self._sync_mem()
        self._sync_res()
        self._sync_dpi()
        self._update_title()
        self.set_advanced(False)
        self.ed_name.setFocus()

    # -- image source --------------------------------------------------------------------------
    def _refresh_source(self, have: set | None = None) -> None:
        from . import images, imageflow
        have = set(images.installed_images()) if have is None else have
        image = self.cb_image.currentData()
        need = self._inst is None and image not in have
        self._form.setRowVisible(self.cb_source, need)
        self.cb_source.clear()
        if not need:
            return
        info = images.image_info(image)
        ok, why = imageflow.source_available("download", image)
        self.cb_source.addItem(f"Download from BlueStacks ({info.size / 2**20:,.0f} MB)", "download")
        if not ok:
            self.cb_source.model().item(0).setEnabled(False)
            self.cb_source.setToolTip(why)
        if imageflow.source_available("bluestacks", image)[0]:
            self.cb_source.addItem("From the BlueStacks installed on this PC", "bluestacks")
        self.cb_source.addItem("From a file I downloaded..." if not self._source_path else
                               f"From file: {os.path.basename(self._source_path)}", "file")
        self.cb_source.setCurrentIndex(max(0, self.cb_source.findData(imageflow.default_source(image))))

    def _source_picked(self, idx: int) -> None:
        if self.cb_source.itemData(idx) != "file":
            return
        from . import imageflow
        p = imageflow.pick_installer(self, self.cb_image.currentData())
        if p:
            self._source_path = p
        elif not self._source_path:
            self._refresh_source()
            return
        self._refresh_source()
        self.cb_source.setCurrentIndex(self.cb_source.findData("file"))

    def image_source(self) -> tuple[str, str]:
        """(source, file path) chosen for an image that is not installed yet; ("", "") when none is needed."""
        if self._inst is not None or not self._form.isRowVisible(self.cb_source):
            return "", ""
        src = self.cb_source.currentData() or ""
        return src, self._source_path if src == "file" else ""

    # -- advanced area -------------------------------------------------------------------------
    def _section(self, title: str) -> QFormLayout:
        self._adv_lay.addSpacing(6)
        self._adv_lay.addWidget(_label(title, heading=True))
        sep = QFrame()
        sep.setObjectName("dlgSep")
        self._adv_lay.addWidget(sep)
        f = QFormLayout()
        f.setLabelAlignment(Qt.AlignLeft | Qt.AlignTop)
        f.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        f.setHorizontalSpacing(18)
        f.setVerticalSpacing(8)
        self._adv_lay.addLayout(f)
        self._forms.append(f)
        return f

    @staticmethod
    def _with_help(widget: QWidget, text: str) -> QWidget:
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(2)
        v.addWidget(widget)
        v.addWidget(_label(text, muted=True))
        return box

    def _build_advanced(self, i: Instance, inst, suggested_adb_port: int) -> None:
        self._forms: list[QFormLayout] = []
        # Performance
        f = self._section("Performance")
        f.addRow("vCPUs", self._with_help(self.sp_cpus, "Exact core count; the CPU cores preset "
                                          "above follows it."))
        f.addRow("RAM", self._with_help(self.sp_ram, "Exact memory in MB; the Memory preset "
                                        "above follows it."))
        self.cb_cpu = QComboBox()
        self.cb_cpu.addItem("Compatible (default)", "compatible")
        self.cb_cpu.addItem("Host CPU (AVX-512 etc.)", "host")
        self.cb_cpu.setCurrentIndex(max(0, self.cb_cpu.findData(i.cpu_model)))
        self.cb_cpu.setToolTip(
            "Compatible: a fixed feature set (SSE4, AVX2, ...) that boots the same on every PC. "
            "Host: the guest sees your CPU's own features (AVX-512, VAES, ...). Tested on AMD "
            "Zen 4 with Android 9 and 13; try it if a game wants more instructions, and go back "
            "to Compatible if anything misbehaves. Takes effect at the next start.")
        f.addRow("CPU model", self._with_help(
            self.cb_cpu, "Host CPU shows Android your CPU's own features. Next start."))

        # Display
        f = self._section("Display")
        f.addRow("Resolution", self._with_help(
            self.ed_res, "Width x height in pixels, e.g. 1600x900. The presets above follow it."))
        f.addRow("DPI", self._with_help(
            self.sp_dpi, "Screen density (120-640). 160, 240 and 320 are the usual ones."))

        # Graphics
        f = self._section("Graphics")
        self.cb_renderer = QComboBox()
        self.cb_renderer.addItem("Open renderer (gfxstream)", "gfxstream")
        if "bluestacks" in paths.RENDERERS:     # Windows only
            self.cb_renderer.addItem("BlueStacks (needs BlueStacks 5 installed)", "bluestacks")
        k = self.cb_renderer.findData(getattr(i, "renderer", "gfxstream"))
        self.cb_renderer.setCurrentIndex(max(k, 0))
        if len(paths.RENDERERS) > 1:
            f.addRow("GPU renderer", self.cb_renderer)
        else:
            self.cb_renderer.setEnabled(False)
            self.cb_renderer.setToolTip("The BlueStacks renderer exists on Windows only.")
            f.addRow("GPU renderer", self._with_help(
                self.cb_renderer, "Only the open renderer is available on this system."))

        # Peripherals
        f = self._section("Peripherals")
        self.ck_mic = QCheckBox("Let Android apps use the host microphone")
        self.ck_mic.setChecked(bool(getattr(i, "microphone", False)))
        self.ck_mic.setToolTip("Off by default. Applies at once to a running instance; the "
                               "player shows an indicator while an app is recording.")
        f.addRow("Microphone", self.ck_mic)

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
        f.addRow("Camera", self.cb_camera)

        self.cb_gamepad = QComboBox()
        self.cb_gamepad.addItem("Auto: Android for controller games, else game controls", "auto")
        self.cb_gamepad.addItem("Game controls: gamepad buttons are key-mapping inputs", "controls")
        self.cb_gamepad.addItem("Android: a real controller inside Android", "android")
        self.cb_gamepad.setCurrentIndex(max(0, self.cb_gamepad.findData(
            getattr(i, "gamepad", "auto"))))
        self.cb_gamepad.setToolTip(
            "Where a connected gamepad goes. It is never both: in Android mode the guest sees "
            "a 'BlueStacks Virtual Gamepad' and the game controls get nothing.")
        f.addRow("Gamepad", self.cb_gamepad)

        # Desktop integration
        f = self._section("Desktop integration")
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
        f.addRow("Clipboard", self.cb_clip)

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
        f.addRow("Links from Android", self.cb_links)

        self.ck_notes = QCheckBox("Show Android notifications on the desktop")
        self.ck_notes.setChecked(bool(getattr(i, "notifications", True)))
        f.addRow("Notifications", self.ck_notes)

        # Files: a host folder (removable drives too) that Android mounts at
        # /mnt/windows/BstSharedFolder; also speeds up Import / Files transfers (NOTES 10ab)
        f = self._section("Files")
        self.ed_share = QLineEdit(getattr(i, "shared_folder", "") or "")
        self.ed_share.setPlaceholderText("off - choose a folder or a drive to share it")
        b_share = QPushButton("Browse...")
        b_share.setAutoDefault(False)
        b_share.clicked.connect(self._pick_share)
        b_clear = QPushButton("Off")
        b_clear.setAutoDefault(False)
        b_clear.setToolTip("Stop sharing a folder")
        b_clear.clicked.connect(lambda: self.ed_share.setText(""))
        self.ck_share_ro = QCheckBox("Read-only for Android: apps can open the files but "
                                     "not change, add or delete them")
        self.ck_share_ro.setChecked(bool(getattr(i, "shared_folder_ro", False)))
        share_row = QHBoxLayout()
        share_row.addWidget(self.ed_share, 1)
        share_row.addWidget(b_share)
        share_row.addWidget(b_clear)
        share_box = QWidget()
        sb = QVBoxLayout(share_box)
        sb.setContentsMargins(0, 0, 0, 0)
        sb.addLayout(share_row)
        sb.addWidget(self.ck_share_ro)
        sb.addWidget(_label("In Android: <b>/mnt/windows/BstSharedFolder</b> (file managers and "
                            "apps that take a path). Takes effect at the next start of the "
                            "instance.", muted=True))
        f.addRow("Shared folder", share_box)

        # Network & ports
        f = self._section("Network and ports")
        self.ed_adbport = _PortEdit(str(i.adb_port if inst else suggested_adb_port))
        self.ed_adbport.setToolTip("1024-65535, not used by another instance (the monitor, game "
                                   "controls and camera ports of other instances count too)")
        f.addRow("ADB host port", self._with_help(
            self.ed_adbport, "Where adb connects (127.0.0.1:port). 1024-65535, not used by "
                             "another instance; its other ports follow it."))

        self.ck_block_net = QCheckBox("Block internet inside Android for this instance")
        self.ck_block_net.setChecked(bool(getattr(i, "block_net", False)))
        self.ck_block_net.setToolTip(
            "Android apps get no network (QEMU restrict=on); adb and the host features keep working. "
            "Settings > Internet can block it for every instance. Takes effect at the next start.")
        f.addRow("Network", self.ck_block_net)

        # System (expert)
        f = self._section("System (expert)")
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
        f.addRow("Reported version", self._with_help(
            self.cb_bstver, "Which app-compatibility rules games get. Next start."))
        self.ed_devices = QLineEdit(i.devices)
        self.ed_devices.setToolTip(f"CSV of PCI device set flags; known: {', '.join(KNOWN_DEVICES)}")
        f.addRow("PCI devices", self._with_help(
            self.ed_devices, "Comma-separated device list. Leave it unless you know why."))
        self.ed_append = QLineEdit(i.extra_append)
        self.ed_append.setPlaceholderText("extra kernel args / KEY=VALUE props for -append")
        f.addRow("Extra -append", self._with_help(
            self.ed_append, "Extra kernel arguments or KEY=VALUE properties for the guest."))
        self._adv_lay.addStretch(1)
        for f in self._forms:                 # one label column width: all fields line up
            for r in range(f.rowCount()):
                it = f.itemAt(r, QFormLayout.LabelRole)
                if it is not None and it.widget() is not None:
                    it.widget().setMinimumWidth(130)

    def advanced_shown(self) -> bool:
        return not self.adv.isHidden()

    def set_advanced(self, on: bool) -> None:
        from . import theme
        self.adv.setVisible(on)
        self.btn_adv.setIcon(icons.icon("chevron_up" if on else "chevron_down",
                                        theme.tokens()["accent_hover"]))
        self.btn_adv.setText("Hide advanced settings" if on else "Advanced settings")
        self._fit()

    def _fit(self) -> None:
        """Dialog height: what the simple view needs, or (advanced open) at most MAX_HEIGHT
        with the advanced area taking the remainder and scrolling."""
        scr = self.screen().availableGeometry().height() if self.screen() else 800
        limit = min(MAX_HEIGHT, scr - 60)
        self.setMinimumHeight(0)
        self.setMaximumHeight(16777215)
        self.adv.setMinimumHeight(0)
        self.adv.setMaximumHeight(16777215)
        if self.adv.isHidden():
            self.layout().activate()
            self.setFixedHeight(self.layout().sizeHint().height() + self.contentsMargins().top())
            self._recentre()
            return
        self.adv.setFixedHeight(0)
        self.layout().activate()
        base = self.layout().sizeHint().height() + self.contentsMargins().top()
        want = min(self.adv.widget().sizeHint().height() + 4, max(160, limit - base))
        self.adv.setFixedHeight(want)
        self.layout().activate()
        self.setFixedHeight(base + want)
        self._recentre()

    def _recentre(self) -> None:
        """The height changed: centre on the parent again and keep the dialog on the screen."""
        if self.isVisible():
            from . import theme
            QTimer.singleShot(0, lambda: theme.center_on_parent(self))

    # -- presets <-> exact values ---------------------------------------------------------------
    @staticmethod
    def _set_custom_text(cb: QComboBox, text: str) -> None:
        cb.setItemText(cb.count() - 1, text)

    def _sync_cpu(self) -> None:
        n = int(self.sp_cpus.value())
        k = self.cb_cpus.findData(n)
        self._set_custom_text(self.cb_cpus, "Custom" if k >= 0 else
                              f"Custom ({n} core{'s' if n > 1 else ''})")
        self.cb_cpus.setCurrentIndex(k if k >= 0 else self.cb_cpus.count() - 1)

    def _cpu_picked(self, idx: int) -> None:
        n = self.cb_cpus.itemData(idx)
        if n is None:
            self._goto_advanced(self.sp_cpus)
        else:
            self.sp_cpus.setValue(int(n))

    def _sync_mem(self) -> None:
        mb = int(self.sp_ram.value())
        k = self.cb_mem.findData(mb)
        self._set_custom_text(self.cb_mem, "Custom" if k >= 0 else f"Custom ({mb} MB)")
        self.cb_mem.setCurrentIndex(k if k >= 0 else self.cb_mem.count() - 1)

    def _mem_picked(self, idx: int) -> None:
        mb = self.cb_mem.itemData(idx)
        if mb is None:
            self._goto_advanced(self.sp_ram)
        else:
            self.sp_ram.setValue(int(mb))

    def _goto_advanced(self, w: QWidget) -> None:
        self.set_advanced(True)
        QTimer.singleShot(0, lambda: (self.adv.ensureWidgetVisible(w), w.setFocus()))

    def _res_wh(self) -> tuple[int, int] | None:
        m = RES_RE.match(self.ed_res.text().strip())
        return (int(m.group(1)), int(m.group(2))) if m else None

    def _sync_res(self) -> None:
        wh = self._res_wh()
        portrait = bool(wh and wh[1] > wh[0])
        self.cb_orient.setCurrentIndex(1 if portrait else 0)
        self.cb_size.clear()
        for w, h in RES_PRESETS:
            a, b = (h, w) if portrait else (w, h)
            self.cb_size.addItem(f"{a} x {b}", f"{a}x{b}")
        self.cb_size.addItem("Custom", None)
        k = self.cb_size.findData(f"{wh[0]}x{wh[1]}") if wh else -1
        if k < 0:
            self._set_custom_text(self.cb_size, f"Custom ({self.ed_res.text().strip() or '?'})")
        self.cb_size.setCurrentIndex(k if k >= 0 else self.cb_size.count() - 1)

    def _size_picked(self, idx: int) -> None:
        wh = self.cb_size.itemData(idx)
        if wh is None:
            self._goto_advanced(self.ed_res)
        else:
            self.ed_res.setText(wh)

    def _res_picked(self) -> None:
        """Orientation switched: swap the dimensions of the current size."""
        wh = self._res_wh() or (1600, 900)
        a, b = sorted(wh, reverse=True)
        self.ed_res.setText(f"{b}x{a}" if self.cb_orient.currentData() == "portrait"
                            else f"{a}x{b}")

    def _sync_dpi(self) -> None:
        d = int(self.sp_dpi.value())
        self._dpi_group.setExclusive(False)
        for v, r in self._dpi_radios.items():
            r.blockSignals(True)
            r.setChecked(v == d)
            r.blockSignals(False)
        self._dpi_group.setExclusive(True)

    def _update_title(self) -> None:
        from .manager_ui import android_label
        label = android_label(self.cb_image.currentData())
        self.setWindowTitle(f"New instance - {label}" if self._inst is None
                            else f"Edit {self._inst.name} - {label}")

    # -- validation / saving (unchanged logic) --------------------------------------------------
    def count(self) -> int:
        return int(self.sp_count.value()) if self._inst is None else 1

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
            self.set_advanced(True)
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
        inst.block_net = self.ck_block_net.isChecked()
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
