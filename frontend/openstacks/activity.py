"""Per-instance activity log: logs/<name>.activity.log, shown in the player's Activity tab.

What OpenStacks did for an instance (image download and patching, APK installs, root,
file transfer, screenshots, boot state), one timestamped line each.
"""
from __future__ import annotations

import time
from pathlib import Path

from . import paths

# A guest app can make the player log as often as it likes (refused links, failed installs...):
# at most LIMIT lines per WINDOW_S seconds per instance, the rest is counted in one line.
LIMIT = 60
WINDOW_S = 10.0
_win: dict = {}          # name -> [window start, lines written, lines dropped]


def path(name: str) -> Path:
    return paths.LOGS_DIR / f"{name}.activity.log"


def _allowed(name: str, now: float) -> tuple[bool, int]:
    """(write this line?, dropped lines to report first)."""
    w = _win.get(name)
    if w is None or now - w[0] >= WINDOW_S:
        dropped = w[2] if w else 0
        _win[name] = [now, 1, 0]
        return True, dropped
    if w[1] >= LIMIT:
        w[2] += 1
        return False, 0
    w[1] += 1
    return True, 0


def append(name: str, text: str) -> None:
    ok, dropped = _allowed(name, time.monotonic())
    if not ok:
        return
    if dropped:
        append_raw(name, f"({dropped} more lines in the last {WINDOW_S:.0f} s were not logged)")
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
