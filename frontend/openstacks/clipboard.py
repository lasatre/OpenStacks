"""Shared clipboard between the host and one Android instance (NOTES 10ae,
docs/re/clipboard_spec.md).

Text only. Over the game-controls channel (controls/channel.py):

    here -> QEMU   clipmode <bits>      1 = host text may go to Android, 2 = Android text to the host
    here -> QEMU   clip <base64>        the host's text, already in the guest's encoding
    QEMU -> here   C <base64>           text an Android app copied (hcall 18)

Per-instance setting `clipboard`: both | to_android | to_host | off (default both, like
BlueStacks). Host -> Android only reaches the instance whose player tab / window is in front
(and the current text when it comes to the front), so an instance running in the background
never sees what is copied on the desktop meanwhile.

The pure parts (to_guest, from_guest, ClipState) have no Qt dependency; selftest checks them.
Clipboard text is never logged, only lengths.
"""
from __future__ import annotations

import base64
import re
import sys
import time
from typing import Callable, Optional

MODES = ("both", "to_android", "to_host", "off")
GUEST_CAP = 4000                  # HD-Player's cut; the guest copies 4 KiB of a message


def norm_mode(mode: object) -> str:
    return mode if mode in MODES else "both"


def mode_bits(mode: object) -> int:
    """clipmode value for QEMU: 1 = host -> Android, 2 = Android -> host."""
    m = norm_mode(mode)
    return (1 if m in ("both", "to_android") else 0) | (2 if m in ("both", "to_host") else 0)


def to_guest(text: str, cap: int = GUEST_CAP) -> bytes:
    """Host text -> what the guest's JNI wants (modified UTF-8): at most `cap` UTF-16 units
    (HD-Player's QString::left) and `cap` bytes, cut on a character boundary. Supplementary
    characters become two 3-byte surrogates (CESU-8), U+0000 is dropped. The cut never
    splits a character or a surrogate pair."""
    out = bytearray()
    units = 0
    for c in text.replace("\0", ""):
        o = ord(c)
        if o >= 0x10000:
            o -= 0x10000
            b = (chr(0xD800 + (o >> 10)) + chr(0xDC00 + (o & 0x3FF))).encode("utf-8", "surrogatepass")
            u = 2
        else:
            b = c.encode("utf-8", "surrogatepass")
            u = 1
        if units + u > cap or len(out) + len(b) > cap:
            break
        out += b
        units += u
    return bytes(out)


# a CESU-8 surrogate pair (two 3-byte sequences) -> the 4-byte UTF-8 it stands for
_PAIR = re.compile(rb"\xed([\xa0-\xaf])([\x80-\xbf])\xed([\xb0-\xbf])([\x80-\xbf])")


# a high surrogate left alone at the very end (the cut of a long text)
_TAIL_HIGH = re.compile(rb"\xed[\xa0-\xaf][\x80-\xbf]$")


def _join_pair(m: "re.Match[bytes]") -> bytes:
    hi = 0xD000 | ((m.group(1)[0] & 0x3F) << 6) | (m.group(2)[0] & 0x3F)
    lo = 0xD000 | ((m.group(3)[0] & 0x3F) << 6) | (m.group(4)[0] & 0x3F)
    return chr(0x10000 + ((hi - 0xD800) << 10) + (lo - 0xDC00)).encode("utf-8")


def from_guest(raw: bytes) -> str:
    """Guest text (modified UTF-8: C0 80 for NUL, CESU-8 surrogate pairs, or plain 4-byte
    UTF-8) -> str. Lenient: malformed bytes and stray surrogate halves become U+FFFD, NULs
    are dropped (a NUL would cut the text short on the host)."""
    raw = raw.replace(b"\xc0\x80", b"")
    raw = _PAIR.sub(_join_pair, raw)
    raw = _TAIL_HIGH.sub(b"", raw)            # the guest's 16351-unit cut can split a pair
    return raw.decode("utf-8", "replace").replace("\0", "")


