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
import ipaddress
import re
import struct
import json
import sys
import threading
import time
import unicodedata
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
HC_VIBRATE = 30                  # i ms, s package: the guest's Vibrator (pad rumble)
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


def decode_h(line: str) -> Optional[tuple[int, Optional[bytes]]]:
    """`H <id> <base64>` from QEMU -> (hcall id, payload after the 8-byte header); `H <id> -`
    means the payload was too long to forward (payload None); else None."""
    p = line.split(" ")
    if len(p) not in (2, 3) or p[0] != "H" or not p[1].isdigit():
        return None
    if len(p) == 3 and p[2] == "-":
        return int(p[1]), None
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


def vibrate_ms(raw: bytes) -> Optional[int]:
    """hcall 30 OnVibrate `[i ms][s package]` -> the duration in ms (0 = cancel), or None when the
    message is malformed. Only the number is used; the package name is not kept."""
    r = read_strings(raw, ints=1, count=1)
    if r is None or r[0][0] > 0x7fffffff:
        return None
    return r[0][0]


def props_flag(text: str, key: str, default: bool = True) -> bool:
    """One 0/1 key of the props file the guest was started with (`bst.enable_gamepad_vibration=1`)."""
    for line in text.splitlines():
        k, _, v = line.partition("=")
        if k.strip() == key:
            return v.strip().strip('"') not in ("0", "false", "")
    return default


_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet")
HOST_MAX = 253


def _bad_char(ch: str) -> bool:
    """Controls, format characters (U+202E, U+200B...), any kind of space (U+00A0...),
    unassigned / private-use / surrogate code points and the backslash."""
    if ch == "\\":
        return True
    return unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp", "Cn", "Co", "Cs")


_NAT64_PREFIX = int(ipaddress.IPv6Address("64:ff9b::")) >> 32
_SIIT_PREFIX = int(ipaddress.IPv6Address("::ffff:0:0:0")) >> 32


