"""One theme for the whole app: colour tokens, the application stylesheet and palette, and the
frame of every dialog (NOTES 10ap.3).

All colours live in TOKENS (a dark navy and a light set); stylesheet() turns them into the one
application stylesheet (manager rules scoped by object name, dialog rules scoped to QDialog),
palette() into the palette dialogs use. Nothing else hard-codes a colour. The player window
and its Android display are not QDialogs and match none of the rules, so they keep the normal
look.

Dialogs: the Framer (an application event filter) gives every top-level QDialog (our own,
QMessageBox, QInputDialog, our ProgressDialog, the player's and the controls editor's) a themed
title bar (title + close). QFileDialog and the OS colour/font pickers stay native (they are
the platform's own, and they look right on both themes). On Windows the dialog keeps its real
window styles and the frame is hidden through a native event filter (winframe.py: DWM shadow,
rounded corners, system menu); elsewhere it is frameless and moved by the window system.
OST_NATIVE_FRAME=1 leaves dialogs with the normal frame (they are still themed inside).
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel,
                               QProgressBar, QPushButton, QToolButton, QVBoxLayout, QWidget)

from . import icons

# -- the colour block ---------------------------------------------------------------------
TOKENS = {
    "dark": dict(
        bg="#1c1d38", panel="#24264a", row="#25274b", row_alt="#2c2e57", row_hover="#363968",
        row_current="#3a3e78", border="#40437a", text="#e8e9f7", muted="#9a9dc8",
        accent="#3b82f6", accent_hover="#5a96f8", on_accent="#ffffff",
        danger="#f0626b", ok="#3ddc97", warn="#f5a524", field="#15162d",
        icon="#c9cbe8", icon_hover="#ffffff", tile_hover="#44488a",
        dlg="#252750", dlg_title="#2f3262", display_bg="#13142b",
    ),
    "light": dict(
        bg="#f1f2fa", panel="#e6e8f6", row="#ffffff", row_alt="#f5f6fd", row_hover="#e4e8fb",
        row_current="#d8def8", border="#c7cbe6", text="#1d1e33", muted="#666a8c",
        accent="#2563eb", accent_hover="#3b78f0", on_accent="#ffffff",
        danger="#d93f4a", ok="#1a9f64", warn="#c77f0a", field="#ffffff",
        icon="#4a4e73", icon_hover="#111224", tile_hover="#cdd3f3",
        dlg="#f8f9fe", dlg_title="#e3e6f6", display_bg="#dadeef",
    ),
}


def arrow_url(color: str, name: str = "chevron_down") -> str:
    """Path of a PNG of one of our icons in `color` (QSS images need a file); cached in the
    temp dir, rendered from icons.py so arrows match the other icons."""
    import tempfile
    from pathlib import Path
    d = Path(tempfile.gettempdir()) / "openstacks-ui"
    f = d / f"{name}-{color.lstrip('#')}.png"
    if not f.exists():
        d.mkdir(parents=True, exist_ok=True)
        pm = icons.icon(name, color).pixmap(QSize(24, 24))
        if not pm.save(str(f), "PNG"):
            return ""
    return f.as_posix()


def manager_sheet(t: dict) -> str:
    """The manager window's rules (all scoped by object name)."""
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
#mgrRoot QCheckBox::indicator:checked {{ background: {t['accent']}; border-color: {t['accent']};
    image: url({arrow_url(t['on_accent'], 'check')}); }}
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

#mgrRoot QPushButton {{ font-size: 12px; }}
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

#mgrRoot QToolButton {{ background: transparent; border: none; border-radius: 4px; padding: 4px; }}
#mgrRoot QToolButton:hover {{ background: {t['tile_hover']}; }}
#mgrRoot QToolButton:disabled {{ background: transparent; }}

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

