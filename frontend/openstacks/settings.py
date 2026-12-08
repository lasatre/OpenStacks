"""Program settings (not per instance): the [global] section of instances.conf.

Appearance applies at once (and is undone on Cancel); emulator paths and options apply to
instances started afterwards.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QLineEdit, QPushButton, QVBoxLayout, QWidget)

from . import brand, paths
from .config import DEFAULT_ACCEL, Store


def _path_row(parent: QWidget, value: str, default: str, pick_dir: bool,
              title: str) -> tuple[QWidget, QLineEdit]:
    """A line edit (empty = the default, shown as placeholder) with a Browse button."""
    row = QWidget(parent)
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 0, 0, 0)
    ed = QLineEdit(value, row)
    ed.setPlaceholderText(f"default: {default}" if default else "default")
    ed.setClearButtonEnabled(True)
    btn = QPushButton("Browse...", row)

    def browse() -> None:
        start = ed.text() or default
        if pick_dir:
            p = QFileDialog.getExistingDirectory(row, title, start)
        else:
            p, _ = QFileDialog.getOpenFileName(row, title, start)
        if p:
            ed.setText(p)
    btn.clicked.connect(browse)
    lay.addWidget(ed, 1)
    lay.addWidget(btn)
    return row, ed


class SettingsDialog(QDialog):
    def __init__(self, store: Store, parent=None):
        super().__init__(parent)
        self.setWindowTitle("OpenStacks settings")
        self.store = store
        g = store.global_settings
        self._theme0 = g.theme
        outer = QVBoxLayout(self)

        # -- appearance
        box = QGroupBox("Appearance", self)
        form = QFormLayout(box)
        self.cb_theme = QComboBox(box)
        for key, label in brand.THEMES:
            self.cb_theme.addItem(label, key)
        self.cb_theme.setCurrentIndex(max(0, self.cb_theme.findData(g.theme)))
        self.cb_theme.currentIndexChanged.connect(self._preview_theme)
        form.addRow("Theme", self.cb_theme)
        self.cb_layout = QComboBox(box)
        self.cb_layout.addItem("Simple: one window per instance", "simple")
        self.cb_layout.addItem("Complex: tabs in one window", "complex")
        self.cb_layout.setCurrentIndex(max(0, self.cb_layout.findData(g.player_layout)))
        self.cb_layout.setToolTip("Simple: each instance opens in its own phone-like window. "
                                  "Complex: one player window with a tab per instance and the "
                                  "log views. Also in the player's menu. Applies to windows "
                                  "opened from now on.")
        form.addRow("Player layout", self.cb_layout)
        outer.addWidget(box)

        # -- internet (NOTES 10aq: the same choices as the setup screen)
        box = QGroupBox("Internet", self)
        v = QVBoxLayout(box)
        self.ck_offline = QCheckBox("Offline: OpenStacks never contacts the internet", box)
        self.ck_offline.setChecked(g.offline)
        self.ck_offline.setToolTip(
            "Turns every online feature below off at once (nothing is deleted). Android images can "
            "still be added from an installed BlueStacks or from an installer file you downloaded.")
        v.addWidget(self.ck_offline)
        self.ck_guest = QCheckBox("Block internet inside Android too", box)
        self.ck_guest.setChecked(g.block_guest_net)
        self.ck_guest.setToolTip(
            "Android apps get no network at all (QEMU's restricted user network). adb, game "
            "controls and the other host features keep working. Takes effect at the next start of "
            "an instance. Independent of the Offline switch.")
        v.addWidget(self.ck_guest)
        self.online_box = QWidget(box)
        form = QFormLayout(self.online_box)
        form.setContentsMargins(0, 6, 0, 0)
        self.ck_images = QCheckBox("Download Android images (BlueStacks' servers)", self.online_box)
        self.ck_images.setChecked(g.images_download)
        form.addRow(self.ck_images)
        self.ck_download = QCheckBox("Download BlueStacks' controls for games that have none",
                                     self.online_box)
        self.ck_download.setChecked(g.controls_download)
        self.ck_download.setToolTip(
            "When you open a game with no controls file, ask BlueStacks' server for its file "
            "(only that game's package name is sent). Downloads are kept, and each game is "
            "checked again at most once a week.")
        form.addRow(self.ck_download)
        self.ck_refresh = QCheckBox("Keep the app-compatibility data up to date (BlueStacks)",
                                    self.online_box)
        self.ck_refresh.setChecked(g.online_refresh)
        self.ck_refresh.setToolTip(
            "About once a day, fetch BlueStacks' current list of games that need its app hotfix "
            "and the hook library for them. The requests carry no account, device or install "
            "id (only the BlueStacks build and image name). Off: the list shipped with "
            "OpenStacks and what was fetched before is used.")
        form.addRow(self.ck_refresh)
        self.ck_follow = QCheckBox("Advanced: also take new hotfix library versions BlueStacks "
                                   "publishes", self.online_box)
        self.ck_follow.setChecked(g.follow_lib_updates)
        self.ck_follow.setToolTip(
            "Off (default): a hotfix library is only used when OpenStacks knows its checksum "
            "(a new OpenStacks release lists new versions). On: whatever BlueStacks serves is "
            "installed into your Android images, which then run it inside game processes.")
        form.addRow(self.ck_follow)
        self.ck_update = QCheckBox("Check for a new OpenStacks release (GitHub)", self.online_box)
        self.ck_update.setChecked(g.update_check)
        self.ck_update.setToolTip(
            "About once a day, ask GitHub's public API for the latest release of OpenStacks "
            "and show a notice with a link when there is a newer one. Nothing is downloaded "
            "or installed.")
        form.addRow(self.ck_update)
        self.ck_third = QCheckBox("Third-party downloads: Lawnchair, Magisk, adb (GitHub, Google)",
                                  self.online_box)
        self.ck_third.setChecked(g.third_party_downloads)
        form.addRow(self.ck_third)
        v.addWidget(self.online_box)
        self.ck_offline.toggled.connect(lambda on: self.online_box.setEnabled(not on))
        self.online_box.setEnabled(not g.offline)
        self.btn_setup = QPushButton("Run setup again...", box)
        self.btn_setup.setAutoDefault(False)
        self.btn_setup.setProperty("link", True)
        self.btn_setup.clicked.connect(self._run_setup)
        v.addWidget(self.btn_setup, 0, Qt.AlignLeft)
        outer.addWidget(box)
        self.run_setup_requested = False

        # -- emulator
        box = QGroupBox("Emulator", self)
        form = QFormLayout(box)
        self.cb_accel = QComboBox(box)
        hw = "Windows Hypervisor Platform (whpx)" if paths.WINDOWS else "KVM"
        self.cb_accel.addItem(f"Hardware: {hw}", DEFAULT_ACCEL)
        self.cb_accel.addItem("Software (tcg, very slow)", "tcg")
        self.cb_accel.setCurrentIndex(max(0, self.cb_accel.findData(g.acceleration)))
        form.addRow("Acceleration", self.cb_accel)
        self.cb_prio = QComboBox(box)
        self.cb_prio.addItem("Normal", "normal")
        self.cb_prio.addItem("High", "high")
        self.cb_prio.setCurrentIndex(max(0, self.cb_prio.findData(g.priority)))
        form.addRow("Process priority", self.cb_prio)
        w, self.ed_qemu = _path_row(box, g.qemu_path, store.global_settings.resolved_qemu_path(block=False)
                                    if not g.qemu_path else "", False, "QEMU executable")
        form.addRow("QEMU", w)
        w, self.ed_adb = _path_row(box, g.adb_path, store.global_settings.resolved_adb_path()
                                   if not g.adb_path else "", False, "adb executable")
        form.addRow("adb", w)
        outer.addWidget(box)

        # -- folders
        box = QGroupBox("Folders", self)
        form = QFormLayout(box)
        w, self.ed_shots = _path_row(box, g.screenshots_dir, str(paths.SCREENSHOTS_DIR), True,
                                     "Screenshots folder")
        form.addRow("Screenshots", w)
        outer.addWidget(box)

        note = QLabel("Emulator settings apply to instances started from now on.", self)
        note.setEnabled(False)
        outer.addWidget(note)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        outer.addWidget(bb)
        self.resize(520, 0)

    def _preview_theme(self) -> None:
        brand.apply_theme(QApplication.instance(), self.cb_theme.currentData())

    def accept(self) -> None:
        g = self.store.global_settings
        g.theme = self.cb_theme.currentData()
        g.player_layout = self.cb_layout.currentData() or "simple"
        g.offline = self.ck_offline.isChecked()
        g.block_guest_net = self.ck_guest.isChecked()
        g.images_download = self.ck_images.isChecked()
        g.controls_download = self.ck_download.isChecked()
        g.online_refresh = self.ck_refresh.isChecked()
        g.update_check = self.ck_update.isChecked()
        g.follow_lib_updates = self.ck_follow.isChecked()
        g.third_party_downloads = self.ck_third.isChecked()
        from . import hotfix
        hotfix.configure(g)                  # takes effect now, not at the next instance start
        g.acceleration = self.cb_accel.currentData()
        g.priority = self.cb_prio.currentData()
        g.qemu_path = self.ed_qemu.text().strip()
        g.adb_path = self.ed_adb.text().strip()
        g.screenshots_dir = self.ed_shots.text().strip()
        self.store.save()
        super().accept()

    def _run_setup(self) -> None:
        """Close without saving; the manager opens the setup screen (it saves its own choices)."""
        self.run_setup_requested = True
        self.reject()

    def reject(self) -> None:
        if self.cb_theme.currentData() != self._theme0:
            brand.apply_theme(QApplication.instance(), self._theme0)
        super().reject()
