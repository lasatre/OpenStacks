"""Getting an Android image onto this PC, with a dialog (NOTES 10aq). Shared by the manager's
New instance, the setup screen and the BlueStacks import.

Three sources, each working without the internet except the first:
  download    BlueStacks' CDN (needs "Android image downloads" on and not Offline)
  bluestacks  the BlueStacks installed on this PC (Windows): its image files are copied, never moved
  file        a BlueStacks image installer the user downloaded elsewhere: size and md5 are checked
              against the catalog, then it is unpacked and patched like a download
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QMessageBox, QPushButton, QRadioButton, QVBoxLayout, QWidget)

from . import activity, images, netpolicy
from .theme import ProgressDialog

SOURCES = ("download", "bluestacks", "file")
LABELS = {"download": "Downloading", "verify": "Verifying", "unpack": "Unpacking",
          "assets": "Preparing kernel and disks"}


def source_available(source: str, image: str) -> tuple[bool, str]:
    """(usable, why not) for one source of `image`."""
    if source == "download":
        if not netpolicy.allowed("images"):
            return False, netpolicy.reason("images")
        return True, ""
    if source == "bluestacks":
        if image in images.bluestacks_images():
            return True, ""
        return False, ("No BlueStacks with this Android version was found on this PC."
                       if images.bluestacks_engine_dir() else "BlueStacks is not installed.")
    return True, ""


def default_source(image: str) -> str:
    for s in SOURCES:
        if source_available(s, image)[0] and s != "file":
            return s
    return "file"


class ImageSourceDialog(QDialog):
    """Where should the image come from? Unavailable sources are shown disabled with the reason."""

    def __init__(self, image: str, parent=None):
        super().__init__(parent)
        self.image = image
        info = images.image_info(image)
        self.info = info
        self.setWindowTitle("Get the Android image")
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)
        t = QLabel(f"<b>{image}</b> (Android {info.android}) is not on this PC yet. "
                   "Where should it come from?")
        t.setWordWrap(True)
        lay.addWidget(t)
        self.radios: dict[str, QRadioButton] = {}
        texts = {
            "download": f"Download it from BlueStacks' servers ({info.size / 2**20:,.0f} MB, about "
                        f"{info.size * 4 / 2**30:.1f} GB on disk once unpacked)",
            "bluestacks": "Use the BlueStacks installed on this PC (its image files are copied; "
                          "BlueStacks is not changed)",
            "file": "Use a file I downloaded (the BlueStacks image installer, a .exe of about "
                    f"{info.size / 2**20:,.0f} MB)",
        }
        for s in SOURCES:
            ok, why = source_available(s, image)
            if s == "bluestacks" and not images.bluestacks_engine_dir():
                continue                      # hidden where there is no BlueStacks to use
            rb = QRadioButton(texts[s])
            rb.setEnabled(ok)
            if not ok:
                rb.setToolTip(why)
            lay.addWidget(rb)
            if not ok:
                lb = QLabel(why)
                lb.setProperty("muted", True)
                lb.setWordWrap(True)
                lb.setContentsMargins(24, 0, 0, 0)
                lay.addWidget(lb)
            self.radios[s] = rb
        first = default_source(image)
        self.radios[first].setChecked(True)
        hint = QLabel(f"Without the internet: get the installer from {info.url} on another "
                      "connection, then choose \"Use a file I downloaded\".")
        hint.setProperty("muted", True)
        hint.setWordWrap(True)
        hint.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lay.addWidget(hint)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton("Cancel")
        cancel.setAutoDefault(False)
        cancel.clicked.connect(self.reject)
        ok = QPushButton("Continue")
        ok.setDefault(True)
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        lay.addLayout(row)

    def source(self) -> str:
        for s, rb in self.radios.items():
            if rb.isChecked():
                return s
        return "file"


def pick_installer(parent, image: str) -> str:
    """File dialog for the downloaded installer ("" = cancelled)."""
    p, _ = QFileDialog.getOpenFileName(
        parent, f"The downloaded {image} image installer", str(Path.home() / "Downloads"),
        "BlueStacks image installer (*.exe);;All files (*)")
    return p


class _InstallThread(QThread):
    progress = Signal(str, object, object)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, image: str, source: str, path: str, parent=None):
        super().__init__(parent)
        self.image, self.source, self.path = image, source, path
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        cb = lambda st, d, t: self.progress.emit(st, d, t)      # noqa: E731
        stop = lambda: self._cancel                               # noqa: E731
        try:
            if self.source == "download":
                out = images.install_image(self.image, progress=cb, cancel=stop)
            elif self.source == "bluestacks":
                out = images.install_from_bluestacks(self.image, progress=cb, cancel=stop)
            else:
                out = images.install_from_file(Path(self.path), want=self.image, progress=cb,
                                               cancel=stop)
            self.finished_ok.emit(str(out))
        except images.Cancelled:
            self.failed.emit("cancelled" + (" (the partial download is kept and resumes next time)"
                                            if self.source == "download" else ""))
        except netpolicy.OfflineError as e:
            self.failed.emit(netpolicy.friendly(e))
        except Exception as e:                   # network, disk, 7-Zip, a wrong file ...
            self.failed.emit(str(e))


def ensure_image(parent, image: str, instance: str = "", source: str = "", path: str = "") -> bool:
    """Make `image` ready (assets built and patched). True = ready. `source`/`path` as chosen in the
    instance dialog; empty = ask. Shows its own progress and error dialogs."""
    if image in images.installed_images():
        return True
    info = images.image_info(image)

    def log(text: str) -> None:
        if instance:
            activity.append(instance, f"image {image}: {text}")
    if not source:
        dlg = ImageSourceDialog(image, parent)
        if dlg.exec() != QDialog.Accepted:
            return False
        source = dlg.source()
    if source == "file" and not path:
        path = pick_installer(parent, image)
        if not path:
            return False
    ok, why = source_available(source, image)
    if not ok:
        QMessageBox.warning(parent, "Image not ready", f"{image}: {why}")
        return False
    if source == "download" and QMessageBox.question(
            parent, "Download Android image",
            f"Download {image} (Android {info.android}) from BlueStacks' servers "
            f"({info.size / 2**20:,.0f} MB)?") != QMessageBox.Yes:
        return False
    titles = {"download": f"Downloading {image}...", "bluestacks": f"Copying {image} from BlueStacks...",
              "file": f"Unpacking {Path(path).name}..."}
    dlg = ProgressDialog(titles[source], "Cancel", 0, 1000, parent)
    dlg.setWindowTitle("Preparing Android image")
    dlg.setWindowModality(Qt.WindowModal)
    th = _InstallThread(image, source, path, parent)
    result = {"ok": False, "err": ""}
    last = {"s": ""}

    def on_progress(stage, done, total):
        if stage != last["s"]:
            last["s"] = stage
            log(LABELS.get(stage, stage))
        name = LABELS.get(stage, stage.capitalize())
        if stage == "download" and total:
            name += f" {done / 2**20:,.0f} / {total / 2**20:,.0f} MB"
        dlg.setLabelText(f"{name} - {image}")
        dlg.setValue(int(1000 * done / total) if total else 0)

    def on_ok(_p):
        result["ok"] = True
        dlg.close()

    def on_fail(msg):
        result["err"] = msg
        dlg.close()
    th.progress.connect(on_progress)
    th.finished_ok.connect(on_ok)
    th.failed.connect(on_fail)
    dlg.canceled.connect(th.cancel)
    log({"download": f"download from BlueStacks' servers ({info.size / 2**20:,.0f} MB)",
         "bluestacks": "copy from the installed BlueStacks",
         "file": f"use the downloaded file {Path(path).name}"}[source])
    th.start()
    dlg.exec()
    th.wait()
    if result["ok"]:
        log("ready")
        for note in images.pending_online_fixes().get(image, []):
            log(note)
        return True
    log(f"FAILED: {result['err'] or 'cancelled'}")
    box = QMessageBox(QMessageBox.Warning, "Image not ready",
                      f"{image}: {result['err'] or 'cancelled'}", QMessageBox.Ok, parent)
    box.setTextInteractionFlags(Qt.TextSelectableByMouse)   # URL / path to copy
    box.exec()
    return False