#mgrRoot QScrollArea {{ border: none; background: {t['bg']}; }}
#mgrRoot QScrollBar:vertical {{ background: {t['bg']}; width: 10px; margin: 0; }}
#mgrRoot QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 4px; min-height: 30px; }}
#mgrRoot QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
#mgrRoot QScrollBar::add-line:vertical, #mgrRoot QScrollBar::sub-line:vertical {{ height: 0; }}
#mgrRoot QScrollBar::add-page:vertical, #mgrRoot QScrollBar::sub-page:vertical {{ background: none; }}
"""


def statusbar_stylesheet(t: dict) -> str:
    """The status bar is a QMainWindow child outside the central widget: styled separately,
    from the same tokens, to read as one piece with the bottom bar above it."""
    return (f"QStatusBar {{ background: {t['panel']}; color: {t['muted']}; border: none; }}"
            f" QStatusBar::item {{ border: none; }}")




def dialog_sheet(t: dict) -> str:
    """Rules for every QDialog (and what it contains)."""
    dd = lambda n: arrow_url(t['icon'], n)           # noqa: E731
    return f"""
QDialog {{ background: {t['dlg']}; color: {t['text']}; }}
QDialog[outline="true"] {{ border: 1px solid {t['border']}; }}
QDialog QLabel {{ color: {t['text']}; background: transparent; }}
QDialog QLabel:disabled {{ color: {t['muted']}; }}
QDialog QLabel[muted="true"] {{ color: {t['muted']}; }}
QDialog QLabel[heading="true"] {{ font-weight: bold; color: {t['text']}; padding-top: 6px; }}
QDialog QLabel a {{ color: {t['accent_hover']}; }}
QDialog QCheckBox, QDialog QRadioButton {{ color: {t['text']}; spacing: 8px; background: transparent; }}
QDialog QCheckBox:disabled, QDialog QRadioButton:disabled {{ color: {t['muted']}; }}
QDialog QCheckBox::indicator {{ width: 14px; height: 14px; border: 1px solid {t['muted']};
    border-radius: 2px; background: transparent; }}
QDialog QCheckBox::indicator:checked {{ background: {t['accent']}; border-color: {t['accent']};
    image: url({arrow_url(t['on_accent'], 'check')}); }}
QDialog QRadioButton::indicator {{ width: 14px; height: 14px; border: 1px solid {t['muted']};
    border-radius: 8px; background: transparent; }}
QDialog QRadioButton::indicator:checked {{ border: 5px solid {t['accent']}; border-radius: 8px;
    background: {t['on_accent']}; width: 6px; height: 6px; }}
QDialog QCheckBox::indicator:hover, QDialog QRadioButton::indicator:hover {{ border-color: {t['text']}; }}
QDialog QLineEdit, QDialog QSpinBox, QDialog QDoubleSpinBox, QDialog QPlainTextEdit,
QDialog QTextEdit {{ background: {t['field']}; color: {t['text']}; border: 1px solid {t['border']};
    border-radius: 3px; padding: 4px 6px; selection-background-color: {t['accent']};
    selection-color: {t['on_accent']}; }}
QDialog QLineEdit:focus, QDialog QSpinBox:focus, QDialog QPlainTextEdit:focus {{ border-color: {t['accent']}; }}
QDialog QLineEdit:disabled, QDialog QSpinBox:disabled {{ color: {t['muted']}; }}
QDialog QSpinBox {{ padding-right: 20px; }}
QDialog QSpinBox::up-button, QDialog QSpinBox::down-button {{ width: 18px; border: none;
    background: transparent; subcontrol-origin: border; }}
QDialog QSpinBox::up-button {{ subcontrol-position: top right; }}
QDialog QSpinBox::down-button {{ subcontrol-position: bottom right; }}
QDialog QSpinBox::up-arrow {{ image: url({dd('chevron_up')}); width: 10px; height: 10px; }}
QDialog QSpinBox::down-arrow {{ image: url({dd('chevron_down')}); width: 10px; height: 10px; }}
QDialog QComboBox {{ background: {t['field']}; color: {t['text']}; border: 1px solid {t['border']};
    border-radius: 3px; padding: 4px 30px 4px 8px; min-height: 18px; }}
QDialog QComboBox:hover {{ border-color: {t['muted']}; }}
QDialog QComboBox:on, QDialog QComboBox:focus {{ border-color: {t['accent']}; }}
QDialog QComboBox:disabled {{ color: {t['muted']}; }}
QDialog QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: center right;
    width: 26px; border: none; background: transparent; }}
QDialog QComboBox::down-arrow {{ image: url({dd('chevron_down')}); width: 16px; height: 16px; }}
QDialog QComboBox QAbstractItemView {{ background: {t['field']}; color: {t['text']};
    selection-background-color: {t['accent']}; selection-color: {t['on_accent']};
    border: 1px solid {t['border']}; outline: 0; padding: 2px; }}
