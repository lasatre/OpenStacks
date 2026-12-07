"""Look of the instance manager: colour tokens, the one stylesheet, and the instance row.

All colours of the manager live in TOKENS below (a dark navy and a light set) and are
turned into a single stylesheet by stylesheet(); nothing else in the manager hard-codes a
colour. The stylesheet is set on the manager's central widget only, so dialogs keep the
normal application look. Behaviour stays in manager.py; this module only draws and emits
signals (the row knows nothing about instances beyond what update_row() is given).
"""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QCheckBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget)

from . import icons

# -- the colour block ---------------------------------------------------------------------
TOKENS = {
    "dark": dict(
        bg="#1c1d38", panel="#24264a", row="#25274b", row_alt="#2c2e57", row_hover="#363968",
        row_current="#3a3e78", border="#40437a", text="#e8e9f7", muted="#9a9dc8",
        accent="#3b82f6", accent_hover="#5a96f8", on_accent="#ffffff",
        danger="#f0626b", ok="#3ddc97", warn="#f5a524", field="#15162d",
        icon="#c9cbe8", icon_hover="#ffffff", tile_hover="#44488a",
    ),
    "light": dict(
        bg="#f1f2fa", panel="#e6e8f6", row="#ffffff", row_alt="#f5f6fd", row_hover="#e4e8fb",
        row_current="#d8def8", border="#c7cbe6", text="#1d1e33", muted="#666a8c",
        accent="#2563eb", accent_hover="#3b78f0", on_accent="#ffffff",
        danger="#d93f4a", ok="#1a9f64", warn="#c77f0a", field="#ffffff",
        icon="#4a4e73", icon_hover="#111224", tile_hover="#cdd3f3",
    ),
}


def arrow_url(color: str) -> str:
    """Path of a PNG of our chevron in `color` (QSS images need a file); cached in the temp
    dir, rendered from icons.py so the dropdown arrow matches the other icons."""
    import tempfile
    from pathlib import Path
    d = Path(tempfile.gettempdir()) / "openstacks-ui"
    f = d / f"chevron-{color.lstrip('#')}.png"
    if not f.exists():
        d.mkdir(parents=True, exist_ok=True)
        pm = icons.icon("chevron_down", color).pixmap(QSize(24, 24))
        if not pm.save(str(f), "PNG"):
            return ""
    return f.as_posix()


