"""Host <-> guest calls over the controls channel (NOTES 10ah, docs/re/hcalls_spec.md and
docs/re/gcal_commands_spec.md).

Host -> guest (gcal): the host's time zone (`zone <IANA id>`: QEMU answers the guest's
GetTimeInfo with it and pushes a changed one as gcall 0x3fe), and the per-image gcall range
(`gmax`). Guest -> host (hcal): QEMU forwards a few calls as `H <id> <base64>`; this side
parses them, because the payload is guest-controlled and never trusted: only an http(s) URL
asked for by an app (hcall 26), after the user confirmed it.

No Qt widgets here except the confirmation box; the parsing helpers are plain functions that
selftest covers.
"""
from __future__ import annotations

import base64
import re
import struct
import sys
import time
from typing import Callable, Optional
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QTimer

TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]{1,63}$")
URL_MAX = 2048
# gcallDecode's highest opcode per image (gcal spec 0): Tiramisu64 adds 0x413..0x41b
TIRAMISU_MAX = 0x41b
DEFAULT_MAX = 0x412

# hcall ids QEMU forwards (bstvmsg.c bst_hcall_forwarded)
HC_OPEN_URL = 26
HC_LOCALE_DONE = 35
HC_INSTALL_DONE = 38
HC_UNINSTALL_DONE = 39
HC_LAUNCH_DONE = 40
HC_STOP_DONE = 49
HC_AGENT_DONE = 70


def host_timezone() -> str:
    """The host's IANA zone id ("Europe/Berlin"), "" when unknown. Qt maps Windows zone names
    to IANA ids itself; "UTC" is a fine answer and "" means "do not touch the guest's zone"."""
    try:
        from PySide6.QtCore import QTimeZone
        z = bytes(QTimeZone.systemTimeZoneId()).decode("ascii", "ignore")
    except Exception:
        return ""
    return z if TZ_RE.match(z) else ""


def gcal_max(image: str) -> int:
    return TIRAMISU_MAX if str(image).startswith("Tiramisu") else DEFAULT_MAX


def decode_h(line: str) -> Optional[tuple[int, bytes]]:
    """`H <id> <base64>` from QEMU -> (hcall id, payload after the 8-byte header), else None."""
    p = line.split(" ")
    if len(p) not in (2, 3) or p[0] != "H" or not p[1].isdigit():
        return None
    try:
        raw = base64.b64decode(p[2] if len(p) == 3 else "", validate=True)
    except ValueError:
        return None
    return int(p[1]), raw


def read_strings(raw: bytes, ints: int = 0, count: int = 1) -> Optional[tuple[list[int], list[str]]]:
    """Walk an hcall payload: `ints` u32 values, then `count` strings, each `u32 n` + n bytes
    with a NUL last. Lengths are checked against what is there; None on anything odd."""
    pos = 4 * ints
    if len(raw) < pos:
        return None
    vals = list(struct.unpack_from("<%dI" % ints, raw, 0)) if ints else []
    out: list[str] = []
    for _ in range(count):
        if pos + 4 > len(raw):
            return None
        (n,) = struct.unpack_from("<I", raw, pos)
        pos += 4
        if n < 1 or n > len(raw) - pos or raw[pos + n - 1] != 0:
            return None
        try:
            out.append(raw[pos:pos + n - 1].decode("utf-8"))
        except UnicodeDecodeError:
            return None
        pos += n
    return vals, out


def safe_url(url: str) -> Optional[str]:
    """An http/https URL the guest asked the host to open, or None. No whitespace or control
    characters, a host name, bounded length."""
    if not url or len(url) > URL_MAX or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    try:
        u = urlsplit(url)
        host = u.hostname
        u.port  # raises ValueError for a bad port
    except ValueError:
        return None
    if u.scheme not in ("http", "https") or not host or u.username or u.password:
        return None
    return url


class GuestLink(QObject):
    """One per player pane, on its controls channel."""

    ASK_GAP_S = 5.0           # at most one "open this URL?" box per this long

    def __init__(self, inst, ch, parent=None, flash: Callable[[str], None] = None,
                 widget: Callable[[], object] = None):
        super().__init__(parent)
        self.inst = inst
        self.ch = ch
        self._flash = flash or (lambda _m: None)
        self._widget = widget or (lambda: None)
        self._tz_sent = ""
        self._asking = False
        self._last_ask = 0.0
        self._handlers: dict[int, Callable[[bytes], None]] = {HC_OPEN_URL: self._on_open_url}
        ch.connected.connect(self._on_connected)
        ch.line.connect(self._on_line)
        self._timer = QTimer(self, interval=60_000)      # the host zone changed (travel, DST rule)
        self._timer.timeout.connect(self._send_tz)
        self._timer.start()
        if ch.is_open:
            self._on_connected()

    def stop(self) -> None:
        self._timer.stop()
        for sig, slot in ((self.ch.connected, self._on_connected), (self.ch.line, self._on_line)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def on_hcall(self, hid: int, fn: Callable[[bytes], None]) -> None:
        self._handlers[hid] = fn

    # -- host -> guest -------------------------------------------------------------------
    def _on_connected(self) -> None:
        self._tz_sent = ""               # a new QEMU process knows nothing
        self.ch.send(f"gmax {gcal_max(getattr(self.inst, 'image', ''))}")
        self.ch.flush()
        self._send_tz()

    def _send_tz(self) -> None:
        if not self.ch.is_open:
            return
        tz = host_timezone()
        if tz and tz != self._tz_sent:
            self._tz_sent = tz
            self.ch.send("zone " + tz)
            self.ch.flush()

    # -- guest -> host -------------------------------------------------------------------
    def _on_line(self, line: str) -> None:
        if not line.startswith("H "):
            return
        d = decode_h(line)
        if d is None:
            return
        fn = self._handlers.get(d[0])
        if fn is not None:
            try:
                fn(d[1])
            except Exception as e:      # a handler's bug must not take the channel's slot down
                print(f"[guestlink] hcall {d[0]} handler failed: {type(e).__name__}",
                      file=sys.stderr, flush=True)

    def _on_open_url(self, raw: bytes) -> None:
        r = read_strings(raw, 0, 1)
        url = safe_url(r[1][0]) if r else None
        if url is None:
            self._flash("an app asked to open an address on the host; refused (not a plain http/https URL)")
            return
        now = time.monotonic()
        if self._asking or now - self._last_ask < self.ASK_GAP_S:
            return                       # one box at a time; an app cannot flood the user
        self._last_ask = now
        self._asking = True
        try:
            self._ask_open(url)
        finally:
            self._asking = False
            self._last_ask = time.monotonic()

    def _ask_open(self, url: str) -> None:
        from PySide6.QtCore import Qt, QUrl
        from PySide6.QtGui import QDesktopServices
        from PySide6.QtWidgets import QMessageBox
        shown = url if len(url) <= 200 else url[:197] + "..."
        box = QMessageBox(self._widget())
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Open in your browser?")
        box.setText(f"An app in {self.inst.name} wants to open this address in your web browser:")
        box.setInformativeText(shown)
        box.setTextFormat(Qt.TextFormat.PlainText)
        opn = box.addButton("Open", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is opn:
            QDesktopServices.openUrl(QUrl(url))
            self._flash("opened a link from Android in your browser")