def excluded_by_source(formats: list[str], read: Callable[[str], bytes]) -> bool:
    """True when the copy asks not to be recorded: password managers set these flags
    (Windows ExcludeClipboardContentFromMonitorProcessing / CanIncludeInClipboardHistory = 0,
    KDE x-kde-passwordManagerHint = secret, macOS ConcealedType)."""
    for f in formats:
        low = f.lower()
        if "excludeclipboardcontentfrommonitorprocessing" in low or "clipboard viewer ignore" in low:
            return True
        if "org.nspasteboard.concealedtype" in low:
            return True
        if "canincludeinclipboardhistory" in low:
            try:
                d = read(f)
            except Exception:
                d = b""
            if d and not any(d):
                return True
        if "x-kde-passwordmanagerhint" in low:
            try:
                if read(f).strip() == b"secret":
                    return True
            except Exception:
                pass
    return False


_EVER = [False]                           # process-wide: any host clipboard change since start


class ClipState:
    """The sharing rules for one instance, without Qt.

    `synced` is the text the guest is known to have (sent to it, or received from it): a
    host clipboard change to that text is not sent again, and text the guest just handed over
    does not bounce back (QClipboard::ownsClipboard() is unreliable on Wayland and some X11
    setups, so the text is compared too)."""

    GRACE_S = 2.0                         # a copy still counts this long after the tab left the front
    APPLY_EVERY_S = 0.2                   # the host clipboard is written at most this often

    def __init__(self, mode: str = "both"):
        self.mode = norm_mode(mode)
        self.synced: Optional[str] = None
        self.dirty = False                # ... and this instance hasn't synced it since
        self.last_active = float("-inf")  # monotonic time the instance was last in front

    @property
    def ever(self) -> bool:
        """The host clipboard changed since the app started (process-wide, see install_hook)."""
        return _EVER[0]

    def host_changed(self) -> None:
        """A dataChanged happened (whoever caused it)."""
        _EVER[0] = True
        self.dirty = True

    def connected(self) -> None:
        """The channel (re)opened: a (re)started guest has nothing yet. Only text copied since
        OpenStacks started is pushed to it, not whatever was on the clipboard before."""
        self.synced = None
        self.dirty = self.ever

    def guest_allowed(self, active: bool, now: float) -> bool:
        """Android -> host text is taken only while the instance is in front or just was: a
        background app must not overwrite (or flood) the host clipboard."""
        if active:
            self.last_active = now
        return self.to_host and now - self.last_active <= self.GRACE_S

    @property
    def to_android(self) -> bool:
        return bool(mode_bits(self.mode) & 1)

    @property
    def to_host(self) -> bool:
        return bool(mode_bits(self.mode) & 2)

    def host_text(self, text: str, *, active: bool, owns: bool = False,
                  excluded: bool = False, changed: bool = True) -> Optional[bytes]:
        """The host clipboard holds `text` (`changed`: it just changed; else the instance just
        came to the front or connected). The payload for `clip`, or None to send nothing."""
        if not (self.to_android and active and text) or excluded or text == self.synced:
            return None
        if not changed and not self.dirty:    # nothing copied since the app started / last sync
            return None
        if changed and owns:                  # we set it ourselves (text from an Android copy)
            return None
        payload = to_guest(text)
        if not payload:
            return None
        self.synced = text
        self.dirty = False
        return payload

    def guest_text(self, raw: bytes) -> Optional[str]:
        """Text from `C`: what to put on the host clipboard, or None."""
        if not self.to_host:
            return None
        text = from_guest(raw)
        if not text:
            return None
        self.synced = text
        return text


def _log(msg: str) -> None:
    print(f"[clipboard] {msg}", file=sys.stderr, flush=True)


_LAST_LOG: dict[str, float] = {}


def _log_limited(key: str, msg: str, every: float = 1.0) -> None:
    now = time.monotonic()
    if now - _LAST_LOG.get(key, -1e9) >= every:
        _LAST_LOG[key] = now
        _log(msg)


# -- Qt side -----------------------------------------------------------------------------------

from PySide6.QtCore import QObject, QTimer, Signal            # noqa: E402
from PySide6.QtGui import QClipboard, QGuiApplication          # noqa: E402


def _mark_changed() -> None:
    _EVER[0] = True


_HOOKED = [False]


def install_hook() -> None:
    """Start tracking host clipboard changes for the whole process (run_app does it at
    startup), so text copied before OpenStacks started is told apart from text copied later,
    whenever a player pane is created."""
    if not _HOOKED[0] and QGuiApplication.instance() is not None:
        _HOOKED[0] = True
        QGuiApplication.clipboard().dataChanged.connect(_mark_changed)


