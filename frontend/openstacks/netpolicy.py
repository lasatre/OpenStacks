"""Network policy of the front-end (NOTES 10aq): which online features may contact the internet.

The settings (GlobalSettings: offline, images_download, controls_download, online_refresh,
update_check, third_party_downloads) decide; `configure(g)` pushes them into patches/_net.py, the
one module that opens connections. Every `urlopen` in frontend/ and patches/ goes through
`urlopen(feature, ...)` here (= `_net.urlopen`), which raises OfflineError("<feature> is turned off
in Settings") when blocked. Callers that show a message use `friendly(exc)`.

Not covered on purpose: connections to 127.0.0.1 (adb, the QEMU monitor, VNC, the controls
channel) and `QDesktopServices.openUrl` (the user's own browser, started by a click).
"""
from __future__ import annotations

import sys

from . import paths

if str(paths.PATCH_DIR) not in sys.path:
    sys.path.insert(0, str(paths.PATCH_DIR))
import _net  # noqa: E402

OfflineError = _net.OfflineError
LABELS = _net.LABELS
urlopen = _net.urlopen
check = _net.check
allowed = _net.allowed
is_offline = _net.is_offline
note = _net.note
take_notes = _net.take_notes

# feature -> GlobalSettings field that switches it
SETTING = {
    "images": "images_download",
    "controls": "controls_download",
    "hotfix": "online_refresh",
    "update": "update_check",
    "thirdparty": "third_party_downloads",
}


_hold = False          # the first-launch setup is open and nothing has been chosen yet: offline
_last = None


def configure(g) -> None:
    """Apply GlobalSettings `g` (call after load and after every change of the settings)."""
    global _last
    _last = g
    blocked = [f for f, key in SETTING.items() if not getattr(g, key, True)]
    _net.configure(bool(getattr(g, "offline", False)) or _hold, blocked)


def hold(on: bool) -> None:
    """Until the first-launch setup is finished the app stays offline whatever the defaults say."""
    global _hold
    _hold = bool(on)
    if _last is not None:
        configure(_last)
    else:
        _net.configure(_hold, ())


def friendly(exc: BaseException) -> str:
    """One plain sentence for a UI message."""
    if isinstance(exc, OfflineError):
        return f"{exc}.\n\nTurn it on in Settings > Internet, or run the setup again."
    return str(exc)