QDialog QComboBox QAbstractItemView::item {{ min-height: 24px; padding: 2px 6px; }}
QDialog QPushButton {{ background: transparent; color: {t['text']}; border: 1px solid {t['muted']};
    border-radius: 3px; padding: 6px 16px; min-width: 64px; }}
QDialog QPushButton:hover {{ border-color: {t['text']}; background: {t['row_hover']}; }}
QDialog QPushButton:disabled {{ color: {t['muted']}; border-color: {t['border']}; background: transparent; }}
QDialog QPushButton:default, QDialog QPushButton[primary="true"] {{ background: {t['accent']};
    color: {t['on_accent']}; border: 1px solid {t['accent']}; font-weight: bold; }}
QDialog QPushButton:default:hover, QDialog QPushButton[primary="true"]:hover {{
    background: {t['accent_hover']}; border-color: {t['accent_hover']}; }}
QDialog QPushButton[flat="true"], QDialog QPushButton[link="true"] {{ border: none; background: transparent;
    color: {t['accent_hover']}; padding: 4px 2px; text-align: left; font-weight: normal; }}
QDialog QPushButton[link="true"]:hover {{ color: {t['text']}; background: transparent; }}
QDialog QGroupBox {{ border: 1px solid {t['border']}; border-radius: 4px; margin-top: 14px; padding: 12px 8px 8px 8px; }}
QDialog QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; color: {t['muted']}; }}
QDialog QScrollArea {{ border: none; background: transparent; }}
QDialog QScrollArea > QWidget > QWidget {{ background: transparent; }}
QDialog QScrollBar:vertical {{ background: {t['field']}; width: 10px; margin: 0; border-radius: 5px; }}
QDialog QScrollBar::handle:vertical {{ background: {t['border']}; border-radius: 4px; min-height: 30px; }}
QDialog QScrollBar::handle:vertical:hover {{ background: {t['muted']}; }}
QDialog QScrollBar::add-line:vertical, QDialog QScrollBar::sub-line:vertical {{ height: 0; }}
QDialog QScrollBar::add-page:vertical, QDialog QScrollBar::sub-page:vertical {{ background: none; }}
QDialog QProgressBar {{ background: {t['field']}; border: 1px solid {t['border']}; border-radius: 3px;
    text-align: center; color: {t['text']}; min-height: 16px; }}
QDialog QProgressBar::chunk {{ background: {t['accent']}; border-radius: 2px; }}
QFrame#dlgSep {{ background: {t['border']}; border: none; max-height: 1px; min-height: 1px; }}
#dlgTitle {{ background: {t['dlg_title']}; border: none; }}
#dlgTitle QLabel {{ font-weight: bold; color: {t['text']}; background: transparent; }}
#dlgTitle QToolButton {{ background: transparent; border: none; border-radius: 0; padding: 0; }}
#dlgTitle QToolButton:hover {{ background: {t['danger']}; }}
"""


def player_sheet(t: dict) -> str:
    """Rules for the player window (#playerWin) and its title bar / side panel. The Android
    display is a native child window and a plain widget: nothing here matches it."""
    close = arrow_url(t['icon'], 'close')
    return f"""
#playerWin {{ background: {t['bg']}; color: {t['text']}; }}
#playerWin QStatusBar {{ background: {t['panel']}; color: {t['muted']}; border: none;
    border-top: 1px solid {t['border']}; }}
#playerWin QStatusBar::item {{ border: none; }}
#playerWin QTabWidget::pane {{ border: none; background: {t['bg']}; }}
#playerWin QTabBar {{ background: {t['panel']}; }}
#playerWin QTabBar::tab {{ background: transparent; color: {t['muted']}; padding: 7px 16px;
    border: none; border-bottom: 2px solid transparent; }}