def stylesheet(t: dict) -> str:
    """The manager's whole stylesheet from one token set."""
    return f"""
#mgrRoot, #mgrScroll, #mgrList {{ background: {t['bg']}; color: {t['text']}; }}
#mgrRoot QLabel {{ background: transparent; color: {t['text']}; }}
#mgrRoot QLabel[muted="true"] {{ color: {t['muted']}; }}
#mgrRoot QLabel[err="true"] {{ color: {t['danger']}; }}
#mgrRoot QLabel[state="running"] {{ color: {t['ok']}; }}
#mgrRoot QLabel[state="stopping"] {{ color: {t['warn']}; }}
#mgrRoot QCheckBox {{ color: {t['text']}; spacing: 8px; }}
#mgrRoot QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {t['muted']};
    border-radius: 2px; background: transparent; }}
#mgrRoot QCheckBox::indicator:checked {{ background: {t['accent']}; border-color: {t['accent']}; }}
#mgrRoot QCheckBox::indicator:hover {{ border-color: {t['text']}; }}
#mgrBar {{ background: {t['bg']}; }}
#mgrBottom {{ background: {t['panel']}; border-top: 1px solid {t['border']}; }}
#mgrTitle {{ background: {t['panel']}; border-bottom: 1px solid {t['border']}; }}
#mgrTitle QLabel {{ font-weight: bold; }}
QToolButton#winClose:hover {{ background: {t['danger']}; }}
#mgrRoot QMenu, QMenu#mgrMenu {{ background: {t['panel']}; color: {t['text']};
    border: 1px solid {t['border']}; padding: 4px; }}
QMenu#mgrMenu::item {{ padding: 6px 22px; border-radius: 3px; }}
QMenu#mgrMenu::item:selected {{ background: {t['accent']}; color: {t['on_accent']}; }}
QMenu#mgrMenu::separator {{ height: 1px; background: {t['border']}; margin: 4px 6px; }}
#mgrUpdate {{ background: {t['panel']}; border-bottom: 1px solid {t['border']}; }}
#mgrUpdate QLabel {{ color: {t['text']}; }}
#mgrUpdate QLabel a {{ color: {t['accent_hover']}; }}

QFrame#row {{ background: {t['row']}; border: none; border-radius: 0; }}
QFrame#row[alt="true"] {{ background: {t['row_alt']}; }}
QFrame#row:hover {{ background: {t['row_hover']}; }}
QFrame#row[current="true"] {{ background: {t['row_current']}; }}
QFrame#rowDetail {{ background: transparent; border: none; }}
QLabel#rowName {{ font-size: 13px; }}
QLabel#rowName[running="true"] {{ font-weight: bold; }}
QLabel#rowAndroid {{ color: {t['muted']}; }}
QLabel#rowThumb {{ background: {t['field']}; border: 1px solid {t['border']}; border-radius: 3px; }}
QLabel#detailThumb {{ background: {t['field']}; border: 1px solid {t['border']}; border-radius: 4px; }}
QFrame#rowSep {{ background: {t['border']}; border: none; max-width: 1px; min-width: 1px; }}

QPushButton {{ font-size: 12px; }}
QPushButton#startBtn, QPushButton#primary {{ background: {t['accent']}; color: {t['on_accent']};
    border: none; border-radius: 3px; padding: 6px 14px; font-weight: bold; }}
QPushButton#startBtn:hover, QPushButton#primary:hover {{ background: {t['accent_hover']}; }}
QPushButton#startBtn:disabled {{ background: {t['border']}; color: {t['muted']}; }}
QPushButton#startBtn[running="true"] {{ background: transparent; color: {t['danger']};
    border: 1px solid {t['danger']}; }}
QPushButton#startBtn[running="true"]:hover {{ background: {t['danger']}; color: {t['on_accent']}; }}
QPushButton#secondary {{ background: transparent; color: {t['text']}; border: 1px solid {t['muted']};
    border-radius: 3px; padding: 5px 12px; }}
QPushButton#secondary:hover {{ border-color: {t['text']}; background: {t['row_hover']}; }}
QPushButton#secondary:disabled {{ color: {t['muted']}; border-color: {t['border']}; }}
QPushButton#secondary[danger="true"]:enabled {{ color: {t['danger']}; border-color: {t['danger']}; }}

QToolButton {{ background: transparent; border: none; border-radius: 4px; padding: 4px; }}
QToolButton:hover {{ background: {t['tile_hover']}; }}
QToolButton:disabled {{ background: transparent; }}

QLineEdit#search {{ background: {t['field']}; color: {t['text']}; border: 1px solid {t['border']};
    border-radius: 3px; padding: 4px 6px; min-width: 150px; }}
QLineEdit#search:focus {{ border-color: {t['accent']}; }}
QComboBox#sortBox {{ background: {t['field']}; color: {t['text']}; border: 1px solid {t['border']};
    border-radius: 3px; padding: 4px 30px 4px 8px; min-width: 120px; }}
QComboBox#sortBox:hover {{ border-color: {t['muted']}; }}
QComboBox#sortBox:on, QComboBox#sortBox:focus {{ border-color: {t['accent']}; }}
QComboBox#sortBox:disabled {{ color: {t['muted']}; border-color: {t['border']}; }}
QComboBox#sortBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right;
    width: 26px; border: none; background: transparent; }}
QComboBox#sortBox::down-arrow {{ image: url({arrow_url(t['icon'])}); width: 16px; height: 16px; }}
QComboBox#sortBox::down-arrow:on, QComboBox#sortBox::down-arrow:hover {{
    image: url({arrow_url(t['icon_hover'])}); }}
QComboBox#sortBox::down-arrow:disabled {{ image: url({arrow_url(t['muted'])}); }}
QComboBox#sortBox QAbstractItemView {{ background: {t['field']}; color: {t['text']};
    selection-background-color: {t['accent']}; selection-color: {t['on_accent']};
    border: 1px solid {t['border']}; outline: 0; padding: 2px; }}
QComboBox#sortBox QAbstractItemView::item {{ min-height: 24px; padding: 2px 6px; }}

QScrollArea {{ border: none; background: {t['bg']}; }}
QScrollBar:vertical {{ background: {t['bg']}; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
"""


def statusbar_stylesheet(t: dict) -> str:
    """The status bar is a QMainWindow child outside the central widget: styled separately,
    from the same tokens, to read as one piece with the bottom bar above it."""
    return (f"QStatusBar {{ background: {t['panel']}; color: {t['muted']}; border: none; }}"
            f" QStatusBar::item {{ border: none; }}")