class ClipboardBridge(QObject):
    """One instance's end of the shared clipboard. `channel` is the controls InputChannel,
    `is_active()` says whether this instance's tab / window is the one in front."""

    message = Signal(str)

    def __init__(self, inst, channel, is_active: Callable[[], bool], parent=None):
        super().__init__(parent)
        self.inst = inst
        self.ch = channel
        self.is_active = is_active
        self.state = ClipState(getattr(inst, "clipboard", "both"))
        self._was_active = False
        self._cb = QGuiApplication.clipboard()
        self._cb.dataChanged.connect(self._host_changed)
        channel.connected.connect(self._on_connected)
        channel.line.connect(self._on_line)
        self._timer = QTimer(self, interval=250)       # focus-in: send what changed meanwhile
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._pending: Optional[bytes] = None            # newest Android text not yet applied
        self._last_apply = -1e9
        self._apply_timer = QTimer(self, singleShot=True)
        self._apply_timer.timeout.connect(self._apply_guest)

    def stop(self) -> None:
        """Nothing may touch the host clipboard after this."""
        self._timer.stop()
        self._apply_timer.stop()
        self._pending = None
        for sig, slot in ((self._cb.dataChanged, self._host_changed),
                          (self.ch.connected, self._on_connected),
                          (self.ch.line, self._on_line)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def set_mode(self, mode: str) -> None:
        self.state.mode = norm_mode(mode)
        if self.ch.is_open:
            self.ch.send(f"clipmode {mode_bits(self.state.mode)}")
            self.ch.flush()
        self._push(changed=False)               # turned on while in front: catch up

    # -- host -> Android
    def _on_connected(self) -> None:
        self.state.connected()
        self.ch.send(f"clipmode {mode_bits(self.state.mode)}")
        self.ch.flush()
        self._push(changed=False)

    def _tick(self) -> None:
        a = bool(self.is_active())
        if a:
            self.state.last_active = time.monotonic()    # start of the 2 s grace after leaving
        if a and not self._was_active:
            self._push(changed=False)
        self._was_active = a

    def _host_changed(self) -> None:
        self.state.host_changed()
        self._push(changed=True)

    def _push(self, changed: bool) -> None:
        if not (self.ch.is_open and self.state.to_android):
            return
        try:
            if not self.is_active():
                return
            md = self._cb.mimeData(QClipboard.Mode.Clipboard)
            if md is None or not md.hasText():
                return
            text = md.text()
            excluded = excluded_by_source(
                list(md.formats()), lambda f: bytes(md.data(f)))
            payload = self.state.host_text(
                text, active=True, owns=self._cb.ownsClipboard(), excluded=excluded,
                changed=changed)
        except Exception as e:                  # the clipboard can be busy / vanish
            _log(f"{self.inst.name}: reading the host clipboard failed ({type(e).__name__})")
            return
        if payload is None:
            return
        self.ch.send("clip " + base64.b64encode(payload).decode("ascii"))
        self.ch.flush()
        _log(f"{self.inst.name}: host -> Android, {len(text)} chars"
             f"{' (cut to %d bytes)' % len(payload) if len(payload) < len(text.encode('utf-8', 'surrogatepass')) else ''}")

    # -- Android -> host
    def _on_line(self, line: str) -> None:
        if not line.startswith("C "):
            return
        try:
            raw = base64.b64decode(line[2:], validate=True)
        except ValueError:
            return
        if not self.state.guest_allowed(bool(self.is_active()), time.monotonic()):
            if self.state.to_host:                # a background app copied: not applied
                _log_limited(self.inst.name + "/ignored",
                             f"{self.inst.name}: Android -> host, {len(raw)} bytes ignored (not in front)")
            return
        self._pending = raw                       # only the newest text is kept
        if not self._apply_timer.isActive():
            wait = ClipState.APPLY_EVERY_S - (time.monotonic() - self._last_apply)
            self._apply_timer.start(max(0, int(wait * 1000)))

    def _apply_guest(self) -> None:
        raw, self._pending = self._pending, None
        if raw is None:
            return
        self._last_apply = time.monotonic()
        text = self.state.guest_text(raw)
        if text is None:
            return
        _log(f"{self.inst.name}: Android -> host, {len(raw)} bytes")
        md = self._cb.mimeData(QClipboard.Mode.Clipboard)
        if md is not None and md.hasText() and md.text() == text:
            return                                # the host already has it
        self._cb.setText(text, QClipboard.Mode.Clipboard)
