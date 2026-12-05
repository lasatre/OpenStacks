"""Player window size and position per instance (NOTES 10ag.3).

Kept in `<conf dir>/windows.json` (next to instances.conf, which is rewritten as a whole on
every save and stays for settings): one entry per instance name with the window's top-left
corner (Qt's device-independent pixels, the desktop's virtual coordinates), the height of the
Android screen area and whether the window was maximized. The height only: the width follows
from the guest's aspect, and a rotation keeps the height (PlayerWindow.fit_to_screen), so an
instance closed in portrait comes back at the same height in landscape.

Restoring never trusts the file: a corner that is on no current screen (monitor unplugged,
resolution or scale changed) puts the window back on the primary screen, and the size is
capped to the screen it lands on.
"""
from __future__ import annotations

import json
import os
from typing import Optional

from . import paths

FILE = paths.CONF_DIR / "windows.json"
MIN_H = 180                    # smallest screen area height restored
KEEP_VISIBLE = 120             # title bar point checked: x + KEEP_VISIBLE / 2


def load(path=None) -> dict:
    try:
        with open(path or FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get(name: str, path=None) -> Optional[dict]:
    e = load(path).get(name)
    if not isinstance(e, dict):
        return None
    try:
        return {"x": int(e["x"]), "y": int(e["y"]), "h": int(e["h"]),
                "max": bool(e.get("max", False))}
    except (KeyError, TypeError, ValueError):
        return None


def put(name: str, x: int, y: int, height: int, maximized: bool, path=None) -> None:
    """Write one instance's entry (atomic replace; a failure only loses the memory)."""
    p = path or FILE
    data = load(p)
    data[name] = {"x": int(x), "y": int(y), "h": int(height), "max": bool(maximized)}
    tmp = f"{p}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=1, sort_keys=True)
        os.replace(tmp, p)
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def screen_size(height: int, gw: int, gh: int) -> tuple[int, int]:
    """The screen area of the given height for a guest of gw x gh (as shown)."""
    height = max(MIN_H, height)
    return max(1, round(height * gw / max(gh, 1))), height


def place(entry: dict, gw: int, gh: int, chrome: tuple[int, int],
          screens: list[tuple[int, int, int, int]], primary: int = 0
          ) -> tuple[int, int, int, int]:
    """(frame x, frame y, screen area w, screen area h), device-independent px, for a saved
    entry: the screen area at the guest's aspect; `chrome` is what the window adds around it
    (frame, tabs, side bar, status bar). Placed on the screen (available geometry x, y, w, h)
    that holds the saved corner's title bar, else centred on the primary screen; the whole
    window capped to 90 % of that screen."""
    cw, ch = chrome
    sw, sh = screen_size(entry["h"], gw, gh)
    x, y = entry["x"], entry["y"]
    scr = None
    for s in screens:
        sx, sy, sww, shh = s
        # a point of the title bar near its left end must be on it
        if sx <= x + KEEP_VISIBLE // 2 < sx + sww and sy <= y + 10 < sy + shh:
            scr = s
            break
    centre = scr is None
    if scr is None:
        scr = screens[primary] if screens else (0, 0, 1600, 900)
    sx, sy, sww, shh = scr
    max_w, max_h = int(sww * 0.9) - cw, int(shh * 0.9) - ch
    if sw > max_w or sh > max_h:
        f = min(max_w / sw, max_h / sh)
        sw, sh = max(1, int(sw * f)), max(1, int(sh * f))
    w, h = sw + cw, sh + ch
    if centre:
        x, y = sx + (sww - w) // 2, sy + (shh - h) // 2
    else:                                         # keep it inside the screen it is on
        x = min(max(x, sx), sx + sww - w)
        y = min(max(y, sy), sy + shh - h)
    return x, y, sw, sh


def corrected_move(want: tuple[int, int], frame_pos: tuple[int, int],
                   last_move: tuple[int, int]) -> Optional[tuple[int, int]]:
    """Where to move() the window so its FRAME lands on `want`, given where the frame ended up
    (`frame_pos`) after the last move(`last_move`). None when it already is there.

    Saved positions are frame positions (frameGeometry). What move() takes depends on the
    platform: on Windows it is the frame, on X11 (KDE under Xwayland) the client area, so the
    window came back one title-bar height higher on every restart (NOTES 10ak.5). Instead of
    guessing the platform, measure where the frame landed and shift the next move by the
    difference; the same rule is right for both."""
    dx, dy = want[0] - frame_pos[0], want[1] - frame_pos[1]
    if dx == 0 and dy == 0:
        return None
    return last_move[0] + dx, last_move[1] + dy
