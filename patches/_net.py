"""The one place every outbound request of OpenStacks goes through (NOTES 10aq).

Stdlib only, shared by the front-end (openstacks/netpolicy.py configures it from the settings) and
by the image patches, which run in the same process (`import _net` from the patches folder). A
request names the *feature* it belongs to; when that feature is switched off, or OpenStacks is
set to Offline, `urlopen` raises OfflineError("<feature> is turned off in Settings") before any
socket is touched.

    _net.check("images")                      # raises OfflineError when blocked
    _net.urlopen("images", req, timeout=60)   # check + urllib.request.urlopen
    _net.urlopen("hotfix", req, timeout=15, opener=my_opener)

Features: images (Android image downloads), controls (game controls from BlueStacks' cloud),
hotfix (app-fix rules and library), update (OpenStacks release check), thirdparty (Lawnchair,
Magisk, adb platform-tools).

Outside the app (a patch run from a script) the policy comes from the environment:
OST_NET_BLOCK=all | images,controls,...  (the app sets it too, for child processes).

Notes: patches record what they had to skip (note()), images.py stores the notes in the asset
manifest and the activity log.
"""
from __future__ import annotations

import os
import threading
import urllib.request

LABELS = {
    "images": "Android image download",
    "controls": "Game controls download",
    "hotfix": "App-fix data refresh",
    "update": "OpenStacks update check",
    "thirdparty": "Third-party downloads",
}


class OfflineError(OSError):
    """A request was refused by the network policy (not a network failure)."""


_lock = threading.Lock()
_offline = False
_blocked: set[str] = set()
_configured = False
_notes: list[str] = []


def _from_env() -> None:
    global _offline, _blocked
    v = os.environ.get("OST_NET_BLOCK", "").strip().lower()
    _offline = v == "all"
    _blocked = set() if _offline else {x.strip() for x in v.split(",") if x.strip()}


def configure(offline: bool, blocked=()) -> None:
    """Set the policy (the front-end calls this from the settings). `blocked`: features off."""
    global _offline, _blocked, _configured
    with _lock:
        _offline = bool(offline)
        _blocked = {b for b in blocked if b in LABELS}
        _configured = True
        os.environ["OST_NET_BLOCK"] = "all" if _offline else ",".join(sorted(_blocked))


def is_offline() -> bool:
    if not _configured:
        _from_env()
    return _offline


def allowed(feature: str) -> bool:
    if not _configured:
        _from_env()
    return not _offline and feature not in _blocked


def reason(feature: str) -> str:
    label = LABELS.get(feature, feature)
    return f"{label} is turned off in Settings" + (" (OpenStacks is set to Offline)"
                                                    if is_offline() else "")


def check(feature: str) -> None:
    if not allowed(feature):
        raise OfflineError(reason(feature))


def urlopen(feature: str, req, timeout=None, opener=None):
    """urllib's urlopen (or `opener.open`), after the policy check. The only direct caller."""
    check(feature)
    if opener is not None:
        return opener.open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


# -- what a patch had to skip ------------------------------------------------------------------
def note(text: str) -> None:
    """A patch records that it skipped something (e.g. "launcher swap skipped: offline")."""
    with _lock:
        if text not in _notes:
            _notes.append(text)


def take_notes() -> list[str]:
    with _lock:
        out = list(_notes)
        _notes.clear()
        return out