# -- android label ------------------------------------------------------------------------
ANDROID_LABELS = {
    "Nougat32": "Nougat 32-bit", "Nougat64": "Nougat 64-bit", "Pie64": "Pie 64-bit",
    "Rvc64": "Android 11", "Tiramisu64": "Android 13",
}
ANDROID_ORDER = ["Nougat32", "Nougat64", "Pie64", "Rvc64", "Tiramisu64"]


def android_label(image: str) -> str:
    return ANDROID_LABELS.get(image, image or "Android")


def android_rank(image: str) -> int:
    return ANDROID_ORDER.index(image) if image in ANDROID_ORDER else len(ANDROID_ORDER)


def _tool(icon_name: str, tip: str, parent: QWidget, size: int = 18, color: str | None = None
          ) -> QToolButton:
    b = QToolButton(parent)
    b.setIcon(icons.icon(icon_name, color))
    b.setIconSize(QSize(size, size))
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setProperty("iconName", icon_name)
    return b


def retint(btn: QToolButton, color: str) -> None:
    """Redraw a tool button's icon in `color` (after a theme change)."""
    btn.setIcon(icons.icon(btn.property("iconName"), color))


class InstanceRow(QFrame):
    """One instance: checkbox | thumbnail | name | Android | Start/Stop | actions | chevron,
    with a details panel that unfolds below."""
    picked = Signal(str)            # row clicked (becomes the current one)
    activated = Signal(str)         # double-click: boot if stopped, show the player
    checkedChanged = Signal(str, bool)
    startStop = Signal(str)
    openPlayer = Signal(str)
    settings = Signal(str)
    cloneReq = Signal(str)
    deleteReq = Signal(str)
    setDefault = Signal(str)

    THUMB = QSize(80, 45)
    BIG_THUMB = QSize(208, 117)

    def __init__(self, name: str, parent=None):
        super().__init__(parent)
        self.name = name
        self.setObjectName("row")
        self.setProperty("alt", False)
        self.setProperty("current", False)
        self._running = False
        self._icon_color = ""
        self._compact = False
        self._android = ""
        self._pm: QPixmap | None = None
        self._big_pm: QPixmap | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        top = QWidget(self)
        h = QHBoxLayout(top)
        h.setContentsMargins(14, 7, 12, 7)
        h.setSpacing(10)

        self.check = QCheckBox(top)
        self.check.setToolTip("Select for the batch actions below")
        self.check.toggled.connect(lambda on: self.checkedChanged.emit(self.name, on))
        h.addWidget(self.check)

        self.thumb = QLabel(top)
        self.thumb.setObjectName("rowThumb")
        self.thumb.setFixedSize(self.THUMB + QSize(2, 2))
        self.thumb.setAlignment(Qt.AlignCenter)
        h.addWidget(self.thumb)

        col = QVBoxLayout()
        col.setSpacing(0)
        self.lbl_name = QLabel(top)
        self.lbl_name.setObjectName("rowName")
        self.lbl_name.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.lbl_sub = QLabel(top)
        self.lbl_sub.setProperty("muted", True)
        self.lbl_sub.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        col.addWidget(self.lbl_name)
        col.addWidget(self.lbl_sub)
        h.addLayout(col, 1)

        self.lbl_android = QLabel(top)
        self.lbl_android.setObjectName("rowAndroid")
        self.lbl_android.setMinimumWidth(96)
        h.addWidget(self.lbl_android)

        self.btn_player = _tool("monitor", "Show this instance's player window", top)
        sp = self.btn_player.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        self.btn_player.setSizePolicy(sp)
        self.btn_player.clicked.connect(lambda: self.openPlayer.emit(self.name))
        h.addWidget(self.btn_player)

        self.btn_start = QPushButton("Start", top)
        self.btn_start.setObjectName("startBtn")
        self.btn_start.setFixedWidth(84)
        self.btn_start.setCursor(Qt.PointingHandCursor)
        self.btn_start.clicked.connect(lambda: self.startStop.emit(self.name))
        h.addWidget(self.btn_start)

        self.btn_settings = _tool("gear", "Edit this instance's settings", top)
        self.btn_settings.clicked.connect(lambda: self.settings.emit(self.name))
        self.btn_clone = _tool("clone", "Clone this instance", top)
        self.btn_clone.clicked.connect(lambda: self.cloneReq.emit(self.name))
        sep = QFrame(top)
        sep.setObjectName("rowSep")
        sep.setFixedSize(1, 18)
        self.btn_delete = _tool("trash", "Delete this instance", top)
        self.btn_delete.clicked.connect(lambda: self.deleteReq.emit(self.name))
        self.btn_expand = _tool("chevron_down", "Show details", top)
        self.btn_expand.clicked.connect(self.toggle_details)
        for w in (self.btn_settings, self.btn_clone, sep, self.btn_delete, self.btn_expand):
            h.addWidget(w)
        outer.addWidget(top)

        # details panel (hidden until the chevron is pressed)
        self.detail = QFrame(self)
        self.detail.setObjectName("rowDetail")
        d = QHBoxLayout(self.detail)
        d.setContentsMargins(48, 4, 18, 14)
        d.setSpacing(18)
        self.big_thumb = QLabel(self.detail)
        self.big_thumb.setObjectName("detailThumb")
        self.big_thumb.setFixedSize(self.BIG_THUMB + QSize(2, 2))
        self.big_thumb.setAlignment(Qt.AlignCenter)
        d.addWidget(self.big_thumb, 0, Qt.AlignTop)
        right = QVBoxLayout()
        right.setSpacing(8)
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(3)
        self._facts: dict[str, QLabel] = {}
        for r, key in enumerate(("Android", "Display", "CPU / RAM", "ADB", "VNC", "Status")):
            k = QLabel(key, self.detail)
            k.setProperty("muted", True)
            v = QLabel(self.detail)
            v.setTextInteractionFlags(Qt.TextSelectableByMouse)
            grid.addWidget(k, r, 0)
            grid.addWidget(v, r, 1)
            self._facts[key] = v
        grid.setColumnStretch(1, 1)
        right.addLayout(grid)
        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.btn_open = QPushButton("Open player", self.detail)
        self.btn_open.setObjectName("secondary")
        self.btn_open.clicked.connect(lambda: self.activated.emit(self.name))
        self.btn_default = QPushButton("Set default", self.detail)
        self.btn_default.setObjectName("secondary")
        self.btn_default.clicked.connect(lambda: self.setDefault.emit(self.name))
        self.btn_edit = QPushButton("Edit...", self.detail)
        self.btn_edit.setObjectName("secondary")
        self.btn_edit.clicked.connect(lambda: self.settings.emit(self.name))
        for b in (self.btn_open, self.btn_default, self.btn_edit):
            b.setCursor(Qt.PointingHandCursor)
            btns.addWidget(b)
        btns.addStretch(1)
        right.addLayout(btns)
        right.addStretch(1)
        d.addLayout(right, 1)
        self.detail.setVisible(False)
        outer.addWidget(self.detail)

    # -- state from the manager -------------------------------------------------------------
    def update_row(self, *, state: str, android: str, is_default: bool, err: str,
                   pixmap: QPixmap, big_pixmap: QPixmap, facts: dict[str, str],
                   tooltip: str) -> None:
        running = state != "stopped"
        self._running = running
        self._android = android
        self._pm, self._big_pm = pixmap, big_pixmap
        self.lbl_name.setText(self.name + ("  (default)" if is_default else ""))
        self.lbl_name.setProperty("running", running)
        self.lbl_android.setText(android)
        self._set_sub(state, err)
        self.btn_start.setProperty("running", state == "running")
        self.btn_start.setText({"stopped": "Start", "running": "Stop",
                                "stopping": "Stopping"}.get(state, "Start"))
        self.btn_start.setEnabled(state != "stopping")
        self.btn_start.setToolTip("Boot this instance and show its player" if not running
                                  else "Shut this instance down" if state == "running"
                                  else "Shutting down...")
        self.btn_player.setVisible(state == "running")
        self.btn_default.setEnabled(not is_default)
        self.btn_open.setText("Open player" if running else "Start and open")
        self.setToolTip(tooltip)
        for k, v in facts.items():
            self._facts[k].setText(v)
        self.thumb.setPixmap(pixmap)
        self.big_thumb.setPixmap(big_pixmap)
        self._repolish(self.lbl_name, self.btn_start)

    def _set_sub(self, state: str, err: str) -> None:
        bits = []
        if self._compact and self._android:
            bits.append(self._android)
        if state == "running":
            bits.append("Running")
        elif state == "stopping":
            bits.append("Stopping...")
        if err:
            bits.append(err)
        self.lbl_sub.setText(" · ".join(bits))
        self.lbl_sub.setVisible(bool(bits))
        self.lbl_sub.setProperty("muted", not err and state == "stopped")
        self.lbl_sub.setProperty("err", bool(err))
        self.lbl_sub.setProperty("state", "" if err else state)
        self._state, self._err = state, err
        self._repolish(self.lbl_sub)

    def set_compact(self, compact: bool, tiny: bool = False) -> None:
        """Narrow window: the Android label moves under the name; very narrow: the small
        thumbnail goes too (the details panel still shows the big one)."""
        self.thumb.setVisible(not tiny)
        if compact == self._compact:
            return
        self._compact = compact
        self.lbl_android.setVisible(not compact)
        self._set_sub(getattr(self, "_state", "stopped"), getattr(self, "_err", ""))

    def set_alt(self, alt: bool) -> None:
        if self.property("alt") != alt:
            self.setProperty("alt", alt)
            self._repolish(self)

    def set_current(self, cur: bool) -> None:
        if self.property("current") != cur:
            self.setProperty("current", cur)
            self._repolish(self)

    def retint(self, color: str) -> None:
        for b in (self.btn_player, self.btn_settings, self.btn_clone, self.btn_delete):
            retint(b, color)
        retint(self.btn_expand, color)

    def expanded(self) -> bool:
        return self.detail.isVisible()

    def set_expanded(self, on: bool) -> None:
        self.detail.setVisible(on)
        self.btn_expand.setProperty("iconName", "chevron_up" if on else "chevron_down")
        self.btn_expand.setToolTip("Hide details" if on else "Show details")
        if self._icon_color != "":
            retint(self.btn_expand, self._icon_color)
        else:
            self.btn_expand.setIcon(icons.icon(self.btn_expand.property("iconName")))

    def toggle_details(self) -> None:
        self.set_expanded(not self.expanded())

    @staticmethod
    def _repolish(*widgets: QWidget) -> None:
        for w in widgets:
            w.style().unpolish(w)
            w.style().polish(w)

    # -- mouse ------------------------------------------------------------------------------
    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            self.picked.emit(self.name)
        super().mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton:
            self.activated.emit(self.name)
        super().mouseDoubleClickEvent(ev)


