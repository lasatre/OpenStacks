"""Import instances from an installed BlueStacks (NOTES 10aq; the logic is bsimport.py).

Lists BlueStacks' instances with name, Android version, disk size and settings, and the free
space where the copies go. A ticked instance becomes an OpenStacks instance with the same cores,
memory, resolution and DPI and a copy of its Data.vhdx (progress bar, cancel removes the partial
copy). If the Android image is not on this PC the image dialog is offered first (the installed
BlueStacks is the obvious source)."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QProgressBar, QPushButton, QScrollArea, QVBoxLayout, QWidget)

from . import bsimport, imageflow, images, theme


def _gb(n: int) -> str:
    return f"{n / 2**30:,.1f} GB"


class _ImportThread(QThread):
    progress = Signal(int, object, object)        # index, done, total
    started_one = Signal(int)
    one_done = Signal(int, str)                   # index, instance name
    failed = Signal(int, str)
    all_done = Signal()

    def __init__(self, store, items, parent=None):
        super().__init__(parent)
        self.store, self.items = store, items
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def run(self) -> None:
        for k, bi in enumerate(self.items):
            if self._cancel:
                break
            self.started_one.emit(k)
            try:
                inst = bsimport.import_instance(
                    self.store, bi,
                    progress=lambda d, t, k=k: self.progress.emit(k, d, t),
                    cancel=lambda: self._cancel)
                self.one_done.emit(k, inst.name)
            except images.Cancelled:
                self.failed.emit(k, "cancelled; the partial copy was removed")
                break
            except Exception as e:                # noqa: BLE001 - shown to the user
                self.failed.emit(k, str(e))
        self.all_done.emit()


class ImportDialog(QDialog):
    def __init__(self, store, parent=None, instances=None):
        super().__init__(parent)
        self.store = store
        self.created: list[str] = []
        self.setWindowTitle("Import from BlueStacks")
        self.setMinimumWidth(640)
        self._busy = False
        self._thread = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(10)
        h = QLabel("Import from BlueStacks")
        h.setProperty("heading", True)
        lay.addWidget(h)
        sub = QLabel("Each ticked instance becomes an OpenStacks instance with the same settings "
                     "and a copy of its Android data (apps, accounts, files). BlueStacks itself is "
                     "not changed. Close BlueStacks first.")
        sub.setWordWrap(True)
        sub.setProperty("muted", True)
        lay.addWidget(sub)
        self.instances = bsimport.list_instances() if instances is None else instances
        self.checks: list[QCheckBox] = []
        self.status: list[QLabel] = []
        self.bars: list[QProgressBar] = []
        holder = QWidget()
        hv = QVBoxLayout(holder)
        hv.setContentsMargins(0, 0, 8, 0)
        hv.setSpacing(6)
        ready = set(images.installed_images())
        for bi in self.instances:
            hv.addWidget(self._row(bi, ready))
        if not self.instances:
            lb = QLabel("No BlueStacks instances were found on this PC.")
            lb.setProperty("muted", True)
            hv.addWidget(lb)
        hv.addStretch(1)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidget(holder)
        self.scroll.setMinimumHeight(min(330, 90 * max(1, len(self.instances)) + 10))
        lay.addWidget(self.scroll, 1)
        self.lb_space = QLabel()
        self.lb_space.setWordWrap(True)
        lay.addWidget(self.lb_space)
        self.lb_warn = QLabel()
        self.lb_warn.setWordWrap(True)
        lay.addWidget(self.lb_warn)
        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_cancel = QPushButton("Close")
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self._cancel_or_close)
        self.btn_go = QPushButton("Import")
        self.btn_go.setDefault(True)
        self.btn_go.clicked.connect(self._start)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_go)
        lay.addLayout(row)
        self._update()

    # -- rows -------------------------------------------------------------------------------
    def _row(self, bi: bsimport.BsInstance, ready: set) -> QWidget:
        f = QFrame()
        f.setObjectName("importRow")
        g = QVBoxLayout(f)
        g.setContentsMargins(10, 8, 10, 8)
        g.setSpacing(4)
        top = QHBoxLayout()
        ck = QCheckBox(f"{bi.display_name}")
        ck.setEnabled(bi.importable)
        ck.toggled.connect(lambda _v: self._update())
        self.checks.append(ck)
        top.addWidget(ck, 1)
        right = QLabel(f"Android {bi.android}  •  {_gb(bi.size)}")
        top.addWidget(right)
        g.addLayout(top)
        det = QLabel(f"{bi.name}  •  {bi.cpus} CPU cores  •  {bi.ram_mb / 1024:g} GB memory  "
                     f"•  {bi.resolution}  •  {bi.dpi} dpi")
        det.setProperty("muted", True)
        g.addWidget(det)
        if bi.has_parent:
            msg = "Its disk is a differencing disk (it depends on a parent disk): cannot be imported."
        elif bi.image in ready:
            msg = f"Android {bi.android} image: ready"
        else:
            msg = (f"Android {bi.android} image is not on this PC yet: you will be asked where to "
                   "get it (the installed BlueStacks works).")
        st = QLabel(msg)
        st.setWordWrap(True)
        st.setProperty("muted", True)
        self.status.append(st)
        g.addWidget(st)
        bar = QProgressBar()
        bar.setRange(0, 1000)
        bar.setVisible(False)
        self.bars.append(bar)
        g.addWidget(bar)
        return f

    def selected(self) -> list[bsimport.BsInstance]:
        return [bi for bi, ck in zip(self.instances, self.checks) if ck.isChecked()]

    def _update(self) -> None:
        sel = self.selected()
        need = sum(b.size for b in sel)
        dest = Path(self.store.global_settings.resolved_instances_dir())
        free = bsimport.free_space(dest)
        t = (f"Copies go to {dest}. Free space there: {_gb(free)}"
             + (f"; selected: {_gb(need)}" if sel else "") + ".")
        self.lb_space.setText(t)
        warn = []
        if sel and free < need + bsimport.MARGIN:
            warn.append("Not enough free space for the selected instances (2 GB are kept spare).")
        run = bsimport.bluestacks_running()
        if run:
            warn.append("BlueStacks is running (" + ", ".join(run) + "). Close it before importing.")
        self.lb_warn.setText(" ".join(warn))
        self.lb_warn.setStyleSheet(f"color: {theme.tokens()['danger']};" if warn else "")
        self.btn_go.setEnabled(bool(sel) and not warn and not self._busy)

    # -- running ----------------------------------------------------------------------------
    def _start(self) -> None:
        sel = self.selected()
        if not sel:
            return
        for img in sorted({b.image for b in sel}):
            if img not in images.installed_images():
                src = "bluestacks" if imageflow.source_available("bluestacks", img)[0] else ""
                if not imageflow.ensure_image(self, img, source=src):
                    return
        self._busy = True
        for ck in self.checks:
            ck.setEnabled(False)
        self.btn_go.setEnabled(False)
        self.btn_cancel.setText("Cancel")
        self._idx = [self.instances.index(b) for b in sel]
        th = _ImportThread(self.store, sel, self)
        th.started_one.connect(lambda k: (self.bars[self._idx[k]].setVisible(True),
                                          self.status[self._idx[k]].setText("Copying...")))
        th.progress.connect(lambda k, d, t: self.bars[self._idx[k]].setValue(
            int(1000 * d / t) if t else 0))
        th.one_done.connect(self._one_done)
        th.failed.connect(self._failed)
        th.all_done.connect(self._all_done)
        self._thread = th
        th.start()

    def _one_done(self, k: int, name: str) -> None:
        self.created.append(name)
        self.bars[self._idx[k]].setValue(1000)
        self.status[self._idx[k]].setText(f"Imported as {name}")

    def _failed(self, k: int, msg: str) -> None:
        self.bars[self._idx[k]].setVisible(False)
        self.status[self._idx[k]].setText(f"Not imported: {msg}")
        self.status[self._idx[k]].setStyleSheet(f"color: {theme.tokens()['danger']};")

    def _all_done(self) -> None:
        self._busy = False
        self._thread.wait()
        self.btn_cancel.setText("Close")
        for ck, bi in zip(self.checks, self.instances):
            ck.setEnabled(bi.importable)
        self._update()
        if self.created:
            self.btn_go.setText("Import more")
            theme.Framer.fit_buttons(self)       # the longer label must not clip

    def _cancel_or_close(self) -> None:
        if self._busy and self._thread:
            self._thread.cancel()
            self.btn_cancel.setEnabled(False)
            return
        (self.accept if self.created else self.reject)()

    def reject(self) -> None:
        if self._busy:
            self._cancel_or_close()
            return
        super().reject()