def _private_ip(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        n = int(ip)
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif (n >> 32) == _NAT64_PREFIX:                   # 64:ff9b::/96 (NAT64): the IPv4 inside
            return _private_ip(str(ipaddress.IPv4Address(n & 0xffffffff)))
        elif (n >> 32) in (0, _SIIT_PREFIX):             # ::a.b.c.d and ::ffff:0:a.b.c.d: the IPv4 inside
            return _private_ip(str(ipaddress.IPv4Address(n & 0xffffffff)))
        elif (n >> 112) == 0x2002:                         # 2002::/16 (6to4): the IPv4 in bits 16..48
            return _private_ip(str(ipaddress.IPv4Address((n >> 80) & 0xffffffff)))
    # not globally routable: loopback, private, link-local, shared 100.64/10 (CGNAT), unspecified,
    # multicast, documentation and reserved ranges, site-local
    return bool(not ip.is_global or ip.is_loopback or ip.is_link_local or ip.is_unspecified
                or ip.is_multicast or getattr(ip, "is_site_local", False))


def url_check(url: str, allow_private: bool = False) -> tuple[Optional[dict], str]:
    """Judge an address a guest app (or the user) wants opened on the host. Returns
    (info, "") or (None, reason). info: `url` (the encoded address to open), `scheme`, `host`
    (the host as the browser will resolve it: lower case, punycode, with [] for IPv6),
    `hostport`, `rest` (path, query, fragment as the browser gets them).

    Refused: not http/https; no host; userinfo; a '%' or backslash in the authority (the browser
    and this parser must agree on the host); a host over 253 characters; format/control/space
    characters and backslashes anywhere; a non-ASCII host that is not IDNA-encodable; a bad port;
    unless `allow_private`: loopback / private / link-local / multicast hosts, `localhost` and
    local-network name suffixes, single-label names, numeric hosts that are not plain IPs."""
    from PySide6.QtCore import QUrl
    if not url or len(url) > URL_MAX:
        return None, "empty or too long"
    for ch in url:
        if _bad_char(ch):
            return None, "contains a control, space, format or backslash character"
    try:
        u = urlsplit(url)
        host_raw = u.hostname
        port = u.port
    except ValueError:
        return None, "not a valid address"
    if u.scheme not in ("http", "https"):
        return None, "not an http or https address"
    if not host_raw or "@" in u.netloc or "%" in u.netloc:
        return None, "no host, or credentials / escapes in the host"
    if port == 0:
        return None, "port 0"
    q = QUrl(url, QUrl.ParsingMode.StrictMode)
    if not q.isValid():
        return None, "not a valid address"
    host = q.host(QUrl.ComponentFormattingOption.FullyEncoded).lower()
    if q.host() == "" or not host or not host.isascii() or len(host) > HOST_MAX:
        return None, "host is empty, too long or not encodable"
    if host_raw.isascii() and host != host_raw.lower():
        return None, "the host is read differently by the parser and the browser"
    v6 = ":" in host
    if v6:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return None, "bad IPv6 address"
        host = f"[{host}]"
    else:
        if any(not lab or len(lab) > 63 for lab in host.rstrip(".").split(".")):
            return None, "bad host name"
        if not re.match(r"^[a-z0-9_.-]+$", host):
            return None, "bad character in the host"
    if not allow_private:
        bare = host.rstrip(".")          # a trailing dot is the same host: judge it without
        if _private_ip(bare):
            return None, "a local or private network address"
        if not v6:
            numericish = re.match(r"^[0-9a-fx.]+$", bare) and re.search(r"[0-9]", bare) and \
                not re.match(r"^[a-f]+(\.[a-f]+)*$", bare)
            try:
                ipaddress.ip_address(bare)
                is_ip = True
            except ValueError:
                is_ip = False
            if is_ip and host.endswith("."):
                return None, "an IP address with a trailing dot"
            if numericish and not is_ip and re.match(r"^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+))*$", bare):
                return None, "a numeric host that is not a plain IP address"
            if not is_ip and ("." not in bare or bare == "localhost"
                              or bare.endswith(_LOCAL_SUFFIXES)):
                return None, "a local network name"
    enc = bytes(q.toEncoded()).decode("ascii", "replace")
    if not enc.isascii() or not enc.lower().startswith(("http://", "https://")):
        return None, "not encodable"
    hostport = host + (f":{port}" if port else "")
    rest = enc.split("://", 1)[1]
    rest = rest[rest.index("/"):] if "/" in rest else ""
    return {"url": enc, "scheme": u.scheme, "host": host, "hostport": hostport, "rest": rest}, ""


def safe_url(url: str, allow_private: bool = False) -> Optional[str]:
    """The address to open, or None (see url_check)."""
    info, _why = url_check(url, allow_private)
    return info["url"] if info else None


def url_display(info: dict, rest_max: int = 160) -> tuple[str, str]:
    """(host line, address line) for the confirmation box: the host in full, punycode, on its
    own line; only the path is cut."""
    rest = info["rest"]
    if len(rest) > rest_max:
        rest = rest[:rest_max - 3] + "..."
    return info["hostport"], f"{info['scheme']}://{info['hostport']}{rest}"


PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")
ACT_RE = re.compile(r"^[A-Za-z0-9_.$]{1,300}$")
LOCALE_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{4})?-[A-Za-z]{2}$")
ATTEMPT_RE = re.compile(r"^[0-9a-f]{32}$")
TAG_RE = re.compile(r"^[0-9a-f]{1,32}$")
NOT_SENT = "not sent"          # install callback error text: QEMU refused it before the guest saw it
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

    ASK_GAP_S = 5.0           # at most one hcall 26 is looked at per this long
    REFUSE_FLASH_GAP_S = 30.0  # and a refusal is mentioned at most this often
    AGENT_TIMEOUT_S = 900.0   # one agent copy (a big file through the share)

    _agentRequest = Signal(int, str, object, float)        # worker thread -> GUI thread

    def __init__(self, inst, ch, parent=None, flash: Callable[[str], None] = None,
                 widget: Callable[[], object] = None, on_block: Callable[[], None] = None):
        super().__init__(parent)
        self.inst = inst
        self.ch = ch
        self._flash = flash or (lambda _m: None)
        self._widget = widget or (lambda: None)
        self._tz_sent = ""
        self._asking = False
        self._box = None
        self._on_block = on_block
        self._last_req = 0.0
        self._last_refuse_flash = 0.0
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
        if self._box is not None:
            self._box.close()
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
    # gcall opcode -> the completion hcall it waits for (QEMU's "E <op>": refused / dropped)
    _OP_REPLY = {OP_SET_LOCALE: HC_LOCALE_DONE, OP_INSTALL_APK: HC_INSTALL_DONE,
                 OP_LAUNCH_ACTIVITY: HC_LAUNCH_DONE, OP_STOP_APP: HC_STOP_DONE,
                 OP_AGENT_IMPORT: HC_AGENT_DONE, OP_AGENT_EXPORT: HC_AGENT_DONE}

    def _on_line(self, line: str) -> None:
        if line.startswith("E "):
            p = line.split(" ")
            if len(p) == 3 and p[1].isdigit():          # "E <op> <tag>": exactly that request
                self._fail_tag(int(p[1]), p[2])
            return
        if not line.startswith("H "):
            return
        d = decode_h(line)
        if d is None:
            return
        if d[1] is None:                 # too long to forward: whose answer it is cannot be told
            self._fail_if_alone(d[0])
            return
        fn = self._handlers.get(d[0])
        if fn is not None:
            try:
                fn(d[1])
            except Exception as e:      # a handler's bug must not take the channel's slot down
                print(f"[guestlink] hcall {d[0]} handler failed: {type(e).__name__}",
                      file=sys.stderr, flush=True)

    def _on_open_url(self, raw: Optional[bytes]) -> None:
        """hcall 26: an app asked for an address on the host. Never blocks the channel: the box
        is shown with open(), one at a time, with a gap, and refusals are rate-limited too."""
        mode = getattr(self.inst, "guest_links", "ask")
        now = time.monotonic()
        if raw is None or mode == "never" or self._asking or now - self._last_req < self.ASK_GAP_S:
            return                       # one request per gap, whatever it is: no flood
        self._last_req = now
        r = read_strings(raw, 0, 1)
        info, why = url_check(r[1][0]) if r else (None, "malformed request")
        if info is None:
            if now - self._last_refuse_flash >= self.REFUSE_FLASH_GAP_S:
                self._last_refuse_flash = now
                self._flash(f"an app asked to open an address on the host; refused ({why})")
            return
        self._ask_open(info)

    def _ask_open(self, info: dict) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox
        nl = chr(10)
        host, shown = url_display(info)
        box = QMessageBox(self._widget())
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Open in your browser?")
        box.setText(f"An app in {self.inst.name} wants to open a web address in your browser.")
        box.setInformativeText(f"Site (as the browser will see it):{nl}{host}{nl}{nl}"
                               f"Address:{nl}{shown}")
        box.setTextFormat(Qt.TextFormat.PlainText)
        opn = box.addButton("Open", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        never = box.addButton("Never for this instance", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._asking = True
        self._box = box
        box.finished.connect(lambda _r, b=box: self._asked(b, opn, never, info))
        box.open()

    def _asked(self, box, opn, never, info: dict) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        clicked = box.clickedButton()
        self._asking = False
        self._box = None
        self._last_req = time.monotonic()
        if clicked is opn:
            if QDesktopServices.openUrl(QUrl.fromEncoded(info["url"].encode("ascii"))):
                self._flash("opened a link from Android in your browser")
            else:
                self._flash("could not open the link in your browser")
        elif clicked is never:
            self._block_links()

    def _block_links(self) -> None:
        self.inst.guest_links = "never"
        if self._on_block is not None:
            self._on_block()
        self._flash("links from Android are blocked for this instance "
                    "(Settings > Links from Android)")

    def _fail_tag(self, op: int, tag: str) -> None:
        """QEMU refused or dropped the request tagged `tag` (before the guest saw it): fail exactly
        that one, nothing else."""
        hid = self._OP_REPLY.get(op)
        if hid is None or not TAG_RE.match(tag):
            return
        for entry in list(self._waiting.get(hid, [])):
            if entry[1] == tag:
                self._waiting[hid].remove(entry)
                entry[0](None, [])
                return
        cb = self._installs.pop(tag, None)
        if cb is not None:
            cb(None, NOT_SENT, "")
            return
        cb = self._agent.pop(tag, None)
        if cb is not None:
            cb(None)

    def _fail_if_alone(self, hid: int) -> None:
        """An answer for hcall `hid` was too long to forward. With one request of that kind waiting
        it is that one's (fail it now); with several it is not known whose it is, so they are left
        to their timeouts (failing all of them would give a later answer to the wrong one)."""
        n = len(self._waiting.get(hid, []))
        if hid == HC_INSTALL_DONE:
            n += len(self._installs)
        if hid == HC_AGENT_DONE:
            n += len(self._agent)
        if n == 1:
            self._fail_pending(hid)

    def _fail_pending(self, hid: int) -> None:
        """Fail everything that waits for hcall `hid`, now instead of at its timeout."""
        for entry in list(self._waiting.get(hid, [])):
            self._waiting[hid].remove(entry)
            entry[0](None, [])
        if hid == HC_INSTALL_DONE:
            for k in list(self._installs):
                self._installs.pop(k)(None, "the answer was too long to read", "")
        if hid == HC_AGENT_DONE:
            for k in list(self._agent):
                self._agent.pop(k)(None)

    # -- host -> guest commands (gcal spec 3) --------------------------------------------
    def send_gm(self, op: int, *toks: str, tag: str = "") -> bool:
        """One typed gcall through QEMU's `gm` line; False when the channel is closed or the
        message does not fit. QEMU validates it again."""
        if not self.ch.is_open:
            return False
        try:
            line = gm_line(op, *((["x" + tag] if tag else []) + list(toks)))
        except ValueError:
            return False
        self.ch.send(line)
        self.ch.flush()
        return True

    def _expect(self, hid: int, cb: Optional[Callable], timeout_s: float = 30.0,
                tag: str = "") -> None:
        """Call `cb(status, strings)` for the next completion hcall `hid` (the guest answers
        these in order for one kind), or `cb(None, [])` after `timeout_s` without one."""
        if cb is None:
            return
        q = self._waiting.setdefault(hid, [])
        entry = [cb, tag]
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
        u = safe_url(url.strip(), allow_private=True)    # the user's own choice: localhost is fine
        return bool(u) and self.send_gm(OP_LAUNCH_URL, s_tok(u))

    def launch(self, pkg: str, activity: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x3f3 LaunchActivity (reply hcall 40: status 0 = ok)."""
        if not (PKG_RE.fullmatch(pkg) and len(pkg) <= 200 and ACT_RE.match(activity)):
            return False
        tag = uuid.uuid4().hex[:16]
        if not self.send_gm(OP_LAUNCH_ACTIVITY, s_tok(pkg), s_tok(activity), s_tok(""), tag=tag):
            return False
        self._expect(HC_LAUNCH_DONE, lambda st, _s: cb and cb(st), 30.0, tag)
        return True

    def stop_app(self, pkg: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x409 StopApp = force-stop (reply hcall 49)."""
        if not (PKG_RE.fullmatch(pkg) and len(pkg) <= 200):
            return False
        tag = uuid.uuid4().hex[:16]
        if not self.send_gm(OP_STOP_APP, s_tok(pkg), tag=tag):
            return False
        self._expect(HC_STOP_DONE, lambda st, _s: cb and cb(st), 30.0, tag)
        return True

    def set_locale(self, tag: str, cb: Optional[Callable] = None) -> bool:
        """gcall 0x3ea SetLocale (reply hcall 35: status 0 = changed)."""
        t = normalize_locale(tag)
        tag = uuid.uuid4().hex[:16]
        if not t or not self.send_gm(OP_SET_LOCALE, s_tok(t), tag=tag):
            return False
        self._expect(HC_LOCALE_DONE, lambda st, _s: cb and cb(st), 30.0, tag)
        return True

    def install_apk(self, rel_name: str, cb: Callable, timeout_s: float = 600.0) -> bool:
        """gcall 0x3ef InstallApk for `rel_name` under the guest's share. The reply is hcall 38
        `[i status][s apk][s error][s attemptId][s package]`, matched by the attempt id; `cb(status,
        error, package)` runs once, with status None when nothing came back in `timeout_s`."""
        attempt = uuid.uuid4().hex
        self._installs[attempt] = cb               # registered first: an "E" can come back at once
        if not self.send_gm(OP_INSTALL_APK, s_tok(rel_name), s_tok(attempt), s_tok("openstacks"),
                            tag=attempt):
            self._installs.pop(attempt, None)
            return False

        def expire() -> None:
            c = self._installs.pop(attempt, None)
            if c is not None:
                c(None, "no answer from the guest", "")        # the guest may still be using the file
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
        self._agent[request_id] = cb
        if not self.send_gm(op, s_tok(request_id), s_tok(json_text), tag=request_id):
            self._agent.pop(request_id, None)
            return False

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
