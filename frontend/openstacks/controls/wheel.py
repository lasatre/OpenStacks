"""The mouse wheel on the native display when no game control uses it (NOTES 10ag.4).

BlueStacks scrolls Android with the wheel and zooms with Ctrl+wheel. The guest has no
scroll input on its touch device (bstinput carries touch frames only: type 2 / type 5), and
its "Bluestacks Mouse Device" (gcall 0x3f8/0x3fd, NativeCursor) would turn every click into a
mouse click with a pointer on screen. So, like BlueStacks' Scroll and MouseZoom controls
(docs/re/kmm_controls.md 3.13/3.14), the wheel becomes touch gestures:

- **wheel**: one finger at the cursor swipes `AMP` % of the view per notch (wheel down moves
  the finger up, i.e. the content down), more notches extend the swipe; at the end the finger
  rests `HOLD_S` before it lifts, so Android sees no fling and the scroll stops where the
  wheel did. Shift+wheel and a horizontal wheel (tilt) swipe sideways.
- **Ctrl+wheel**: two fingers on either side of the cursor spread apart (wheel up = zoom in)
  or pinch together, `ZOOM_AMP` % per notch, and lift `ZOOM_IDLE_S` after the last notch.

Positions are percent of the view as shown; QEMU applies the rotation. Qt-free (selftest).
"""
from __future__ import annotations

import math

AMP = 12.0              # % of the view per notch (a 900 px view: ~108 px, minus touch slop)
SPEED = 350.0           # % of the view per second while a swipe moves
HOLD_S = 0.10           # finger rests this long before lifting: no fling
PENDING_MAX = 300.0      # leftover distance kept for the next swipe (a few screens)
EDGE = 2.0              # fingers stay this far inside the view
ZOOM_AMP = 8.0          # change of the finger distance per notch, % of the view width
ZOOM_SPEED = 120.0
# Android's ScaleGestureDetector ignores spans below config_minScalingSpan (27 mm: about
# 255 px at 240 dpi, 16 % of a 1600 px wide view, 28 % of a 900 px one): start wide and
# never pinch below that, or a zoom out does nothing
ZOOM_START = 45.0       # initial finger distance
ZOOM_MIN = 30.0
ZOOM_IDLE_S = 0.25

CTRL, SHIFT, HORIZ = 1, 2, 4      # OST_WHEEL_* (gr_render.h): the W line's 4th field


def _step(cur: float, target: float, speed: float, dt: float) -> tuple[float, bool]:
    d = target - cur
    s = speed * dt
    if abs(d) <= s:
        return target, True
    return cur + math.copysign(s, d), False


