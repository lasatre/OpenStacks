"""The game-controls channel to QEMU (bstvmsg "input" chardev, docs/keymapping_plan.md).

The channel is a persistent localhost TCP connection carrying one ASCII line per event.
QEMU is the server, and this side reconnects whenever the instance restarts. The first line
of every connection is `auth <token>` (the per-launch secret QEMU read from its tokenfile,
NOTES 10af.4); QEMU drops a connection that starts with anything else.
"""
from __future__ import annotations

import os
import sys

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QTcpSocket


_DEBUG = bool(os.environ.get("OST_CONTROLS_DEBUG"))


def _redact(t: str) -> str:
    """Debug output must not carry what the user copied or typed: clipboard text and the
    strings of typed gcalls (URLs, paths, package names)."""
    if t.startswith("clip "):
        return f"clip <{len(t) - 5} base64 chars>"
    if t.startswith("gm "):
        p = t.split(" ")
        return f"gm {p[1] if len(p) > 1 else ''} <{max(0, len(p) - 2)} tokens, {len(t)} chars>"
    return t


class InputChannel(QObject):
    connected = Signal()
    disconnected = Signal()
    line = Signal(str)               # one event line from QEMU, without the newline

    def __init__(self, port: int, parent=None, token=None):
        super().__init__(parent)
        self.port = int(port)
        self._token = token or (lambda: None)     # read at each connect: a new QEMU, a new one
        self._sock = QTcpSocket(self)
        self._sock.connected.connect(self._on_connected)
        self._sock.disconnected.connect(self._on_disconnected)
        self._sock.readyRead.connect(self._on_ready)
        self._sock.errorOccurred.connect(lambda _e: self._retry.start())
        self._buf = b""
        self._out: list[str] = []
        self._retry = QTimer(self, singleShot=True, interval=1000)
        self._retry.timeout.connect(self._connect)
        self._running = False

    @property
    def is_open(self) -> bool:
        return self._sock.state() == QAbstractSocket.SocketState.ConnectedState

    def start(self) -> None:
        self._running = True
        self._connect()

    def stop(self) -> None:
        self._running = False
        self._retry.stop()
        if self.is_open:
            self._sock.write(b"r\ncap\nbtn 0\nlock 0\n")
            self._sock.flush()
        self._sock.abort()

    def _connect(self) -> None:
        if not self._running or self._sock.state() != QAbstractSocket.SocketState.UnconnectedState:
            return
        self._sock.connectToHost("127.0.0.1", self.port)

    def _on_connected(self) -> None:
        self._sock.setSocketOption(QAbstractSocket.SocketOption.LowDelayOption, 1)
        self._buf = b""
        tok = self._token()
        if tok:                              # before anything else; never logged
            self._sock.write(f"auth {tok}\n".encode("ascii"))
        self.connected.emit()

    def _on_disconnected(self) -> None:
        self.disconnected.emit()
        if self._running:
            self._retry.start()

    def _on_ready(self) -> None:
        self._buf += bytes(self._sock.readAll())
        *lines, self._buf = self._buf.split(b"\n")
        for raw in lines:
            text = raw.decode("ascii", "replace").strip()
            if text:
                self.line.emit(text)

    # -- sending: lines are batched and written at flush() (one write per event batch)
    def send(self, text: str) -> None:
        self._out.append(text)

    def flush(self) -> None:
        if not self._out:
            return
        # touch changes take effect as one frame at "s" (QEMU then pushes it to the guest)
        if any(t[0] in "tu" for t in self._out) and self._out[-1] != "s":
            self._out.append("s")
        if self.is_open:
            if _DEBUG:
                print("[controls] -> " + " | ".join(_redact(t) for t in self._out),
                      file=sys.stderr, flush=True)
            self._sock.write(("\n".join(self._out) + "\n").encode("ascii"))
            self._sock.flush()
        self._out.clear()
