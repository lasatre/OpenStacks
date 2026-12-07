"""Line icons for the player's side bar, drawn with QPainter (no image files).

Each icon is painted on a 24x24 logical canvas with a 1.8 px stroke and
rendered at 1x/2x/3x so it stays crisp on high-DPI screens.
"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

STROKE = QColor("#d6dbe1")
STROKE_DISABLED = QColor("#5d6673")


def _arrow_head(p: QPainter, tip: QPointF, angle_deg: float, size: float = 4.0) -> None:
    a = math.radians(angle_deg)
    for side in (-1, 1):
        b = a + math.pi + side * math.radians(35)
        p.drawLine(tip, QPointF(tip.x() + size * math.cos(b), tip.y() + size * math.sin(b)))


def _draw(name: str, p: QPainter) -> None:
    if name == "back":                      # Android back: left-pointing triangle
        path = QPainterPath(QPointF(16, 5))
        path.lineTo(7, 12)
        path.lineTo(16, 19)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "home":                    # Android home: circle
        p.drawEllipse(QRectF(6, 6, 12, 12))
    elif name == "recents":                 # Android recents: rounded square
        p.drawRoundedRect(QRectF(6, 6, 12, 12), 2, 2)
    elif name in ("volume", "volume_muted"):  # speaker (+ waves, or a cross)
        path = QPainterPath(QPointF(4, 9.5))
        path.lineTo(8, 9.5)
        path.lineTo(12.5, 5.5)
        path.lineTo(12.5, 18.5)
        path.lineTo(8, 14.5)
        path.lineTo(4, 14.5)
        path.closeSubpath()
        p.drawPath(path)
        if name == "volume":
            p.drawArc(QRectF(11, 8.5, 6, 7), -50 * 16, 100 * 16)
            p.drawArc(QRectF(11, 5.5, 10, 13), -50 * 16, 100 * 16)
        else:
            p.drawLine(QPointF(15.5, 9.5), QPointF(20.5, 14.5))
            p.drawLine(QPointF(20.5, 9.5), QPointF(15.5, 14.5))
    elif name == "rotate":                  # circular arrow
        p.drawArc(QRectF(5, 5, 14, 14), 60 * 16, 280 * 16)
        _arrow_head(p, QPointF(15.6, 6.0), -30)
    elif name == "screenshot":              # camera
        p.drawRoundedRect(QRectF(4, 8, 16, 11), 2, 2)
        p.drawRect(QRectF(9, 5.5, 6, 2.5))
        p.drawEllipse(QRectF(9, 10.5, 6, 6))
    elif name == "install_apk":             # box with a down arrow
        p.drawRoundedRect(QRectF(5, 12, 14, 8), 1.5, 1.5)
        p.drawLine(QPointF(12, 4), QPointF(12, 14))
        _arrow_head(p, QPointF(12, 14.5), 90, 4.5)
    elif name == "files":                   # folder with up/down arrows
        path = QPainterPath(QPointF(4, 7))
        path.lineTo(9, 7)
        path.lineTo(11, 9)
        path.lineTo(20, 9)
        path.lineTo(20, 19)
        path.lineTo(4, 19)
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(10, 17), QPointF(10, 12))
        _arrow_head(p, QPointF(10, 11.5), -90, 2.5)
        p.drawLine(QPointF(14, 11), QPointF(14, 16))
        _arrow_head(p, QPointF(14, 16.5), 90, 2.5)
    elif name == "import":                  # picture with a down arrow (import to gallery)
        p.drawRoundedRect(QRectF(4, 9, 16, 11), 1.5, 1.5)
        path = QPainterPath(QPointF(6, 18))
        path.lineTo(10, 14)
        path.lineTo(13, 17)
        path.lineTo(15, 15)
        path.lineTo(18, 18)
        p.drawPath(path)
        p.drawLine(QPointF(15, 3), QPointF(15, 9.5))
        _arrow_head(p, QPointF(15, 10), 90, 3)
    elif name == "root":                    # shield with a hash (root / superuser)
        path = QPainterPath(QPointF(12, 4))
        path.lineTo(19, 7)
        path.cubicTo(QPointF(19, 14), QPointF(16, 18), QPointF(12, 20.5))
        path.cubicTo(QPointF(8, 18), QPointF(5, 14), QPointF(5, 7))
        path.closeSubpath()
        p.drawPath(path)
        p.drawLine(QPointF(10.5, 9), QPointF(9.5, 16))
        p.drawLine(QPointF(14.5, 9), QPointF(13.5, 16))
        p.drawLine(QPointF(8.5, 11), QPointF(15.5, 11))
        p.drawLine(QPointF(8, 14), QPointF(15, 14))
    elif name == "pop_screen":              # window with an arrow leaving it
        p.drawRoundedRect(QRectF(4, 7, 13, 13), 2, 2)
        p.drawLine(QPointF(11, 13), QPointF(20, 4))
        _arrow_head(p, QPointF(20, 4), -45, 5)
    elif name == "keymap":                  # keyboard
        p.drawRoundedRect(QRectF(3, 7, 18, 11), 2, 2)
        for x in (6.5, 10, 13.5, 17):
            p.drawPoint(QPointF(x, 10.5))
        p.drawLine(QPointF(8, 14.5), QPointF(16, 14.5))
    elif name == "multitouch":              # two touch points with ripples
        for cx, cy in ((8, 9), (16, 15)):
            p.drawEllipse(QPointF(cx, cy), 1.6, 1.6)
            p.drawEllipse(QPointF(cx, cy), 4.5, 4.5)
    elif name == "input":                   # mouse pointer
        path = QPainterPath(QPointF(7, 4))
        path.lineTo(7, 18)
        path.lineTo(11, 14.5)
        path.lineTo(14, 20)
        path.lineTo(16, 19)
        path.lineTo(13, 13.5)
        path.lineTo(18, 13.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name in ("mic", "mic_off", "mic_live"):  # microphone (slashed = off, red dot = recording)
        p.drawRoundedRect(QRectF(9, 4, 6, 10), 3, 3)
        p.drawArc(QRectF(6, 8, 12, 9), 180 * 16, 180 * 16)
        p.drawLine(QPointF(12, 17), QPointF(12, 20))
        p.drawLine(QPointF(9, 20), QPointF(15, 20))
        if name == "mic_off":
            p.drawLine(QPointF(5, 4.5), QPointF(19, 19.5))
        elif name == "mic_live":
            from PySide6.QtGui import QColor
            p.save()
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(224, 44, 44))
            p.drawEllipse(QRectF(15, 3, 6, 6))
            p.restore()
    elif name in ("cam", "cam_off", "cam_live"):  # camera (slashed = off, red dot = in use)
        p.drawRoundedRect(QRectF(3, 7, 13, 10), 2, 2)
        path = QPainterPath()
        path.moveTo(16, 10.5)
        path.lineTo(21, 8)
        path.lineTo(21, 16)
        path.lineTo(16, 13.5)
        path.closeSubpath()
        p.drawPath(path)
        if name == "cam_off":
            p.drawLine(QPointF(4, 4.5), QPointF(20, 19.5))
        elif name == "cam_live":
            from PySide6.QtGui import QColor
            p.save()
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(224, 44, 44))
            p.drawEllipse(QRectF(15, 1.5, 6, 6))
            p.restore()
    elif name == "gear":                    # manager: settings (a cog)
        p.drawEllipse(QRectF(9, 9, 6, 6))
        for k in range(8):
            a = math.radians(k * 45)
            p.drawLine(QPointF(12 + 6.5 * math.cos(a), 12 + 6.5 * math.sin(a)),
                       QPointF(12 + 9 * math.cos(a), 12 + 9 * math.sin(a)))
        p.drawEllipse(QRectF(6, 6, 12, 12))
    elif name == "clone":                   # manager: two overlapping sheets
        p.drawRoundedRect(QRectF(8, 8, 11, 11), 2, 2)
        p.drawPolyline([QPointF(15, 5), QPointF(7, 5), QPointF(5, 5), QPointF(5, 7),
                        QPointF(5, 15)])
    elif name == "trash":                   # manager: bin
        p.drawLine(QPointF(5, 7), QPointF(19, 7))
        p.drawLine(QPointF(9.5, 7), QPointF(10, 4.5))
        p.drawLine(QPointF(10, 4.5), QPointF(14, 4.5))
        p.drawLine(QPointF(14, 4.5), QPointF(14.5, 7))
        p.drawPolyline([QPointF(6.5, 7), QPointF(7.5, 19.5), QPointF(16.5, 19.5),
                        QPointF(17.5, 7)])
        p.drawLine(QPointF(10, 10.5), QPointF(10, 16.5))
        p.drawLine(QPointF(14, 10.5), QPointF(14, 16.5))
    elif name in ("chevron_down", "chevron_up"):     # manager: expand / collapse a row
        y0, y1 = (9, 15) if name == "chevron_down" else (15, 9)
        p.drawPolyline([QPointF(6.5, y0), QPointF(12, y1), QPointF(17.5, y0)])
    elif name == "search":                  # manager: magnifier
        p.drawEllipse(QRectF(5, 5, 10, 10))
        p.drawLine(QPointF(14, 14), QPointF(19, 19))
    elif name == "info":                    # manager: about
        p.drawEllipse(QRectF(4, 4, 16, 16))
        p.drawLine(QPointF(12, 11), QPointF(12, 16.5))
        p.drawPoint(QPointF(12, 7.8))
    elif name == "plus":                    # manager: new instance
        p.drawLine(QPointF(12, 5.5), QPointF(12, 18.5))
        p.drawLine(QPointF(5.5, 12), QPointF(18.5, 12))
    elif name == "monitor":                 # manager: open the player of a running instance
        p.drawRoundedRect(QRectF(3.5, 5, 17, 11), 1.5, 1.5)
        p.drawLine(QPointF(9, 19.5), QPointF(15, 19.5))
        p.drawLine(QPointF(12, 16), QPointF(12, 19.5))
    elif name == "help":                    # title bar: help / about (?)
        p.drawEllipse(QRectF(4, 4, 16, 16))
        path = QPainterPath(QPointF(9.5, 9.8))
        path.cubicTo(9.5, 6.6, 14.5, 6.6, 14.5, 9.8)
        path.cubicTo(14.5, 11.8, 12, 11.8, 12, 13.8)
        p.drawPath(path)
        p.drawPoint(QPointF(12, 16.6))
    elif name == "menu":                    # title bar: three lines
        for y in (7, 12, 17):
            p.drawLine(QPointF(5, y), QPointF(19, y))
    elif name == "minimize":
        p.drawLine(QPointF(6, 12), QPointF(18, 12))
    elif name == "maximize":
        p.drawRect(QRectF(6.5, 6.5, 11, 11))
    elif name == "restore":
        p.drawRect(QRectF(6.5, 9, 8.5, 8.5))
        p.drawPolyline([QPointF(9, 9), QPointF(9, 6.5), QPointF(17.5, 6.5),
                        QPointF(17.5, 15), QPointF(15, 15)])
    elif name == "check":
        p.drawPolyline([QPointF(5.5, 12.5), QPointF(10, 17), QPointF(18.5, 7.5)])
    elif name == "close":
        p.drawLine(QPointF(6.5, 6.5), QPointF(17.5, 17.5))
        p.drawLine(QPointF(17.5, 6.5), QPointF(6.5, 17.5))
    else:                                   # unknown: a dot
        p.drawEllipse(QRectF(10, 10, 4, 4))


def icon(name: str, color: str | QColor | None = None) -> QIcon:
    """Stroke in the theme's text colour so the icons match the rest of the UI."""
    from PySide6.QtGui import QGuiApplication, QPalette
    pal = QGuiApplication.palette()
    normal = pal.color(QPalette.Active, QPalette.WindowText)
    disabled = pal.color(QPalette.Disabled, QPalette.WindowText)
    if color is not None:                   # an explicit colour (e.g. white on a filled button)
        normal = QColor(color)
        disabled = QColor(normal)
        disabled.setAlphaF(0.4)
    ic = QIcon()
    for mode, color in ((QIcon.Normal, normal), (QIcon.Disabled, disabled)):
        for scale in (1, 2, 3):
            pm = QPixmap(24 * scale, 24 * scale)
            pm.setDevicePixelRatio(scale)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing, True)
            pen = QPen(color, 1.8)
            pen.setCapStyle(Qt.RoundCap)
            pen.setJoinStyle(Qt.RoundJoin)
            p.setPen(pen)
            _draw(name, p)
            p.end()
            ic.addPixmap(pm, mode)
    return ic
