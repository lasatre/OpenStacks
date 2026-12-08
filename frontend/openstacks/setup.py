"""First-launch setup (NOTES 10aq): Welcome, Internet, Online features, Get started.

A themed dialog (the app's dialog frame and colours) with a step indicator and Back / Next:

  1 Welcome      the theme (System / Light / Dark), applied live
  2 Internet     Online or Offline ("OpenStacks never contacts the internet"); separately, whether
                 Android itself gets internet (QEMU restrict=on)
  3 Online       one switch per online feature, each with what it does and which server it contacts
                 (skipped when Offline is chosen)
  4 Get started  create an instance, import from BlueStacks, or skip

Nothing is saved before the move to page 4 (closing earlier leaves the app offline and the setup
shows again next time: until a choice is made OpenStacks contacts nobody, netpolicy.hold). Reachable
later from Settings > Internet > Run setup again. An existing user (instances already there) is never
shown it: the manager marks setup_done with the current settings.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QApplication, QCheckBox, QDialog, QFrame, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget)

from . import bsimport, brand, netpolicy, theme

STEPS = ("Welcome", "Internet", "Online features", "Get started")


class StepBar(QWidget):
    """Numbered dots joined by a line; done = filled, current = ringed, skipped = dimmed."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.current = 0
        self.skipped: set[int] = set()
        self.setFixedHeight(54)

    def set_state(self, current: int, skipped: set[int]) -> None:
        self.current, self.skipped = current, set(skipped)
        self.update()

    def paintEvent(self, _ev) -> None:
        t = theme.tokens()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        n = len(STEPS)
        w = self.width()
        gap = w / n
        r = 11
        cy = 18
        f = QFont(self.font())
        f.setPointSizeF(max(8.0, f.pointSizeF() - 1))
        for i, name in enumerate(STEPS):
            cx = gap * (i + 0.5)
            if i < n - 1:
                done_line = i < self.current and (i + 1) not in self.skipped or (i + 1) < self.current
                p.setPen(QPen(QColor(t["accent"] if done_line else t["border"]), 2))
                p.drawLine(int(cx + r + 6), cy, int(cx + gap - r - 6), cy)
            skipped = i in self.skipped
            done = i < self.current and not skipped
            cur = i == self.current
            if cur:
                p.setPen(QPen(QColor(t["accent"]), 2))
                p.setBrush(QColor(t["dlg"]))
            elif done:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(t["accent"]))
            else:
                p.setPen(QPen(QColor(t["border"]), 2))
                p.setBrush(Qt.NoBrush)
            p.drawEllipse(QRectF(cx - r, cy - r, 2 * r, 2 * r))
            p.setFont(f)
            if done:
                p.setPen(QColor(t["on_accent"]))
                txt = "✓"
            else:
                p.setPen(QColor(t["accent"] if cur else t["muted"]))
                txt = "–" if skipped else str(i + 1)
            p.drawText(QRectF(cx - r, cy - r, 2 * r, 2 * r), Qt.AlignCenter, txt)
            p.setPen(QColor(t["text"] if cur else t["muted"]))
            p.drawText(QRectF(cx - gap / 2, cy + r + 4, gap, 18), Qt.AlignHCenter | Qt.AlignTop,
                       name + (" (skipped)" if skipped else ""))
        p.end()