class WheelGestures:
    """touch_down(x, y) -> id, touch_move(id, x, y), touch_up(id): the engine's contacts."""

    def __init__(self, touch_down, touch_move, touch_up):
        self._down, self._move, self._up = touch_down, touch_move, touch_up
        # swipe
        self.cid = 0
        self.axis = 1                 # 0 = x, 1 = y
        self.pos = [0.0, 0.0]
        self.target = 0.0
        self.rest_since = 0.0         # arrived at the target at this time (0 = moving)
        self.pending = 0.0            # signed distance the clamped swipe could not make
        self._cursor = (50.0, 50.0)
        # zoom
        self.zids = [0, 0]
        self.centre = (50.0, 50.0)
        self.dist = 0.0
        self.zoom_target = 0.0
        self.last_zoom = 0.0
        self._t = 0.0

    @property
    def active(self) -> bool:
        return bool(self.cid or self.zids[0])

    # -- input
    def on_wheel(self, delta: int, mods: int, x: float, y: float, now: float) -> None:
        if not delta:
            return
        notches = delta / 120.0
        if mods & CTRL and not mods & HORIZ:
            self._zoom(notches, x, y, now)
            return
        if self.zids[0]:
            return                    # a zoom is running: Ctrl was let go mid-gesture
        horiz = bool(mods & (HORIZ | SHIFT))
        # finger motion: vertical wheel up -> content up -> finger down (+y); a horizontal
        # tilt right (+) or Shift+wheel down (-) scrolls right -> finger left (-x)
        if mods & HORIZ:
            sign = -1.0 if delta > 0 else 1.0
        elif horiz:
            sign = 1.0 if delta > 0 else -1.0
        else:
            sign = 1.0 if delta > 0 else -1.0
        dist = min(100.0, abs(notches) * AMP)      # raw delta: no minimum per event
        axis = 0 if horiz else 1
        self._cursor = (x, y)
        if self.cid and self.axis == axis:
            if self.pending * sign < 0:
                self.pending = 0.0
            lo, hi = EDGE, 100.0 - EDGE
            want = self.target + sign * dist
            new = max(lo, min(hi, want))
            if want != new:               # clamped at the edge: the rest follows as a new swipe
                self.pending = max(-PENDING_MAX, min(PENDING_MAX,
                                                     self.pending + (want - new)))
            if new != self.target:        # a finger already waiting at the edge keeps waiting,
                self.target = new         # or a spin faster than HOLD_S would never lift it
                self.rest_since = 0.0
            return
        if self.cid:
            self.reset()
        self._begin(axis, sign, dist, x, y, now)

    def _begin(self, axis: int, sign: float, dist: float, x: float, y: float,
               now: float) -> None:
        dist = min(100.0 - 2 * EDGE, max(2.0, dist))   # the floor applies to a new gesture only
        self.pending = 0.0
        self.axis = axis
        start = [min(100.0 - EDGE, max(EDGE, x)), min(100.0 - EDGE, max(EDGE, y))]
        s = start[axis]
        if sign > 0 and s + dist > 100.0 - EDGE:      # no room: start further back
            s = max(EDGE, 100.0 - EDGE - dist)
        elif sign < 0 and s - dist < EDGE:
            s = min(100.0 - EDGE, EDGE + dist)
        start[axis] = s
        self.pos = start
        self.target = max(EDGE, min(100.0 - EDGE, s + sign * dist))
        self.rest_since = 0.0
        self._t = now
        self.cid = self._down(*self.pos)

    def _zoom(self, notches: float, x: float, y: float, now: float) -> None:
        if self.cid:
            self.reset()
        if not self.zids[0]:
            # room for the fingers around the cursor
            cx = min(100.0 - EDGE - ZOOM_START / 2, max(EDGE + ZOOM_START / 2, x))
            cy = min(100.0 - EDGE, max(EDGE, y))
            self.centre = (cx, cy)
            self.dist = self.zoom_target = ZOOM_START
            self._t = now
            self.zids = [self._down(cx - ZOOM_START / 2, cy), self._down(cx + ZOOM_START / 2, cy)]
            if not self.zids[0] or not self.zids[1]:
                self.reset()
                return
        cx = self.centre[0]
        room = 2 * min(cx - EDGE, 100.0 - EDGE - cx)
        self.zoom_target = max(ZOOM_MIN, min(room, self.zoom_target + notches * ZOOM_AMP))
        self.last_zoom = now

    # -- 16 ms tick
    def tick(self, now: float) -> None:
        dt = max(0.0, min(0.1, now - self._t)) if self._t else 0.016
        self._t = now
        if self.cid:
            if self.rest_since:
                if now - self.rest_since >= HOLD_S:
                    pend, axis = self.pending, self.axis
                    self.reset()
                    if pend:              # continue from the cursor with the leftover
                        sg = 1.0 if pend > 0 else -1.0
                        used = min(100.0 - 2 * EDGE, abs(pend))
                        self._begin(axis, sg, used, *self._cursor, now)
                        self.pending = sg * (abs(pend) - used)   # still more to go: carried on
                return
            v, arrived = _step(self.pos[self.axis], self.target, SPEED, dt)
            self.pos[self.axis] = v
            self._move(self.cid, *self.pos)
            if arrived:
                self.rest_since = now
        if self.zids[0]:
            if abs(self.dist - self.zoom_target) > 1e-6:
                self.dist, _ = _step(self.dist, self.zoom_target, ZOOM_SPEED, dt)
                cx, cy = self.centre
                self._move(self.zids[0], cx - self.dist / 2, cy)
                self._move(self.zids[1], cx + self.dist / 2, cy)
            elif now - self.last_zoom >= ZOOM_IDLE_S:
                self.reset()

    def reset(self) -> None:
        """Lift every finger (also what release_all calls: the engine forgets the ids)."""
        if self.cid:
            self._up(self.cid)
            self.cid = 0
        self.pending = 0.0
        for i in self.zids:
            if i:
                self._up(i)
        self.zids = [0, 0]
        self.rest_since = 0.0

    def forget(self) -> None:
        """The engine released every contact itself (release_all): drop the ids."""
        self.cid = 0
        self.zids = [0, 0]
        self.rest_since = 0.0
