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
import json
import sys
import threading
import time
import uuid
from typing import Callable, Optional
from urllib.parse import urlsplit

from PySide6.QtCore import QObject, QTimer, Signal, Slot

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


PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
ACT_RE = re.compile(r"^[A-Za-z0-9_.$]{1,300}$")
LOCALE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{4})?-[A-Za-z]{2}$")
ATTEMPT_RE = re.compile(r"^[0-9a-f]{32}$")
# gcall opcodes (gcal spec 2)
OP_SET_LOCALE = 0x3ea
OP_INSTALL_APK = 0x3ef
OP_LAUNCH_ACTIVITY = 0x3f3
OP_LAUNCH_URL = 0x3f4
OP_STOP_APP = 0x409
OP_AGENT_IMPORT = 0x419
OP_AGENT_EXPORT = 0x41a
GM_LINE_MAX = 8000            # QEMU's controls line is 8 KiB


def i32(n: int) -> str:
    return f"i{int(n) & 0xffffffff}"


def s_tok(text: str) -> str:
    return "s" + base64.b64encode(text.encode("utf-8")).decode("ascii")


def gm_line(op: int, *toks: str) -> str:
    """`gm <op> <tok>...` for QEMU's typed gcall line; ValueError when it would not fit (a gcal
    message is at most 4 KiB, base64 is a third bigger, and QEMU drops lines over 8 KiB)."""
    line = f"gm {int(op)} " + " ".join(toks) if toks else f"gm {int(op)}"
    if len(line) > GM_LINE_MAX:
        raise ValueError("gcall message too long")
    return line


def normalize_locale(tag: str) -> str:
    """`en_US` / `en-us` -> `en-US`; "" when it is not a language-REGION tag the guest's
    SetLocale accepts (it must contain a '-')."""
    t = str(tag or "").strip().replace("_", "-")
    parts = t.split("-")
    if len(parts) == 2:
        t = parts[0].lower() + "-" + parts[1].upper()
    elif len(parts) == 3:
        t = parts[0].lower() + "-" + parts[1].title() + "-" + parts[2].upper()
    return t if LOCALE_RE.match(t) else ""


def parse_launcher_activity(out: str, pkg: str) -> str:
    """The fully-qualified activity class from `cmd package resolve-activity --brief` output
    ("pkg/.Main" -> "pkg.Main", "pkg/pkg.ui.Main" -> "pkg.ui.Main"), "" if the package has no
    launcher. The guest's LaunchActivity fails (-1) for the short ".Main" form (measured)."""
    for line in reversed([l.strip() for l in out.splitlines() if l.strip()]):
        if "/" in line and " " not in line:
            comp_pkg, _, cls = line.partition("/")
            if comp_pkg == pkg:
                cls = pkg + cls if cls.startswith(".") else cls
                if ACT_RE.match(cls):
                    return cls
    return ""


def read_status_blob(raw: bytes, count: int) -> Optional[tuple[int, list[str]]]:
    """A completion hcall `[i status][s ...]*count` -> (signed status, strings), or None."""
    if len(raw) < 4:
        return None
    (st,) = struct.unpack_from("<i", raw, 0)
    if count == 0:
        return st, []
    r = read_strings(raw, 1, count)
    return (st, r[1]) if r else None