class TitleBar(QWidget):
    """Themed title bar of the frameless manager: icon + name, then help, menu, minimize,
    maximize/restore and close. Dragging uses the window system's own move (Aero Snap on
    Windows, X11/Wayland move), so snapping and tiling keep working."""
    helpClicked = Signal()
    menuClicked = Signal()
    minimizeClicked = Signal()
    maximizeClicked = Signal()
    closeClicked = Signal()
    moveFailed = Signal()               # the platform can't do a system move: go native

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("mgrTitle")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(36)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 0, 4, 0)
        h.setSpacing(2)
        from . import brand
        self.icon = QLabel(self)
        pm = brand.app_icon().pixmap(QSize(18, 18))
        self.icon.setPixmap(pm)
        h.addWidget(self.icon)
        h.addSpacing(6)
        self.title = QLabel(title, self)
        h.addWidget(self.title)
        h.addStretch(1)
        self.btns: dict[str, QToolButton] = {}
        for key, tip, sig in (("help", "About OpenStacks", self.helpClicked),
                              ("menu", "Menu", self.menuClicked),
                              ("minimize", "Minimize", self.minimizeClicked),
                              ("maximize", "Maximize", self.maximizeClicked),
                              ("close", "Close", self.closeClicked)):
            b = _tool(key, tip, self, 16)
            b.setFixedSize(40, 30) if key in ("minimize", "maximize", "close") \
                else b.setFixedSize(32, 30)
            b.setObjectName("winClose" if key == "close" else "winBtn")
            b.clicked.connect(sig)
            h.addWidget(b)
            self.btns[key] = b

    def set_maximized(self, on: bool, color: str) -> None:
        b = self.btns["maximize"]
        b.setProperty("iconName", "restore" if on else "maximize")
        b.setToolTip("Restore" if on else "Maximize")
        retint(b, color)

    def retint(self, color: str) -> None:
        for b in self.btns.values():
            retint(b, color)

    system_caption = False              # Windows: HTCAPTION already moves / maximizes

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton and not self.system_caption:
            wh = self.window().windowHandle()
            if wh is None or not wh.startSystemMove():
                self.moveFailed.emit()
        super().mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton and not self.system_caption:
            self.maximizeClicked.emit()
        super().mouseDoubleClickEvent(ev)