#playerWin QTabBar::tab:selected {{ color: {t['text']}; border-bottom: 2px solid {t['accent']}; }}
#playerWin QTabBar::tab:hover {{ color: {t['text']}; }}
#playerWin QTabBar::close-button {{ image: url({close}); subcontrol-position: right; margin: 2px; }}
#playerWin QTabBar::close-button:hover {{ background: {t['danger']}; border-radius: 3px; }}
#playerTitle {{ background: {t['panel']}; border: none; border-bottom: 1px solid {t['border']}; }}
#playerTitle QLabel {{ background: transparent; color: {t['text']}; }}
#playerTitleSub {{ color: {t['muted']}; padding: 0; margin: 0; }}
#playerTitleName {{ padding: 0; margin: 0; }}
#playerTitle QToolButton {{ background: transparent; border: none; border-radius: 0; padding: 0; }}
#playerTitle QToolButton:hover {{ background: {t['tile_hover']}; }}
#playerTitle QToolButton#winClose:hover {{ background: {t['danger']}; }}
#sideRail {{ background: {t['panel']}; border-left: 1px solid {t['border']}; }}
#sideRail QToolButton {{ background: transparent; border: none; border-radius: 8px; padding: 0; }}
#sideRail QToolButton:hover {{ background: {t['tile_hover']}; }}
#sideRail QToolButton:pressed {{ background: {t['row_current']}; }}
#sideRailScroll, #sideRailScroll > QWidget > QWidget {{ background: transparent; border: none; }}
#sideRail QFrame#railSep {{ background: {t['border']}; border: none; max-height: 1px; min-height: 1px; }}
"""


def stylesheet(t: dict) -> str:
    """The application stylesheet: manager rules + dialog rules + player rules."""
    return manager_sheet(t) + dialog_sheet(t) + player_sheet(t)


def palette(t: dict) -> QPalette:
    """The palette dialogs use, so everything not named in the sheet (item views, text edits,
    menus, tooltips) follows the theme as well."""
    p = QPalette()
    for role, c in ((QPalette.Window, t["dlg"]), (QPalette.WindowText, t["text"]),
                    (QPalette.Base, t["field"]), (QPalette.AlternateBase, t["row_alt"]),
                    (QPalette.Text, t["text"]), (QPalette.Button, t["panel"]),
                    (QPalette.ButtonText, t["text"]), (QPalette.Highlight, t["accent"]),
                    (QPalette.HighlightedText, t["on_accent"]), (QPalette.Link, t["accent_hover"]),
                    (QPalette.ToolTipBase, t["panel"]), (QPalette.ToolTipText, t["text"]),
                    (QPalette.PlaceholderText, t["muted"]), (QPalette.BrightText, t["danger"])):
        p.setColor(role, QColor(c))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, QColor(t["muted"]))
    return p


def tokens() -> dict:
    from . import brand
    return TOKENS["dark" if brand.is_dark() else "light"]


# -- dialog frame -----------------------------------------------------------------------------

TITLE_H = 36
_SKIP = (QFileDialog,)          # the platform's own pickers stay native


def keep_on_screen(d: QWidget) -> None:
    """Move a window so it lies inside the available geometry of its screen."""
    scr = d.screen()
    if scr is None:
        return
    a = scr.availableGeometry()
    g = d.frameGeometry()
    x = min(max(g.x(), a.left()), max(a.left(), a.right() - g.width() + 1))
    y = min(max(g.y(), a.top()), max(a.top(), a.bottom() - g.height() + 1))
    if (x, y) != (g.x(), g.y()):
        d.move(x, y)


def center_on_parent(d: QWidget) -> None:
    """Centre on the parent window (when it is shown), then keep it on the screen."""
    p = d.parentWidget()
    if p is not None and p.isVisible():
        d.move(p.frameGeometry().center() - QPoint(d.width() // 2, d.height() // 2))
    keep_on_screen(d)


class DialogTitleBar(QWidget):
    """Title text + close button, laid over the top of a dialog (a child, not in its layout)."""

    def __init__(self, dialog: QDialog, system_move: bool):
        super().__init__(dialog)
        self.setObjectName("dlgTitle")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(TITLE_H)
        self._move = system_move            # Windows moves it by HTCAPTION instead
        h = QHBoxLayout(self)
        h.setContentsMargins(16, 0, 0, 0)
        h.setSpacing(0)
        self.label = QLabel(dialog.windowTitle(), self)
        h.addWidget(self.label, 1)
        self.close_btn = QToolButton(self)
        self.close_btn.setIcon(icons.icon("close", tokens()["icon"]))
        self.close_btn.setIconSize(QSize(16, 16))
        self.close_btn.setFixedSize(46, TITLE_H)
        self.close_btn.setToolTip("Close")
        self.close_btn.setFocusPolicy(Qt.NoFocus)
        self.close_btn.clicked.connect(dialog.close)
        h.addWidget(self.close_btn)

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.LeftButton and self._move:
            wh = self.window().windowHandle()
            if wh is not None:
                wh.startSystemMove()
        super().mousePressEvent(ev)


class Framer(QObject):
    """Application event filter: themes and frames top-level dialogs as they are first shown."""

    def __init__(self, app: QApplication):
        super().__init__(app)
        self.dialogs: dict[int, QDialog] = {}       # id -> dialog (weak by cleanup on destroy)
        self.native = os.environ.get("OST_NATIVE_FRAME", "") == "1"
        self.win = sys.platform == "win32" and not self.native
        self.hwnds: dict[int, QDialog] = {}
        import weakref
        self.windows = weakref.WeakSet()            # themed non-dialog windows (the player)
        self._nf = None
        if self.win:
            from . import winframe
            self._nf = winframe.DialogNativeFilter(self)
            app.installNativeEventFilter(self._nf)

    def eligible(self, d: QDialog) -> bool:
        return (d.isWindow() and not isinstance(d, _SKIP)
                and (d.windowFlags() & Qt.WindowType_Mask) == Qt.Dialog
                and not d.property("nativeFrame"))

    def eventFilter(self, obj, ev) -> bool:
        t = ev.type()
        if t == QEvent.Polish and isinstance(obj, QDialog):
            if id(obj) not in self.dialogs and self.eligible(obj):
                self.frame(obj)
        elif t == QEvent.Resize and isinstance(obj, QDialog) and id(obj) in self.dialogs:
            tb = getattr(obj, "_title_bar", None)
            if tb is not None:
                tb.setGeometry(0, 0, obj.width(), TITLE_H)
        elif t == QEvent.WindowTitleChange and isinstance(obj, QDialog) and id(obj) in self.dialogs:
            tb = getattr(obj, "_title_bar", None)
            if tb is not None:
                tb.label.setText(obj.windowTitle())
        elif t == QEvent.Show and isinstance(obj, QDialog) and id(obj) in self.dialogs:
            self.on_show(obj)
        elif t == QEvent.Destroy and id(obj) in self.dialogs:
            self.dialogs.pop(id(obj), None)
        return False

    def frame(self, d: QDialog) -> None:
        self.dialogs[id(d)] = d
        d.setPalette(palette(tokens()))
        d.destroyed.connect(lambda _=None, k=id(d): self.dialogs.pop(k, None))
        if self.native:
            return
        d.setProperty("framed", True)
        if not self.win:
            d.setWindowFlag(Qt.FramelessWindowHint, True)
            d.setProperty("outline", True)
        tb = DialogTitleBar(d, system_move=not self.win)
        d._title_bar = tb
        m = d.contentsMargins()
        d.setContentsMargins(m.left(), m.top() + TITLE_H, m.right(), m.bottom())
        tb.setGeometry(0, 0, d.width(), TITLE_H)
        tb.raise_()

    @staticmethod
    def fit_buttons(d: QDialog) -> None:
        """QDialogButtonBox (QMessageBox) sizes its buttons before our padding / bold default
        apply, which clipped labels such as "Keep running": give every button at least the
        width its own text needs under the stylesheet, and the dialog room for them."""
        grew = False
        for b in d.findChildren(QPushButton):
            if b.isHidden():
                continue
            # the stylesheet's bold (default/primary) and 16px side padding are not in
            # sizeHint(): measure the label in the font it is drawn with
            f = QFont(b.font())
            if b.isDefault() or b.property("primary"):
                f.setBold(True)
            need = max(b.sizeHint().width(),
                       QFontMetrics(f).horizontalAdvance(b.text().replace("&", "")) + 2 * 16 + 6)
            if b.minimumWidth() < need:
                b.setMinimumWidth(need)
                grew = True
        lay = d.layout()
        if grew and lay is not None:
            lay.invalidate()
            lay.activate()
            need_w = d.minimumSizeHint().width()
            if d.width() < need_w and d.minimumWidth() < need_w:
                d.resize(need_w, d.height())

    def on_show(self, d: QDialog) -> None:
        self.fit_buttons(d)
        QTimer.singleShot(0, lambda: self.fit_buttons(d))
        tb = getattr(d, "_title_bar", None)
        if tb is not None:
            tb.setGeometry(0, 0, d.width(), TITLE_H)
            tb.raise_()
        if self.win and tb is not None and not d.property("_fresh_framed"):
            from . import winframe
            d.setProperty("_fresh_framed", True)
            hwnd = int(d.winId())
            self.hwnds[hwnd] = d
            want = d.size()
            winframe.refresh_frame(hwnd)
            c = QColor(tokens()["border"])
            from . import brand
            winframe.apply_dwm(hwnd, brand.is_dark(), (c.red(), c.green(), c.blue()))

            def fix() -> None:                 # created for client + frame: ask for the size again
                h = max(want.height(), d.minimumSizeHint().height())
                lay = d.layout()
                if lay is not None and lay.hasHeightForWidth():     # wrapped text needs height
                    h = max(h, lay.totalHeightForWidth(want.width()) + d.contentsMargins().top())
                d.resize(want.width(), h)
                center_on_parent(d)
            QTimer.singleShot(0, fix)

    def refresh(self) -> None:
        """Theme (dark/light) changed: repaint the open dialogs in the new colours."""
        for w in list(self.windows):
            try:
                w.apply_theme()
            except RuntimeError:
                self.windows.discard(w)
        pal = palette(tokens())
        for d in list(self.dialogs.values()):
            try:
                d.setPalette(pal)
                tb = getattr(d, "_title_bar", None)
                if tb is not None:
                    tb.close_btn.setIcon(icons.icon("close", tokens()["icon"]))
            except RuntimeError:
                self.dialogs.pop(id(d), None)


_framer: Framer | None = None


def install(app: QApplication) -> None:
    """Set the application stylesheet and start framing dialogs (idempotent)."""
    global _framer
    app.setStyleSheet(stylesheet(tokens()))
    if _framer is None:
        _framer = Framer(app)
        app.installEventFilter(_framer)
    else:
        _framer.refresh()


def register_window(w) -> None:
    """A window with apply_theme(): called again whenever the theme changes."""
    if _framer is not None:
        _framer.windows.add(w)


def refresh(app: QApplication | None = None) -> None:
    """Call after a light/dark switch."""
    app = app or QApplication.instance()
    if app is not None:
        install(app)


class ProgressDialog(QDialog):
    """The few QProgressDialog calls the app uses (label, value, Cancel button, canceled signal),
    as a QDialog with a layout so the themed title bar fits (QProgressDialog lays its children
    out by hand). max == 0 shows the busy indicator."""
    canceled = Signal()

    def __init__(self, text: str, cancel_text: str, minimum: int, maximum: int, parent=None):
        super().__init__(parent)
        self._closing = False
        self.setMinimumWidth(380)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 18, 22, 18)
        lay.setSpacing(12)
        self.label = QLabel(text, self)
        self.label.setWordWrap(True)
        lay.addWidget(self.label)
        self.bar = QProgressBar(self)
        self.bar.setRange(minimum, maximum)
        self.bar.setValue(minimum)
        lay.addWidget(self.bar)
        self.btn = QPushButton(cancel_text, self)
        self.btn.setAutoDefault(False)
        self.btn.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self.btn)
        lay.addLayout(row)
        self.btn.setVisible(bool(cancel_text))

    def setLabelText(self, text: str) -> None:
        self.label.setText(text)

    def setValue(self, v: int) -> None:
        self.bar.setValue(v)

    def setCancelButton(self, btn) -> None:        # only None is used: no Cancel button
        self.btn.setVisible(btn is not None)

    def setMinimumDuration(self, ms: int) -> None:  # shown at once
        pass

    def setAutoClose(self, on: bool) -> None:
        pass

    def setAutoReset(self, on: bool) -> None:
        pass

    def close(self) -> bool:                       # closed by the program: not a cancel
        self._closing = True
        return super().close()

    def reject(self) -> None:
        if not self._closing:
            self.canceled.emit()
            return                                 # like QProgressDialog: the caller ends it
        super().reject()