class GuestLink(QObject):
    """One per player pane, on its controls channel."""

    ASK_GAP_S = 5.0           # at most one "open this URL?" box per this long
    AGENT_TIMEOUT_S = 900.0   # one agent copy (a big file through the share)

    _agentRequest = Signal(int, str, object, float)        # worker thread -> GUI thread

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
        self._waiting: dict[int, list] = {}            # completion hcall -> callbacks, in order
        self._installs: dict[str, Callable] = {}       # attempt id -> callback (hcall 38)
        self._agent: dict[str, Callable] = {}          # request id -> callback (hcall 70)
        self._handlers: dict[int, Callable[[bytes], None]] = {
            HC_OPEN_URL: self._on_open_url,
            HC_LOCALE_DONE: lambda r: self._done(HC_LOCALE_DONE, 0, r),
            HC_LAUNCH_DONE: lambda r: self._done(HC_LAUNCH_DONE, 0, r),
            HC_STOP_DONE: lambda r: self._done(HC_STOP_DONE, 0, r),
            HC_INSTALL_DONE: self._on_install_done,
            HC_AGENT_DONE: self._on_agent_done,
        }
        self._agentRequest.connect(self._agent_slot)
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

    # -- host -> guest commands (gcal spec 3) --------------------------------------------
    def send_gm(self, op: int, *toks: str) -> bool:
        """One typed gcall through QEMU's `gm` line; False when the channel is closed or the
        message does not fit. QEMU validates it again."""
        if not self.ch.is_open:
            return False
        try:
            line = gm_line(op, *toks)
        except ValueError:
            return False
        self.ch.send(line)
        self.ch.flush()
        return True

    def _expect(self, hid: int, cb: Optional[Callable], timeout_s: float = 30.0) -> None:
        """Call `cb(status, strings)` for the next completion hcall `hid` (the guest answers
        these in order for one kind), or `cb(None, [])` after `timeout_s` without one."""
        if cb is None:
            return
        q = self._waiting.setdefault(hid, [])
        entry = [cb]
        q.append(entry)

        def expire() -> None:
            if entry in q:
                q.remove(entry)
                cb(None, [])
        QTimer.singleShot(int(timeout_s * 1000), self, expire)

    def _done(self, hid: int, count: int, raw: bytes) -> None:
        r = read_status_blob(raw, count)
        q = self._waiting.get(hid) or []
        if r is None:
            return
        if q:
            q.pop(0)[0](r[0], r[1])

    def open_url(self, url: str) -> bool:
        """Open an http(s) URL in the guest's browser (gcall 0x3f4 LaunchUrl: ACTION_VIEW, no
        reply). False when it is not a plain http/https URL or the channel is closed."""
        u = safe_url(url.strip())
        return bool(u) and self.send_gm(OP_LAUNCH_URL, s_tok(u))

    def launch(self, pkg: str, activity: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x3f3 LaunchActivity (reply hcall 40: status 0 = ok)."""
        if not (PKG_RE.match(pkg) and len(pkg) <= 200 and ACT_RE.match(activity)):
            return False
        if not self.send_gm(OP_LAUNCH_ACTIVITY, s_tok(pkg), s_tok(activity), s_tok("")):
            return False
        self._expect(HC_LAUNCH_DONE, lambda st, _s: cb and cb(st), 30.0)
        return True

    def stop_app(self, pkg: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x409 StopApp = force-stop (reply hcall 49)."""
        if not (PKG_RE.match(pkg) and len(pkg) <= 200):
            return False
        if not self.send_gm(OP_STOP_APP, s_tok(pkg)):
            return False
        self._expect(HC_STOP_DONE, lambda st, _s: cb and cb(st), 30.0)
        return True

    def set_locale(self, tag: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x3ea SetLocale (reply hcall 35: status 0 = changed)."""
        t = normalize_locale(tag)
        if not t or not self.send_gm(OP_SET_LOCALE, s_tok(t)):
            return False
        self._expect(HC_LOCALE_DONE, lambda st, _s: cb and cb(st), 30.0)
        return True

    def install_apk(self, rel_name: str, cb: Callable, timeout_s: float = 600.0) -> bool:
        """gcall 0x3ef InstallApk for `rel_name` under the guest's share. The reply is hcall 38
        `[i status][s apk][s error][s attemptId][s package]`, matched by the attempt id; `cb(status,
        error, package)` runs once, with status None when nothing came back in `timeout_s`."""
        attempt = uuid.uuid4().hex
        if not self.send_gm(OP_INSTALL_APK, s_tok(rel_name), s_tok(attempt), s_tok("openstacks")):
            return False
        self._installs[attempt] = cb

        def expire() -> None:
            c = self._installs.pop(attempt, None)
            if c is not None:
                c(None, "no answer from the guest", "")
        QTimer.singleShot(int(timeout_s * 1000), self, expire)
        return True

    def _on_install_done(self, raw: bytes) -> None:
        r = read_status_blob(raw, 4)
        if r is None:
            return
        st, (_apk, err, attempt, pkg) = r
        cb = self._installs.pop(attempt, None) if ATTEMPT_RE.match(attempt) else None
        if cb is not None:
            cb(st, err, pkg)

    def agent_transfer(self, op: int, request_id: str, json_text: str, cb: Callable,
                       timeout_s: float = 300.0) -> bool:
        """Tiramisu's BstCommandProcessor agent (gcall 0x419 import / 0x41a export, JSON). The
        reply is hcall 70 `[s requestId][s resultJson]`, matched by the request id; `cb(result
        dict or None)` runs once (None: no answer, or an answer that is not the expected JSON)."""
        if op not in (OP_AGENT_IMPORT, OP_AGENT_EXPORT) or not ATTEMPT_RE.match(request_id):
            return False
        if not self.send_gm(op, s_tok(request_id), s_tok(json_text)):
            return False
        self._agent[request_id] = cb

        def expire() -> None:
            c = self._agent.pop(request_id, None)
            if c is not None:
                c(None)
        QTimer.singleShot(int(timeout_s * 1000), self, expire)
        return True

    def _on_agent_done(self, raw: bytes) -> None:
        r = read_strings(raw, 0, 2)
        if r is None:
            return
        rid, res = r[1]
        cb = self._agent.pop(rid, None) if ATTEMPT_RE.match(rid) else None
        if cb is None:
            return
        try:
            d = json.loads(res)
        except ValueError:
            d = None
        cb(d if isinstance(d, dict) else None)

    def agent_blocking(self, op: int, request: dict) -> Optional[dict]:
        """For worker threads (transfer.py): send one agent request (gcall 0x419 / 0x41a) and
        wait for its result; None when the channel is closed, nothing came back in time, or the
        answer was not JSON. The channel itself is only touched on the GUI thread."""
        holder = {"ev": threading.Event(), "res": None}
        self._agentRequest.emit(op, json.dumps(request), holder, self.AGENT_TIMEOUT_S)
        holder["ev"].wait(self.AGENT_TIMEOUT_S + 15)
        return holder["res"]

    @Slot(int, str, object, float)
    def _agent_slot(self, op: int, text: str, holder: dict, timeout_s: float) -> None:
        def cb(d) -> None:
            holder["res"] = d
            holder["ev"].set()
        if not self.agent_transfer(op, uuid.uuid4().hex, text, cb, timeout_s):
            holder["ev"].set()
