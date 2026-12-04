"""Home screen rotation: back to the home rotation when the launcher returns (NOTES 10ag.1).

BlueStacks' patched WindowManager snaps the home screen back to landscape only while the
display's rotation mode is *locked* at the home rotation (docs: work/re_backlog/
orientation_spec.md). Apps on our images leave it otherwise: a game that switches the
mode to free (`accelerometer_rotation=1`, seen with CPU-Z on Android 13) keeps the last
rotation for the launcher, so the home screen stayed portrait after a portrait app.

The fix is HD-Player's own Rotate command, gcall 0x3ed SetPreferredOrientation
(`g 1005 <rot>` on the controls channel): the guest's BstCommandProcessor calls
`setBstProposedRotation(rot)`, which locks the mode at that rotation and updates the
display. It is sent once when the launcher comes to the front while the display is not at
the home rotation. The Rotate button sends the same command (no adb needed) and, pressed
while the launcher is in front, picks the home rotation itself.

Qt-free; the player feeds it the polled foreground package and display rotation.
"""
from __future__ import annotations

import time
from typing import Callable, Optional

# launchers OpenStacks images use (patches/all/10_debloat_lawnchair.py) and stock ones;
# the guest's own HOME resolution is added when the watch learns it
LAUNCHERS = frozenset({"app.lawnchair", "com.android.launcher3",
                       "com.google.android.apps.nexuslauncher"})
# Android 7's Lawnchair 1.2 ("ch.deletescape.lawnchair") is portrait-only at 240 dpi (NOTES
# 10r): it requests portrait and legitimately stays there, so it is left alone

RETRY_AFTER_S = 1.5        # still wrong after this long: one forced re-evaluation
ARMED_FOR_S = 6.0          # an activation is acted on at most this long after it


class HomeRotation:
    """send(line) queues a controls-channel line and flushes it; returns False when the
    channel is closed (nothing sent)."""

    def __init__(self, send: Callable[[str], bool], enabled: bool = True,
                 clock: Callable[[], float] = time.monotonic):
        self._send = send
        self.enabled = enabled
        self._clock = clock
        self.home_rot = 0                 # the panel's natural orientation
        self.launchers = set(LAUNCHERS)
        self.package = ""
        self.rotation: Optional[int] = None
        self._armed_at: Optional[float] = None
        self._sent_at: Optional[float] = None
        self._retried = False
        self.sent: list[str] = []         # what was sent (diagnostics, selftest)

    def is_launcher(self, pkg: str) -> bool:
        return pkg in self.launchers

    def on_home_package(self, pkg: str) -> None:
        if pkg and pkg not in ("ch.deletescape.lawnchair", "android"):   # "android" = ResolverActivity
            self.launchers.add(pkg)

    def on_poll(self, pkg: str, rot: int) -> None:
        """One poll of the guest: the foreground package and the display rotation, read
        together (rot -1 = unknown)."""
        was = self.is_launcher(self.package)
        self.package = pkg
        if rot >= 0:
            self.rotation = rot & 3
        if not self.is_launcher(pkg):
            self._armed_at = None
            return
        if not was:                       # the launcher came (back) to the front
            self._armed_at, self._sent_at, self._retried = self._clock(), None, False
        self._check()

    def _emit(self, rot: int) -> bool:
        line = f"g 1005 {rot & 3}"
        if self._send(line):
            self.sent.append(line)
            return True
        return False

    def _check(self) -> None:
        if not self.enabled or self._armed_at is None or self.rotation is None:
            return
        if not self.is_launcher(self.package):
            return
        now = self._clock()
        if now - self._armed_at > ARMED_FOR_S:
            self._armed_at = None
            return
        if self.rotation == self.home_rot:
            self._armed_at = None                 # right (again): done for this activation
            return
        if self._sent_at is None:
            if self._emit(self.home_rot):
                self._sent_at = now
        elif not self._retried and now - self._sent_at >= RETRY_AFTER_S:
            # the lock already held home_rot, so setUserRotation changed nothing and the
            # display was not re-evaluated: flip the lock away and back (the second wins)
            self._retried = True
            if self._emit(self.home_rot ^ 1):
                self._emit(self.home_rot)

    def rotate_pressed(self, target: int) -> bool:
        """The Rotate button. Pressed while the launcher is in front, the target becomes
        the home rotation (a deliberately portrait home stays portrait). True = sent."""
        if self.is_launcher(self.package):
            self.home_rot = target & 3
        self._armed_at = None
        return self._emit(target)
