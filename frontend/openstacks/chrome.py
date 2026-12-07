"""Window chrome of the player: a themed title bar and the frameless-window behaviour (NOTES 10ap.5).

PlayerTitleBar: logo, name + subtitle, a back button, then menu, minimize, maximize/close and a
"collapse side panel" toggle. ChromeMixin gives a QMainWindow the frame handling:
  Windows: the real window styles stay (resize, Aero Snap, min/max animations); WM_NCCALCSIZE /
           WM_NCHITTEST (winframe.py) hide the frame. The Android screen is a native child window,
           so a thin margin of the window itself (CHROME_BORDER px) is the resize border: a child
           window would otherwise swallow the hit test at the edge.
  Elsewhere: FramelessWindowHint, moved with startSystemMove() and resized with
           startSystemResize() from a 5 px edge zone.
OST_NATIVE_FRAME=1 keeps the normal frame; a failing startSystemMove() falls back to it.
Full screen shows neither title bar, margins nor side panel (the window handles the latter).
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QEvent, QObject, QPoint, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFontMetrics, QPainter
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QToolButton, QVBoxLayout,
                               QWidget)

from . import icons

CHROME_BORDER = 8                        # px (logical) of the window edge that resizes
EDGE_ZONE, CORNER_ZONE = 10, 16           # frameless resize grab zone: along the side / along each side of a corner
TITLE_H = 40


def _tool(name: str, tip: str, parent: QWidget, size: int = 18) -> QToolButton:
    b = QToolButton(parent)
    b.setIcon(icons.icon(name))
    b.setIconSize(QSize(size, size))
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.NoFocus)
    b.setProperty("iconName", name)
    return b


class PlayerTitleBar(QWidget):
    backClicked = Signal()
    menuClicked = Signal()
    minimizeClicked = Signal()
    maximizeClicked = Signal()
    closeClicked = Signal()
    collapseClicked = Signal()
    moveFailed = Signal()

    system_caption = False               # Windows: HTCAPTION moves / maximizes the window

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("playerTitle")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setFixedHeight(TITLE_H)
        h = QHBoxLayout(self)
        h.setContentsMargins(12, 0, 4, 0)
        h.setSpacing(2)
        from . import brand
        self.logo = QLabel(self)
        self.logo.setPixmap(brand.app_icon().pixmap(QSize(22, 22)))
        h.addWidget(self.logo)
        h.addSpacing(8)
        # name + subtitle: one compact two-line block, centred in the bar. Fonts are set here
        # (not in the stylesheet) so each label's height is its font's line height, no more
        block = QWidget(self)                     # fixed height: spare bar height never opens a gap
        col = QVBoxLayout(block)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(0)
        self.title = QLabel("OpenStacks Player", block)
        self.title.setObjectName("playerTitleName")
        self.subtitle = QLabel("", block)
        self.subtitle.setObjectName("playerTitleSub")
        for lb, px, bold in ((self.title, 13, True), (self.subtitle, 10, False)):
            f = lb.font()
            f.setPixelSize(px)
            f.setBold(bold)
            lb.setFont(f)
            lb.setContentsMargins(0, 0, 0, 0)
            lb.setIndent(0)
            lb.setMargin(0)
            lb.setFixedHeight(QFontMetrics(f).height())
            lb.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
            col.addWidget(lb)
        self._block = block
        block.setFixedHeight(self.title.height())
        h.addWidget(block, 0, Qt.AlignVCenter)
        h.addSpacing(10)
        self.btns: dict[str, QToolButton] = {}
        h.addWidget(self._add("back", "arrow_left", "Back (Android back; from a log view, to the screen)",
                              self.backClicked, 32))
        h.addStretch(1)
        for key, icon, tip, sig, w in (("menu", "menu", "Menu", self.menuClicked, 34),
                                       ("minimize", "minimize", "Minimize", self.minimizeClicked, 40),
                                       ("maximize", "maximize", "Maximize", self.maximizeClicked, 40),
                                       ("close", "close", "Close", self.closeClicked, 40)):
            h.addWidget(self._add(key, icon, tip, sig, w))
        h.addSpacing(4)
        h.addWidget(self._add("collapse", "collapse", "Hide the side panel", self.collapseClicked, 34))
        self.btns["close"].setObjectName("winClose")

    def _add(self, key: str, icon: str, tip: str, sig, w: int) -> QToolButton:
        b = _tool(icon, tip, self, 18)
        b.setFixedSize(w, 32)
        b.clicked.connect(sig)
        self.btns[key] = b
        return b

    def set_titles(self, name: str, subtitle: str = "") -> None:
        self.title.setText(name)
        self.subtitle.setText(subtitle)
        self.subtitle.setVisible(bool(subtitle))
        self._block.setFixedHeight(self.title.height() + (self.subtitle.height() if subtitle else 0))

    def _set_icon(self, key: str, name: str, tip: str) -> None:
        b = self.btns[key]
        b.setProperty("iconName", name)
        b.setIcon(icons.icon(name))
        b.setToolTip(tip)

    def set_maximized(self, on: bool) -> None:
        self._set_icon("maximize", "restore" if on else "maximize", "Restore" if on else "Maximize")

    def set_collapsed(self, collapsed: bool) -> None:
        self._set_icon("collapse", "expand" if collapsed else "collapse",
                       "Show the side panel" if collapsed else "Hide the side panel")

    def retint(self) -> None:
        for b in self.btns.values():
            b.setIcon(icons.icon(b.property("iconName")))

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


class EdgeResize(QObject):
    """Edge and corner resize of a frameless window (everywhere but the Windows native path),
    shared by the manager and the player. The window system does the resizing
    (QWindow.startSystemResize: snapping, X11 and Wayland); this finds the grab zone and shows
    the cursor. An application-wide filter sees presses over any child widget, and a short timer
    follows the pointer for the cursor (mouse-move events only reach widgets that track the
    mouse). EDGE_ZONE logical px along a side (so it scales with the screen's DPI), CORNER_ZONE
    along each side of a corner. A native child window (the player's Android screen) takes its
    own events: the player keeps a reserved margin of CHROME_BORDER around it."""

    def __init__(self, win: QWidget, enabled):
        super().__init__(win)
        self.win = win
        self.enabled = enabled                    # () -> bool: frameless and not maximized
        self._cursor_on = False
        self._tick = QTimer(self)
        self._tick.setInterval(40)
        self._tick.timeout.connect(self._poll)
        QApplication.instance().installEventFilter(self)
        self._tick.start()

    def _active(self) -> bool:
        w = self.win
        return (bool(self.enabled()) and w.isVisible() and not w.isMaximized()
                and not w.isFullScreen() and not w.isMinimized())

    def edges_at(self, gpos) -> "Qt.Edges":
        w = self.win
        p = w.mapFromGlobal(gpos)
        r = w.rect()
        edges = Qt.Edges()
        if not r.contains(p):
            return edges
        e, c = EDGE_ZONE, CORNER_ZONE
        left, right = p.x() < e, p.x() >= r.width() - e
        top, bottom = p.y() < e, p.y() >= r.height() - e
        # corners: the zone reaches CORNER_ZONE along both sides
        if p.x() < c and p.y() < c and (left or top):
            return Qt.LeftEdge | Qt.TopEdge
        if p.x() >= r.width() - c and p.y() < c and (right or top):
            return Qt.RightEdge | Qt.TopEdge
        if p.x() < c and p.y() >= r.height() - c and (left or bottom):
            return Qt.LeftEdge | Qt.BottomEdge
        if p.x() >= r.width() - c and p.y() >= r.height() - c and (right or bottom):
            return Qt.RightEdge | Qt.BottomEdge
        if left:
            edges |= Qt.LeftEdge
        if right:
            edges |= Qt.RightEdge
        if top:
            edges |= Qt.TopEdge
        if bottom:
            edges |= Qt.BottomEdge
        return edges

    @staticmethod
    def shape(edges) -> Qt.CursorShape:
        h = bool(edges & (Qt.LeftEdge | Qt.RightEdge))
        v = bool(edges & (Qt.TopEdge | Qt.BottomEdge))
        if h and v:
            diag = bool(edges & Qt.LeftEdge) == bool(edges & Qt.TopEdge)
            return Qt.SizeFDiagCursor if diag else Qt.SizeBDiagCursor
        return Qt.SizeHorCursor if h else Qt.SizeVerCursor

    def _set_cursor(self, edges) -> None:
        if edges:
            cur = QCursor(self.shape(edges))
            if self._cursor_on:
                QApplication.changeOverrideCursor(cur)
            else:
                QApplication.setOverrideCursor(cur)
                self._cursor_on = True
        elif self._cursor_on:
            QApplication.restoreOverrideCursor()
            self._cursor_on = False

    def _poll(self) -> None:
        if not self._active() or QApplication.mouseButtons() != Qt.NoButton:
            self._set_cursor(Qt.Edges())
            return
        # only while the pointer is over this window and nothing (a popup) is above it
        if QApplication.activePopupWidget() is not None:
            self._set_cursor(Qt.Edges())
            return
        self._set_cursor(self.edges_at(QCursor.pos()))

    def eventFilter(self, obj, ev) -> bool:
        if (ev.type() == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton
                and isinstance(obj, QWidget) and obj.window() is self.win and self._active()):
            edges = self.edges_at(ev.globalPosition().toPoint())
            if edges:
                wh = self.win.windowHandle()
                if wh is not None and wh.startSystemResize(edges):
                    return True
        return False


class ChromeMixin:
    """For a QMainWindow whose menu widget is a PlayerTitleBar."""

    def chrome_setup(self, bar: PlayerTitleBar) -> None:
        self.chrome_bar = bar
        self.chrome_border = CHROME_BORDER
        self._chrome_on = os.environ.get("OST_NATIVE_FRAME", "") != "1"
        # OST_FORCE_FRAMELESS=1: the non-Windows path (frameless + system move / resize) on
        # Windows too, so it can be tested there
        self._chrome_win = (self._chrome_on and sys.platform == "win32"
                            and os.environ.get("OST_FORCE_FRAMELESS", "") != "1")
        self._chrome_dwm = False
        self._want_size = None
        if self._chrome_on and not self._chrome_win:
            self.setWindowFlag(Qt.FramelessWindowHint, True)
        bar.system_caption = self._chrome_win
        bar.moveFailed.connect(self.chrome_go_native)
        bar.minimizeClicked.connect(self.showMinimized)
        bar.maximizeClicked.connect(self.chrome_toggle_maximize)
        bar.closeClicked.connect(self.close)
        self._edge_resize = EdgeResize(self, lambda: self._chrome_on and not self._chrome_win)
        self.chrome_apply()

    # -- state ---------------------------------------------------------------------------
    def chrome_toggle_maximize(self) -> None:
        self.showNormal() if self.isMaximized() else self.showMaximized()

    def chrome_go_native(self) -> None:
        if not self._chrome_on:
            return
        self._chrome_on = False
        geo = self.geometry()
        self.setWindowFlag(Qt.FramelessWindowHint, False)
        self.show()
        self.setGeometry(geo)
        self.chrome_apply()

    def chrome_apply(self) -> None:
        full = self.isFullScreen()
        self.chrome_bar.setVisible(self._chrome_on and not full)
        edge = self._chrome_on and not full and not self.isMaximized()
        m = self.chrome_border if edge else 0       # reserved: a native child takes the events at the edge
        self.setContentsMargins(m, 0, m, m)
        self.chrome_bar.set_maximized(self.isMaximized())
        self.update()

    def chrome_paint(self) -> None:
        """The margin around the content: the window's border colour."""
        if not self._chrome_on or self.isFullScreen() or self.isMaximized():
            return
        from . import theme
        t = theme.tokens()
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(t["panel"]))
        if not self._chrome_win:                    # 1 px outline: the window is frameless
            p.setPen(QColor(t["border"]))
            p.drawRect(self.rect().adjusted(0, 0, -1, -1))
        p.end()

    def chrome_native(self, addr: int):
        """winframe handling for nativeEvent (Windows); None = not ours."""
        if not self._chrome_win or not self._chrome_on:
            return None
        from . import winframe
        return winframe.handle(self, addr, self.chrome_bar, resizable=True)

    def chrome_shown(self) -> None:
        """First show on Windows: re-run NCCALCSIZE, DWM shadow / rounded corners, and ask for
        the size again (the window was created for client + frame)."""
        if not self._chrome_win or not self._chrome_on or self._chrome_dwm:
            return
        self._chrome_dwm = True
        from . import brand, theme, winframe
        hwnd = int(self.winId())
        want = self._want_size or self.size()
        winframe.refresh_frame(hwnd)
        c = QColor(theme.tokens()["border"])
        winframe.apply_dwm(hwnd, brand.is_dark(), (c.red(), c.green(), c.blue()))
        if not self.isMaximized():
            QTimer.singleShot(0, lambda: self.resize(want))

    def chrome_before_show(self) -> None:
        """Call from setVisible(True): remember the size the caller asked for, before the
        native window is created for client + frame."""
        if self._want_size is None:
            self._want_size = self.size()

    def chrome_recolor(self) -> None:
        if self._chrome_win and self._chrome_dwm:
            from . import brand, theme, winframe
            c = QColor(theme.tokens()["border"])
            winframe.apply_dwm(int(self.winId()), brand.is_dark(), (c.red(), c.green(), c.blue()))
        self.chrome_bar.retint()
