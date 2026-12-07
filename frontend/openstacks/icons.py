"""Line icons for the player's side panel and the manager, drawn with QPainter (no image files).

One set (NOTES 10ap.5): a 24 x 24 grid with a 2 px safe margin (artwork inside 3..21), a 1.5 px
stroke with round caps and joins, outline metaphors only (a filled shape appears just as a small
status dot). Rendered at 1x / 2x / 3x so it stays crisp at any DPI, in the theme's icon colour:
Normal = icon colour, Active (hover) = brighter, Disabled = faded. Names in ACCENT are the
"on" states (microphone on, camera on...), drawn in the accent colour so they read as active.
`python -m openstacks.icons contact.png` writes a contact sheet of every icon (both themes, 1x/2x).
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

STROKE = 1.5
P = QPointF

# icons whose artwork says "on": painted in the accent colour
ACCENT = {"mic", "mic_live", "cam", "cam_live"}

NAMES = [
    # player side panel
    "fullscreen", "volume", "volume_muted", "mic_off", "mic", "mic_live", "cam_off", "cam",
    "cam_live", "keymap", "multitouch", "rotate", "screenshot", "install_apk", "files", "import",
    "root", "pop_screen", "input", "gear", "back", "home", "recents",
    # window chrome and manager
    "menu", "help", "minimize", "maximize", "restore", "close", "collapse", "expand", "clone",
    "trash", "chevron_down", "chevron_up", "search", "info", "plus", "monitor", "check", "logs",
    "more", "arrow_left",
]


def _poly(p: QPainter, pts, closed: bool = False) -> None:
    pts = [P(*q) for q in pts]
    if closed:
        p.drawPolygon(pts)
    else:
        p.drawPolyline(pts)


def _arc(path: QPainterPath, cx: float, cy: float, r: float, start: float, span: float,
         move: bool = True) -> None:
    """Arc around (cx, cy); angles in degrees, counter-clockwise from 3 o'clock (Qt's way)."""
    rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
    if move:
        path.arcMoveTo(rect, start)
    path.arcTo(rect, start, span)


def _head(p: QPainter, tip, angle_deg: float, size: float = 3.6) -> None:
    """Open arrow head at `tip` pointing along angle_deg (screen coordinates, y down)."""
    a = math.radians(angle_deg)
    for side in (-1, 1):
        b = a + math.pi + side * math.radians(40)
        p.drawLine(P(*tip), P(tip[0] + size * math.cos(b), tip[1] + size * math.sin(b)))


def _arc_arrow(p: QPainter, cx: float, cy: float, r: float, start: float, span: float) -> None:
    """An arc (Qt angles, counter-clockwise) with an arrow head at its far end."""
    path = QPainterPath()
    _arc(path, cx, cy, r, start, span)
    p.drawPath(path)
    th = math.radians(start + span)
    tip = (cx + r * math.cos(th), cy - r * math.sin(th))
    _head(p, tip, math.degrees(math.atan2(-math.cos(th), -math.sin(th))), 3.4)


def _speaker(p: QPainter) -> None:
    _poly(p, [(4, 9.5), (7.5, 9.5), (12.5, 5.5), (12.5, 18.5), (7.5, 14.5), (4, 14.5)], True)


def _slash(p: QPainter) -> None:
    p.drawLine(P(4.5, 4.5), P(19.5, 19.5))


def _dot(p: QPainter, x: float, y: float, color: QColor, r: float = 2.6) -> None:
    p.save()
    p.setPen(Qt.NoPen)
    p.setBrush(color)
    p.drawEllipse(QRectF(x - r, y - r, 2 * r, 2 * r))
    p.restore()


RED = QColor(235, 70, 70)


def _draw(name: str, p: QPainter) -> None:
    if name == "fullscreen":                # four corner brackets
        for sx, sy in ((1, 1), (-1, 1), (-1, -1), (1, -1)):
            cx, cy = (4 if sx > 0 else 20), (4 if sy > 0 else 20)
            _poly(p, [(cx, cy + sy * 5), (cx, cy), (cx + sx * 5, cy)])
    elif name in ("volume", "volume_muted"):
        _speaker(p)
        if name == "volume":
            path = QPainterPath()
            _arc(path, 12.5, 12, 4.2, -48, 96)
            _arc(path, 12.5, 12, 8, -48, 96)
            p.drawPath(path)
        else:
            p.drawLine(P(15.5, 9.5), P(20.5, 14.5))
            p.drawLine(P(20.5, 9.5), P(15.5, 14.5))
    elif name in ("mic", "mic_off", "mic_live"):
        p.drawRoundedRect(QRectF(9, 3.5, 6, 11, ), 3, 3)
        path = QPainterPath()
        _arc(path, 12, 11, 6.5, 180, 180)             # the U under the capsule
        p.drawPath(path)
        p.drawLine(P(12, 17.5), P(12, 20.5))
        p.drawLine(P(9, 20.5), P(15, 20.5))
        if name == "mic_off":
            _slash(p)
        elif name == "mic_live":
            _dot(p, 19, 5.5, RED)
    elif name in ("cam", "cam_off", "cam_live"):
        p.drawRoundedRect(QRectF(3.5, 7, 17, 12.5), 2.5, 2.5)
        _poly(p, [(8, 7), (9.3, 4.5), (14.7, 4.5), (16, 7)])
        p.drawEllipse(QRectF(8.7, 10.2, 6.6, 6.6))
        if name == "cam_off":
            _slash(p)
        elif name == "cam_live":
            _dot(p, 19, 5.5, RED)
    elif name == "keymap":                  # game controls: a gamepad
        path = QPainterPath()
        path.moveTo(7.5, 7)
        path.lineTo(16.5, 7)
        path.cubicTo(20.5, 7, 21.5, 11, 21, 14.5)
        path.cubicTo(20.6, 17.5, 19.2, 18.5, 17.6, 17.4)
        path.lineTo(15.5, 15.2)
        path.lineTo(8.5, 15.2)
        path.lineTo(6.4, 17.4)
        path.cubicTo(4.8, 18.5, 3.4, 17.5, 3, 14.5)
        path.cubicTo(2.5, 11, 3.5, 7, 7.5, 7)
        p.drawPath(path)
        p.drawLine(P(7.5, 9.6), P(7.5, 13.4))
        p.drawLine(P(5.6, 11.5), P(9.4, 11.5))
        p.drawEllipse(QRectF(14.2, 9.4, 1.8, 1.8))
        p.drawEllipse(QRectF(16.8, 11.8, 1.8, 1.8))
    elif name == "multitouch":              # pinch: two arrows spreading from a touch point
        p.drawEllipse(QRectF(9.8, 9.8, 4.4, 4.4))
        p.drawLine(P(9.4, 14.6), P(5, 19))
        _head(p, (5, 19), 135, 4)
        p.drawLine(P(14.6, 9.4), P(19, 5))
        _head(p, (19, 5), -45, 4)
    elif name == "rotate":                  # a portrait screen between two turning arrows
        p.drawRoundedRect(QRectF(9.6, 7.6, 4.8, 8.8), 1.1, 1.1)
        _arc_arrow(p, 12, 12, 8.6, 18, 75)
        _arc_arrow(p, 12, 12, 8.6, 198, 75)
    elif name == "screenshot":              # a dashed selection around a lens
        pen = QPen(p.pen())
        pen.setDashPattern([2.4, 2.2])
        p.setPen(pen)
        p.drawRoundedRect(QRectF(3.5, 5, 17, 14), 2, 2)
        pen.setStyle(Qt.SolidLine)
        p.setPen(pen)
        p.drawEllipse(QRectF(9, 9.5, 6, 6))
    elif name == "install_apk":             # a tray receiving a download arrow
        _poly(p, [(4, 14), (4, 19.5), (20, 19.5), (20, 14)])
        p.drawLine(P(12, 4), P(12, 15))
        _poly(p, [(7.8, 11), (12, 15.2), (16.2, 11)])
    elif name == "files":                   # a folder with transfer arrows
        _poly(p, [(3.5, 18.5), (3.5, 6), (9.2, 6), (11.2, 8.2), (20.5, 8.2), (20.5, 18.5)], True)
        p.drawLine(P(9, 16), P(9, 11.6))
        _poly(p, [(7.2, 13.2), (9, 11.4), (10.8, 13.2)])
        p.drawLine(P(15, 11.6), P(15, 16))
        _poly(p, [(13.2, 14.4), (15, 16.2), (16.8, 14.4)])
    elif name == "import":                  # a picture (gallery)
        p.drawRoundedRect(QRectF(3.5, 4.5, 17, 15), 2, 2)
        _poly(p, [(3.5, 16.5), (8.5, 11.5), (12.5, 15.2), (15.5, 12.5), (20.5, 17)])
        p.drawEllipse(QRectF(14.2, 7.4, 3, 3))
    elif name == "root":                    # a shield with a hash
        path = QPainterPath()
        path.moveTo(12, 3.5)
        path.lineTo(19.2, 6.4)
        path.lineTo(19.2, 11.8)
        path.cubicTo(19.2, 16.4, 15.8, 19.6, 12, 20.8)
        path.cubicTo(8.2, 19.6, 4.8, 16.4, 4.8, 11.8)
        path.lineTo(4.8, 6.4)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(P(10.4, 8.8), P(9.6, 15))
        p.drawLine(P(14.4, 8.8), P(13.6, 15))
        p.drawLine(P(8.6, 11), P(15.6, 11))
        p.drawLine(P(8.3, 13.4), P(15.3, 13.4))
    elif name == "pop_screen":              # a window with an arrow leaving it
        _poly(p, [(11, 6.5), (4.5, 6.5), (4.5, 19), (17, 19), (17, 13)])
        p.drawLine(P(10.5, 13.5), P(19.5, 4.5))
        _poly(p, [(14, 4.5), (19.5, 4.5), (19.5, 10)])
    elif name == "input":                   # a pointer
        _poly(p, [(6, 4), (6, 18), (9.6, 14.8), (12.3, 20.2), (14.8, 19), (12.2, 13.8),
                  (17, 13.6)], True)
    elif name == "gear":                    # a cog: ring, inner ring, eight teeth
        p.drawEllipse(QRectF(9, 9, 6, 6))
        p.drawEllipse(QRectF(5.6, 5.6, 12.8, 12.8))
        for k in range(8):
            a = math.radians(k * 45 + 22.5)
            p.drawLine(P(12 + 6.4 * math.cos(a), 12 + 6.4 * math.sin(a)),
                       P(12 + 9 * math.cos(a), 12 + 9 * math.sin(a)))
    elif name == "back":                    # Android back
        _poly(p, [(15.5, 5.2), (7, 12), (15.5, 18.8)], True)
    elif name == "home":                    # Android home: a house
        _poly(p, [(4, 11), (12, 4), (20, 11)])
        _poly(p, [(6.2, 9.4), (6.2, 19.5), (17.8, 19.5), (17.8, 9.4)])
        _poly(p, [(10, 19.5), (10, 14), (14, 14), (14, 19.5)])
    elif name == "recents":                 # recent apps: two stacked cards
        p.drawRoundedRect(QRectF(6, 8.5, 12, 11), 1.8, 1.8)
        _poly(p, [(9, 5.5), (20.5, 5.5), (20.5, 16)])
    elif name == "menu":
        for y in (7, 12, 17):
            p.drawLine(P(5, y), P(19, y))
    elif name == "help":
        p.drawEllipse(QRectF(4, 4, 16, 16))
        path = QPainterPath(P(9.6, 9.8))
        path.cubicTo(9.6, 6.6, 14.4, 6.6, 14.4, 9.8)
        path.cubicTo(14.4, 11.8, 12, 11.8, 12, 13.8)
        p.drawPath(path)
        p.drawPoint(P(12, 16.6))
    elif name == "minimize":
        p.drawLine(P(6, 12), P(18, 12))
    elif name == "maximize":
        p.drawRect(QRectF(6.5, 6.5, 11, 11))
    elif name == "restore":
        p.drawRect(QRectF(6.5, 9, 8.5, 8.5))
        _poly(p, [(9, 9), (9, 6.5), (17.5, 6.5), (17.5, 15), (15, 15)])
    elif name == "close":
        p.drawLine(P(6.5, 6.5), P(17.5, 17.5))
        p.drawLine(P(17.5, 6.5), P(6.5, 17.5))
    elif name in ("collapse", "expand"):    # collapse / expand the side panel: a double chevron
        s = 1 if name == "collapse" else -1
        for dx in (-3.2, 3.2):
            cx = 12 + dx
            _poly(p, [(cx + s * 2.6, 6.5), (cx - s * 2.6, 12), (cx + s * 2.6, 17.5)])
    elif name == "arrow_left":              # title bar back
        p.drawLine(P(19, 12), P(5.5, 12))
        _poly(p, [(11.5, 6), (5.5, 12), (11.5, 18)])
    elif name == "clone":
        p.drawRoundedRect(QRectF(8.5, 8.5, 11, 11), 2, 2)
        _poly(p, [(15, 5), (7, 5), (5, 5), (5, 7), (5, 15)])
    elif name == "trash":
        p.drawLine(P(5, 7), P(19, 7))
        _poly(p, [(9.6, 7), (10, 4.5), (14, 4.5), (14.4, 7)])
        _poly(p, [(6.6, 7), (7.6, 19.5), (16.4, 19.5), (17.4, 7)])
        p.drawLine(P(10, 10.5), P(10, 16.5))
        p.drawLine(P(14, 10.5), P(14, 16.5))
    elif name in ("chevron_down", "chevron_up"):
        y0, y1 = (9, 15) if name == "chevron_down" else (15, 9)
        _poly(p, [(6.5, y0), (12, y1), (17.5, y0)])
    elif name == "search":
        p.drawEllipse(QRectF(5, 5, 10, 10))
        p.drawLine(P(14, 14), P(19, 19))
    elif name == "info":
        p.drawEllipse(QRectF(4, 4, 16, 16))
        p.drawLine(P(12, 11), P(12, 16.5))
        p.drawPoint(P(12, 7.8))
    elif name == "plus":
        p.drawLine(P(12, 5.5), P(12, 18.5))
        p.drawLine(P(5.5, 12), P(18.5, 12))
    elif name == "monitor":                 # open the player of a running instance
        p.drawRoundedRect(QRectF(3.5, 5, 17, 11), 1.5, 1.5)
        p.drawLine(P(9, 19.5), P(15, 19.5))
        p.drawLine(P(12, 16), P(12, 19.5))
    elif name == "check":
        _poly(p, [(5.5, 12.5), (10, 17), (18.5, 7.5)])
    elif name == "logs":                    # console / logs: a terminal prompt
        p.drawRoundedRect(QRectF(3.5, 5, 17, 14), 2, 2)
        _poly(p, [(7.5, 9.5), (10.5, 12), (7.5, 14.5)])
        p.drawLine(P(12.5, 14.8), P(16.5, 14.8))
    elif name == "more":                    # three dots
        for x in (6.5, 12, 17.5):
            _dot(p, x, 12, p.pen().color(), 1.3)
    else:                                   # unknown: a dot
        p.drawEllipse(QRectF(10, 10, 4, 4))


def _colors(name: str, color):
    """(normal, hover, disabled) colours for an icon."""
    from . import theme
    t = theme.tokens()
    if color is not None:
        n = QColor(color)
        h = QColor(color)
    elif name in ACCENT:
        n, h = QColor(t["accent_hover"]), QColor(t["accent_hover"])
    else:
        n, h = QColor(t["icon"]), QColor(t["icon_hover"])
    d = QColor(n)
    d.setAlphaF(0.35)
    return n, h, d


def icon(name: str, color: str | QColor | None = None, px: int = 24) -> QIcon:
    """Theme-coloured icon with Normal / Active (hover) / Disabled looks. `color` forces one
    colour (e.g. white on a filled button). `px`: the size it is shown at; the artwork is drawn
    on the 24 grid and scaled, with the stroke widened so it stays 1.5 px at that size."""
    n, h, d = _colors(name, color)
    ic = QIcon()
    k = px / 24.0
    for mode, col in ((QIcon.Normal, n), (QIcon.Active, h), (QIcon.Disabled, d),
                      (QIcon.Selected, h)):
        for scale in (1, 2, 3):
            pm = QPixmap(round(px * scale), round(px * scale))
            pm.setDevicePixelRatio(scale)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing, True)
            p.scale(k, k)
            pen = QPen(col, STROKE / k)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            _draw(name, p)
            p.end()
            ic.addPixmap(pm, mode)
    return ic


def contact_sheet(path: str) -> None:
    """Every icon, labelled, in both themes at 1x and 2x (for judging the set at a glance)."""
    from PySide6.QtGui import QFont, QGuiApplication
    from . import theme
    cell, cols = 74, 9
    rows = math.ceil(len(NAMES) / cols)
    blocks = []
    for key in ("dark", "light"):
        t = theme.TOKENS[key]
        w, h = cols * cell + 20, rows * (cell + 62) + 40
        pm = QPixmap(w, h)
        pm.fill(QColor(t["bg"]))
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(QColor(t["muted"]))
        p.drawText(10, 20, f"{key}   (top: 20 px as in the side panel, below: the same at 2x, small: 16 px)")
        for i, name in enumerate(NAMES):
            x, y = 10 + (i % cols) * cell, 34 + (i // cols) * (cell + 62)
            n, hv, d = _colors(name, t["icon"] if name not in ACCENT else t["accent_hover"])
            for k, (px, off) in enumerate(((20, 0), (40, 28))):
                ic = QPixmap(px, px)
                ic.setDevicePixelRatio(1)
                ic.fill(Qt.transparent)
                q = QPainter(ic)
                q.setRenderHint(QPainter.Antialiasing, True)
                q.scale(px / 24, px / 24)
                pen = QPen(n, STROKE * 24 / 20)          # 1.5 px at the 20 px size of the panel
                pen.setCapStyle(Qt.RoundCap)
                pen.setJoinStyle(Qt.RoundJoin)
                q.setPen(pen)
                _draw(name, q)
                q.end()
                p.drawPixmap(x + 12, y + off, ic)
            small = QPixmap(18, 18)
            small.fill(Qt.transparent)
            q = QPainter(small)
            q.setRenderHint(QPainter.Antialiasing, True)
            q.scale(18 / 24, 18 / 24)
            pen = QPen(n, STROKE)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            q.setPen(pen)
            _draw(name, q)
            q.end()
            p.drawPixmap(x + 52, y + 4, small)
            p.setPen(QColor(t["muted"]))
            f = QFont()
            f.setPointSize(7)
            p.setFont(f)
            p.drawText(x - 4, y + 96, cell, 12, Qt.AlignHCenter, name)
        p.end()
        blocks.append(pm)
    out = QPixmap(blocks[0].width() * 2, blocks[0].height())
    out.fill(Qt.transparent)
    q = QPainter(out)
    q.drawPixmap(0, 0, blocks[0])
    q.drawPixmap(blocks[0].width(), 0, blocks[1])
    q.end()
    out.save(path, "PNG")


if __name__ == "__main__":
    import sys
    from PySide6.QtWidgets import QApplication
    app = QApplication([])
    contact_sheet(sys.argv[1] if len(sys.argv) > 1 else "contact.png")
