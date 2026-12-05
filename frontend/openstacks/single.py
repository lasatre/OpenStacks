"""One OpenStacks app per user (NOTES 10am.3).

A second `OpenStacks --launch <name>` (a shortcut, a script) used to start a second full app,
with its own manager and player next to the running one. Now the first process listens on a
local socket (QLocalServer: a named pipe on Windows, a unix socket on Linux) named after the user
and the data folder; a later start connects, forwards what it was asked to do and exits.

Wire format: one JSON line, {"launch": "<instance name>"} or {"show": true}; the answer is one
line, "ok". Nothing else is accepted (the socket is user-private: unix sockets are created 0700
by Qt's UserAccessOption, named pipes get the user's access only)."""
from __future__ import annotations

import getpass
import hashlib
import json
import sys
from typing import Callable, Optional

from PySide6.QtCore import QObject, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket

MAX_LINE = 4096


def server_name(data_dir: Optional[str] = None) -> str:
    from . import paths
    try:
        user = getpass.getuser()
    except Exception:                       # noqa: BLE001
        user = "user"
    tag = hashlib.sha1(str(data_dir or paths.CONF_DIR).encode("utf-8", "replace")).hexdigest()[:8]
    safe = "".join(c if c.isalnum() else "_" for c in user)[:40]
    return f"openstacks-{safe}-{tag}"


def forward(request: dict, name: Optional[str] = None, wait_ms: int = 3000) -> bool:
    """Hand `request` to the running app. True when one answered (or took it); False when none
    is listening (this process then becomes the app)."""
    sock = QLocalSocket()
    sock.connectToServer(name or server_name())
    if not sock.waitForConnected(500):
        return False
    sock.write(json.dumps(request).encode() + b"\n")
    sock.flush()
    sock.waitForBytesWritten(wait_ms)       # False when it was already flushed: not an error
    if not sock.waitForReadyRead(wait_ms) and not sock.bytesAvailable():
        print("[openstacks] the running OpenStacks did not answer; not starting a second one",
              file=sys.stderr, flush=True)
    sock.disconnectFromServer()
    return True


def _hangup(c) -> None:
    try:
        c.disconnectFromServer()
    except RuntimeError:                    # already deleted
        pass


class Listener(QObject):
    """The first process: accepts requests and hands them to `handler(dict)` on the GUI thread."""

    def __init__(self, handler: Callable[[dict], None], name: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.handler = handler
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.name = name or server_name()
        self.server.newConnection.connect(self._accept)
        self.active = False

    def listen(self) -> bool:
        if not self.server.listen(self.name):
            # a socket file left by a killed app (Linux): nobody answers on it, so it is stale
            QLocalServer.removeServer(self.name)
            if not self.server.listen(self.name):
                return False
        self.active = True
        return True

    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            c = self.server.nextPendingConnection()
            c.setReadBufferSize(MAX_LINE)
            c.readyRead.connect(lambda c=c: self._read(c))
            c.disconnected.connect(c.deleteLater)
            if c.bytesAvailable():
                self._read(c)

    def _read(self, c: QLocalSocket) -> None:
        if c.property("done") or not c.canReadLine():
            if c.bytesAvailable() > MAX_LINE:
                c.disconnectFromServer()
            return
        line = bytes(c.readLine(MAX_LINE + 1))
        c.setProperty("done", True)
        try:
            req = json.loads(line.decode("utf-8", "replace"))
            if not isinstance(req, dict):
                raise ValueError("not an object")
        except ValueError:
            c.write(b"bad\n")
            c.disconnectFromServer()
            return
        c.write(b"ok\n")
        c.flush()
        c.disconnectFromServer()
        try:
            self.handler(req)
        except Exception as e:              # noqa: BLE001 - a bad request never kills the app
            print(f"[openstacks] request {req!r} failed: {e!r}", file=sys.stderr, flush=True)

    def close(self) -> None:
        self.server.close()