class ChoiceCard(QFrame):
    """A big clickable card (title, text). Checkable ones behave like radio buttons within a group."""
    clicked = Signal()

    def __init__(self, title: str, body: str, parent=None, checkable: bool = True,
                 badge: str = ""):
        super().__init__(parent)
        self.setObjectName("setupCard")
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self._checked = False
        self._checkable = checkable
        self._enabled = True
        v = QVBoxLayout(self)
        v.setContentsMargins(18, 16, 18, 16)
        v.setSpacing(6)
        top = QHBoxLayout()
        self.title = QLabel(title)
        self.title.setObjectName("cardTitle")
        top.addWidget(self.title, 1)
        if badge:
            b = QLabel(badge)
            b.setObjectName("cardBadge")
            top.addWidget(b)
        v.addLayout(top)
        self.body = QLabel(body)
        self.body.setWordWrap(True)
        self.body.setObjectName("cardBody")
        v.addWidget(self.body)
        v.addStretch(1)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def setChecked(self, on: bool) -> None:
        self._checked = bool(on)
        self.setProperty("sel", self._checked)
        self.style().unpolish(self)
        self.style().polish(self)

    def isChecked(self) -> bool:
        return self._checked

    def setCardEnabled(self, on: bool, why: str = "") -> None:
        self._enabled = on
        self.setProperty("off", not on)
        self.setToolTip(why)
        self.setCursor(Qt.PointingHandCursor if on else Qt.ForbiddenCursor)
        self.style().unpolish(self)
        self.style().polish(self)

    def mouseReleaseEvent(self, ev) -> None:
        if self._enabled and ev.button() == Qt.LeftButton and self.rect().contains(ev.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(ev)

    def keyPressEvent(self, ev) -> None:
        if self._enabled and ev.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(ev)


def _heading(text: str, sub: str = "") -> QWidget:
    w = QWidget()
    v = QVBoxLayout(w)
    v.setContentsMargins(0, 0, 0, 0)
    v.setSpacing(4)
    h = QLabel(text)
    h.setObjectName("setupH1")
    v.addWidget(h)
    if sub:
        s = QLabel(sub)
        s.setWordWrap(True)
        s.setProperty("muted", True)
        v.addWidget(s)
    return w


class SetupDialog(QDialog):
    """The first-launch setup. `create_instance` (callable(parent) -> bool) and the import dialog are
    the Get started actions; both are given by the manager so the dialog stays testable."""

    def __init__(self, store, parent=None, create_instance=None, rerun: bool = False):
        super().__init__(parent)
        self.store = store
        self.create_instance = create_instance
        self.rerun = rerun
        self.finished_setup = False
        self.created: list[str] = []
        g = store.global_settings
        self._theme0 = g.theme
        self.theme_choice = g.theme
        self.offline = bool(g.offline) if rerun else False
        self.setWindowTitle("OpenStacks setup")
        self.setFixedSize(760, 600)
        root = QVBoxLayout(self)
        root.setContentsMargins(34, 12, 34, 22)
        root.setSpacing(8)
        self.steps = StepBar()
        root.addWidget(self.steps)
        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)
        self.pages = [self._welcome(), self._internet(), self._online(), self._start()]
        for p in self.pages:
            self.stack.addWidget(p)
        sep = QFrame()
        sep.setObjectName("dlgSep")
        root.addWidget(sep)
        bar = QHBoxLayout()
        self.btn_back = QPushButton("Back")
        self.btn_back.setAutoDefault(False)
        self.btn_back.clicked.connect(self.back)
        self.btn_next = QPushButton("Next")
        self.btn_next.setDefault(True)
        self.btn_next.setProperty("primary", True)
        self.btn_next.clicked.connect(self.next)
        bar.addWidget(self.btn_back)
        bar.addStretch(1)
        bar.addWidget(self.btn_next)
        root.addLayout(bar)
        self.index = 0
        self._built = True
        self._restyle()
        self._show(0)

    # -- pages ------------------------------------------------------------------------------
    def _page(self) -> tuple[QWidget, QVBoxLayout]:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 8, 0, 0)
        v.setSpacing(12)
        return w, v

    def _welcome(self) -> QWidget:
        w, v = self._page()
        logo = QLabel()
        logo.setAlignment(Qt.AlignCenter)
        self.logo = logo
        v.addWidget(logo)
        self._set_logo()
        h = QLabel("Welcome to OpenStacks")
        h.setObjectName("setupH1")
        h.setAlignment(Qt.AlignCenter)
        v.addWidget(h)
        t = QLabel("OpenStacks runs Android apps and games on your PC. This takes a minute: "
                   "pick how it looks, decide what may use the internet, and make your first "
                   "instance. Everything can be changed later in Settings.")
        t.setWordWrap(True)
        t.setAlignment(Qt.AlignCenter)
        t.setProperty("muted", True)
        v.addWidget(t)
        v.addSpacing(8)
        lb = QLabel("Choose a theme")
        lb.setAlignment(Qt.AlignCenter)
        v.addWidget(lb)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.theme_cards: dict[str, ChoiceCard] = {}
        for key, label in brand.THEMES:
            body = {"system": "Light or dark, like Windows.", "light": "Bright windows.",
                    "dark": "Dark windows."}[key]
            c = ChoiceCard(label.replace("Follow the system", "System"), body)
            c.clicked.connect(lambda k=key: self._pick_theme(k))
            self.theme_cards[key] = c
            row.addWidget(c)
        v.addLayout(row)
        v.addStretch(1)
        self._mark_theme()
        return w

    def _set_logo(self) -> None:
        # the mark alone: "Welcome to OpenStacks" right under it already says the name
        dpr = self.devicePixelRatioF()
        pm = brand.app_icon().pixmap(QSize(96, 96), dpr)
        if not pm.isNull():
            self.logo.setPixmap(pm)

    def _pick_theme(self, key: str) -> None:
        self.theme_choice = key
        brand.apply_theme(QApplication.instance(), key)      # live
        self._mark_theme()

    def _mark_theme(self) -> None:
        for k, c in self.theme_cards.items():
            c.setChecked(k == self.theme_choice)

    def _internet(self) -> QWidget:
        w, v = self._page()
        v.addWidget(_heading("Internet", "OpenStacks can work entirely without the internet. "
                             "You decide."))
        row = QHBoxLayout()
        row.setSpacing(14)
        self.card_online = ChoiceCard(
            "Online", "Download Android images, game controls and app fixes, and look for "
            "updates. You choose which of these on the next page.")
        self.card_offline = ChoiceCard(
            "Offline", "OpenStacks never contacts the internet. Android images come from an "
            "installed BlueStacks or from a file you downloaded yourself.")
        self.card_online.clicked.connect(lambda: self._pick_net(False))
        self.card_offline.clicked.connect(lambda: self._pick_net(True))
        row.addWidget(self.card_online)
        row.addWidget(self.card_offline)
        v.addLayout(row)
        v.addSpacing(6)
        self.ck_guest = QCheckBox("Block internet inside Android too")
        self.ck_guest.setChecked(self.store.global_settings.block_guest_net)
        v.addWidget(self.ck_guest)
        n = QLabel("Separate from the choice above: with this on, apps in Android get no network "
                   "at all (adb, game controls and everything on the host side keep working). "
                   "Off by default.")
        n.setWordWrap(True)
        n.setProperty("muted", True)
        n.setContentsMargins(26, 0, 0, 0)
        v.addWidget(n)
        v.addStretch(1)
        self._pick_net(self.offline)
        return w

    def _pick_net(self, offline: bool) -> None:
        self.offline = offline
        self.card_online.setChecked(not offline)
        self.card_offline.setChecked(offline)
        if getattr(self, "_built", False):
            self.steps.set_state(self.index, self._skipped())

    def _feature(self, key: str, title: str, text: str, server: str, checked: bool) -> QCheckBox:
        ck = QCheckBox(title)
        ck.setChecked(checked)
        ck.setObjectName("featTitle")
        lb = QLabel(f"{text}  <span style='color:{theme.tokens()['muted']}'>Contacts: {server}</span>")
        lb.setWordWrap(True)
        lb.setTextFormat(Qt.RichText)
        lb.setProperty("muted", True)
        lb.setContentsMargins(26, 0, 0, 0)
        self._feat_box.addWidget(ck)
        self._feat_box.addWidget(lb)
        self._feat_labels.append((lb, server, text))
        return ck

    def _online(self) -> QWidget:
        w, v = self._page()
        v.addWidget(_heading("Online features", "Each one only contacts the server named under "
                             "it, and only when you use it. Turn off what you don't want."))
        g = self.store.global_settings
        self._feat_box = QVBoxLayout()
        self._feat_box.setSpacing(5)
        self._feat_labels: list = []
        d = lambda attr: getattr(g, attr) if self.rerun else True      # noqa: E731
        self.f_images = self._feature(
            "images", "Download Android images",
            "Fetches the Android system images when you create an instance.",
            "BlueStacks' download servers (cdn3.bluestacks.com)", d("images_download"))
        self.f_controls = self._feature(
            "controls", "Game controls for games without local ones",
            "Looks up BlueStacks' key mapping for a game you open (only its package name is sent).",
            "BlueStacks' cloud (cloud.bluestacks.com, eb.bluestacks.com)", d("controls_download"))
        self.f_hotfix = self._feature(
            "hotfix", "App fixes for games that need BlueStacks' patching",
            "Keeps the list of such games and BlueStacks' fix library current (about once a day).",
            "BlueStacks (cloud.bluestacks.com, ak-build.bluestacks.com)", d("online_refresh"))
        self.f_follow = QCheckBox("Advanced: also take new fix-library versions OpenStacks does not know yet")
        self.f_follow.setChecked(g.follow_lib_updates if self.rerun else False)
        self.f_follow.setContentsMargins(26, 0, 0, 0)
        self.f_follow.setToolTip("Off (recommended): only libraries whose checksum this OpenStacks "
                                 "release lists are installed into your Android images.")
        row = QHBoxLayout()
        row.setContentsMargins(26, 0, 0, 0)
        row.addWidget(self.f_follow)
        self._feat_box.addLayout(row)
        self.f_hotfix.toggled.connect(self.f_follow.setEnabled)
        self.f_update = self._feature(
            "update", "Check for OpenStacks updates",
            "Tells you when a new release exists. Nothing is downloaded or installed.",
            "GitHub (api.github.com)", d("update_check"))
        self.f_third = self._feature(
            "thirdparty", "Third-party downloads",
            "The Lawnchair launcher, Magisk (root) and Google's adb platform-tools, when needed.",
            "GitHub (github.com) and Google (dl.google.com)", d("third_party_downloads"))
        v.addLayout(self._feat_box)
        v.addStretch(1)
        self.f_follow.setEnabled(self.f_hotfix.isChecked())
        return w

    def _start(self) -> QWidget:
        w, v = self._page()
        v.addWidget(_heading("Get started", "Add your first Android instance now, or do it later "
                             "from the manager."))
        self.card_create = ChoiceCard(
            "Create an instance", "Pick an Android version and a size for it. If the image is "
            "not on this PC yet you choose where it comes from.", checkable=False)
        self.card_import = ChoiceCard(
            "Import from BlueStacks", "Bring your BlueStacks instances (apps, accounts and files) "
            "over as a copy. BlueStacks is not changed.", checkable=False)
        self.card_skip = ChoiceCard(
            "Skip for now", "Open the manager with no instances. + Instance creates one any time.",
            checkable=False)
        self.card_create.clicked.connect(self._do_create)
        self.card_import.clicked.connect(self._do_import)
        self.card_skip.clicked.connect(self._finish)
        for c in (self.card_create, self.card_import, self.card_skip):
            v.addWidget(c)
        has_bs = bsimport.data_dir() is not None
        self.card_import.setCardEnabled(has_bs, "" if has_bs else "BlueStacks 5 was not found on this PC.")
        if not has_bs:
            self.card_import.body.setText("BlueStacks 5 was not found on this PC (Windows only).")
        v.addStretch(1)
        return w

    # -- navigation -------------------------------------------------------------------------
    def _skipped(self) -> set[int]:
        return {2} if self.offline else set()

    def _show(self, i: int) -> None:
        self.index = i
        self.stack.setCurrentIndex(i)
        self.steps.set_state(i, self._skipped())
        self.btn_back.setVisible(i > 0)
        self.btn_next.setVisible(i < 3)
        self.btn_next.setText("Next")

    def next(self) -> None:
        i = self.index + 1
        if i == 2 and self.offline:
            i = 3
        if i == 3:
            self.commit()
        self._show(min(i, 3))

    def back(self) -> None:
        i = self.index - 1
        if i == 2 and self.offline:
            i = 1
        self._show(max(i, 0))

    # -- results ----------------------------------------------------------------------------
    def commit(self) -> None:
        """Write the choices into the settings and end the offline hold."""
        g = self.store.global_settings
        g.theme = self.theme_choice
        g.offline = self.offline
        g.block_guest_net = self.ck_guest.isChecked()
        if not self.offline:             # offline keeps the switches as they were (the master wins)
            g.images_download = self.f_images.isChecked()
            g.controls_download = self.f_controls.isChecked()
            g.online_refresh = self.f_hotfix.isChecked()
            g.follow_lib_updates = self.f_follow.isChecked() and self.f_hotfix.isChecked()
            g.update_check = self.f_update.isChecked()
            g.third_party_downloads = self.f_third.isChecked()
        g.setup_done = True
        self.store.save()
        netpolicy.hold(False)
        from . import hotfix
        hotfix.configure(g)

    def _do_create(self) -> None:
        if self.create_instance and self.create_instance(self):
            self._finish()

    def _do_import(self) -> None:
        from .importdlg import ImportDialog
        dlg = ImportDialog(self.store, self)
        dlg.exec()
        if dlg.created:
            self.created += dlg.created
            self._finish()

    def _finish(self) -> None:
        self.finished_setup = True
        self.accept()

    def reject(self) -> None:
        if not self.finished_setup and self.theme_choice != self._theme0 and self.index < 3:
            brand.apply_theme(QApplication.instance(), self._theme0)   # nothing was saved: undo
        super().reject()

    # -- look -------------------------------------------------------------------------------
    def _restyle(self) -> None:
        t = theme.tokens()
        sheet = f"""
QLabel#setupH1 {{ font-size: 22px; font-weight: bold; color: {t['text']}; }}
QFrame#setupCard {{ background: {t['row']}; border: 2px solid {t['border']}; border-radius: 10px; }}
QFrame#setupCard:hover {{ border-color: {t['muted']}; background: {t['row_hover']}; }}
QFrame#setupCard[sel="true"] {{ border-color: {t['accent']}; background: {t['row_current']}; }}
QFrame#setupCard[off="true"] {{ background: transparent; border-style: dashed; }}
QFrame#setupCard QLabel#cardTitle {{ font-size: 15px; font-weight: bold; color: {t['text']}; }}
QFrame#setupCard QLabel#cardBody {{ color: {t['muted']}; }}
QFrame#setupCard[off="true"] QLabel {{ color: {t['muted']}; }}
QFrame#setupCard QLabel#cardBadge {{ color: {t['on_accent']}; background: {t['accent']};
    border-radius: 8px; padding: 1px 8px; }}
QCheckBox#featTitle {{ font-weight: bold; }}
"""
        if sheet == getattr(self, "_sheet", None):
            return                      # setStyleSheet itself raises palette events: no loop
        self._sheet = sheet
        self.setStyleSheet(sheet)
        self._set_logo() if hasattr(self, "logo") else None
        self.steps.update()
        for lb, server, text in getattr(self, "_feat_labels", []):
            lb.setText(f"{text}  <span style='color:{t['muted']}'>Contacts: {server}</span>")

    def changeEvent(self, ev) -> None:
        if ev.type() in (QEvent.PaletteChange, QEvent.ApplicationPaletteChange) and hasattr(self, "stack"):
            self._restyle()
        super().changeEvent(ev)
