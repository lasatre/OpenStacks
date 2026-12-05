"""Per-instance activity log: logs/<name>.activity.log, shown in the player's Activity tab.

What OpenStacks did for an instance (image download and patching, APK installs, root,
file transfer, screenshots, boot state), one timestamped line each.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from . import paths

# A guest app can make the player log as often as it likes (refused links, notifications...):
# at most LIMIT lines per WINDOW_S seconds per instance, the rest is counted in one line that is
# written when the window ends. Lines caused by the guest (guest=True) have their own bucket, so
# a flood from an app cannot hide what the user did (installs, imports, exports).
LIMIT = 60
WINDOW_S = 10.0
_win: dict = {}          # (name, guest) -> [window start, lines written, lines dropped, timer]
_lock = threading.Lock()


def path(name: str) -> Path:
    return paths.LOGS_DIR / f"{name}.activity.log"


def _report(key: tuple) -> None:
    """Window over: say how many lines were dropped (timer thread, or the next append)."""
    with _lock:
        w = _win.get(key)
        if w is None or not w[2]:
            return
        dropped, w[2], w[3] = w[2], 0, None
    append_raw(key[0], f"({dropped} more {'guest-caused ' if key[1] else ''}lines "
                       f"in the last {WINDOW_S:.0f} s were not logged)")


def _allowed(key: tuple, now: float) -> tuple[bool, int]:
    """(write this line?, dropped lines of the window that just ended). Caller holds _lock."""
    w = _win.get(key)
    if w is None or now - w[0] >= WINDOW_S:
        dropped = w[2] if w else 0
        _win[key] = [now, 1, 0, None]
        return True, dropped
    if w[1] >= LIMIT:
        w[2] += 1
        if w[3] is None:                  # report when the window ends, even if nothing follows
            t = threading.Timer(max(0.1, WINDOW_S - (now - w[0]) + 0.1), _report, (key,))
            t.daemon = True
            w[3] = t
            t.start()
        return False, 0
    w[1] += 1
    return True, 0


def append(name: str, text: str, guest: bool = False) -> None:
    key = (name, bool(guest))
    with _lock:
        ok, dropped = _allowed(key, time.monotonic())
    if not ok:
        return
    if dropped:
        append_raw(name, f"({dropped} more {'guest-caused ' if guest else ''}lines "
                         f"in the last {WINDOW_S:.0f} s were not logged)")
    append_raw(name, text)


def append_raw(name: str, text: str) -> None:
    try:
        p = path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            for line in str(text).splitlines() or [""]:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {line}\n")
    except OSError:
        pass
