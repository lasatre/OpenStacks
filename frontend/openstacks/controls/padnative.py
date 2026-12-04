"""Gamepads as real Android controllers (docs/re/gamepad_spec.md, NOTES 10ac).

BlueStacks' guest kernel module (bstinput) creates a "BlueStacks Virtual Gamepad" input
device per slot (0..3) when the host asks, and the host then feeds it evdev events. QEMU
turns the control-channel line `p <slot> <kind> <code> <value>` into those messages
(kind 0 = key, 1 = axis, 2 = create (value 1) / destroy (0) the slot's device).

This module holds the pure parts, with no Qt and no SDL, so selftest can run them:

- `values()`: one pad's SDL GameController state -> the evdev (kind, code) -> value table;
- `NativePads`: slot assignment (stable per pad, lowest free of 4), hot-plug create /
  destroy, and "only what changed" output;
- `decide()`: whether the pads go to Android or to the game controls (exclusive, never both).
"""
from __future__ import annotations

from typing import Callable, Optional

SLOTS = 4                            # INP_GAMEPAD_MAX_DEVICES; a slot above 3 is out of bounds in the guest

KEY, ABS, DEV = 0, 1, 2              # bstinput type 3 kinds

# SDL_GameControllerButton -> evdev key (the Linux xpad layout the guest device declares)
BUTTON_KEYS = {0: 304, 1: 305, 2: 307, 3: 308,       # A B X Y (BTN_A, BTN_B, BTN_X, BTN_Y)
               4: 314, 6: 315,                       # BACK -> BTN_SELECT, START -> BTN_START
               7: 317, 8: 318,                       # LEFTSTICK / RIGHTSTICK -> BTN_THUMBL / R
               9: 310, 10: 311}                      # LEFTSHOULDER / RIGHTSHOULDER -> BTN_TL / TR
# GUIDE (5), MISC1, paddles, touchpad: the device has no BTN_MODE; not sent. GUIDE becomes
# Android Home instead, through the player's navigation path (guide_edge, NOTES 10af.5)
GUIDE = 5
DPAD_UP, DPAD_DOWN, DPAD_LEFT, DPAD_RIGHT = 11, 12, 13, 14
BTN_TL2, BTN_TR2 = 312, 313          # the digital triggers HD-Player sends next to the axes
ABS_X, ABS_Y, ABS_Z, ABS_RZ = 0, 1, 2, 5
ABS_GAS, ABS_BRAKE = 9, 10           # right / left trigger
ABS_HAT0X, ABS_HAT0Y = 16, 17
TRIGGER_KEY_AT = 30                  # of 255: HD-Player's XInput trigger threshold

# SDL_GameControllerAxis indices
_LX, _LY, _RX, _RY, _LT, _RT = range(6)


def _trigger(v: int) -> int:
    return max(0, min(255, int(v) * 255 // 32767))


def _hat(neg: bool, pos: bool) -> int:
    return (1 if pos else 0) - (1 if neg else 0)


def values(buttons, axes) -> dict[tuple[int, int], int]:
    """SDL state of one pad (buttons[0..14] 0/1, axes[0..5] raw int16) -> {(kind, code): value}.

    SDL's stick Y is already down-positive like Android's AXIS_Y, so (unlike HD-Player,
    which gets XInput's up-positive Y) nothing is negated. The triggers go out analog
    (0..255) as well as digital (BTN_TL2/TR2), the sticks raw: the device's own flat and
    fuzz and Android's InputDevice ranges do the deadzone."""
    out: dict[tuple[int, int], int] = {}
    for b, code in BUTTON_KEYS.items():
        out[(KEY, code)] = 1 if buttons[b] else 0
    lt, rt = _trigger(axes[_LT]), _trigger(axes[_RT])
    out[(KEY, BTN_TL2)] = 1 if lt >= TRIGGER_KEY_AT else 0
    out[(KEY, BTN_TR2)] = 1 if rt >= TRIGGER_KEY_AT else 0
    out[(ABS, ABS_BRAKE)] = lt
    out[(ABS, ABS_GAS)] = rt
    out[(ABS, ABS_X)] = max(-32768, min(32767, int(axes[_LX])))
    out[(ABS, ABS_Y)] = max(-32768, min(32767, int(axes[_LY])))
    out[(ABS, ABS_Z)] = max(-32768, min(32767, int(axes[_RX])))
    out[(ABS, ABS_RZ)] = max(-32768, min(32767, int(axes[_RY])))
    out[(ABS, ABS_HAT0X)] = _hat(buttons[DPAD_LEFT], buttons[DPAD_RIGHT])
    out[(ABS, ABS_HAT0Y)] = _hat(buttons[DPAD_UP], buttons[DPAD_DOWN])
    return out


def guide_edge(prev: Optional[bool], down: bool) -> bool:
    """True once per Guide press: `prev` is the state seen on the previous tick, None when
    the pad was not observed yet (a Guide already held when the pads start going to
    Android, or when the pad appears, does not count)."""
    return prev is False and down


def line(slot: int, kind: int, code: int, value: int) -> str:
    return f"p {slot} {kind} {code} {value}"


class NativePads:
    """Pads -> Android. `send(text)` queues one control-channel line."""

    def __init__(self, send: Callable[[str], None]):
        self.send = send
        self.slots: dict[int, int] = {}      # pad id -> slot (devices that exist or are being created)
        self.sent: dict[int, dict] = {}      # slot -> {(kind, code): last value sent}

    def free_slot(self) -> Optional[int]:
        used = set(self.slots.values())
        return next((s for s in range(SLOTS) if s not in used), None)

    def attach(self, pad: int) -> Optional[int]:
        """A pad appeared (or the routing went native): create its device. Never twice for
        one pad (a second create for a live slot leaks a device in the guest); a fifth pad
        has no slot and is ignored."""
        if pad in self.slots:
            return self.slots[pad]
        slot = self.free_slot()
        if slot is None:
            return None
        self.slots[pad] = slot
        self.sent[slot] = {}
        self.send(line(slot, DEV, 0, 1))
        return slot

    def detach(self, pad: int) -> None:
        """The pad went away (or the routing left native): release what it holds, then
        destroy the device, so Android never sees a stuck button or a phantom pad."""
        slot = self.slots.pop(pad, None)
        if slot is None:
            return
        for (kind, code), v in sorted(self.sent.pop(slot, {}).items()):
            if v:
                self.send(line(slot, kind, code, 0))
        self.send(line(slot, DEV, 0, 0))

    def update(self, pad: int, buttons, axes) -> int:
        """Send the fields of this pad's state that changed. Returns the number of lines."""
        slot = self.slots.get(pad)
        if slot is None:
            return 0
        last = self.sent[slot]
        n = 0
        for (kind, code), v in values(buttons, axes).items():
            if last.get((kind, code), 0) != v:
                last[(kind, code)] = v
                self.send(line(slot, kind, code, v))
                n += 1
        return n

    def resync(self, slot: Optional[int] = None) -> None:
        """The guest re-created the device (QEMU `P <slot> 1`) or the channel reconnected:
        what we think it holds is gone, so the next update re-sends every non-zero field."""
        for s in ([slot] if slot is not None else list(self.sent)):
            if s in self.sent:
                self.sent[s] = {}

    def forget(self) -> None:
        """The channel dropped: QEMU destroyed every device. Forget them; attach() again."""
        self.slots.clear()
        self.sent.clear()

    def detach_all(self) -> None:
        for pad in list(self.slots):
            self.detach(pad)


# ---------------------------------------------------------------------------- routing
GAMEPAD_AUTO, GAMEPAD_CONTROLS, GAMEPAD_ANDROID = "auto", "controls", "android"
GAMEPAD_MODES = (GAMEPAD_AUTO, GAMEPAD_CONTROLS, GAMEPAD_ANDROID)
GAMEPAD_LABELS = {GAMEPAD_AUTO: "Auto", GAMEPAD_CONTROLS: "Game controls",
                  GAMEPAD_ANDROID: "Android"}


def has_gamepad_bindings(controls) -> bool:
    """Does the loaded scheme use the gamepad at all (a Gamepad* key or a stick)?"""
    for c in controls:
        if getattr(c, "stick", ""):
            return True
        if any(n.startswith("Gamepad") for n in c.bound_names()):
            return True
    return False


def decide(setting: str, app_native: bool, scheme_uses_pad: bool) -> bool:
    """True = the pads go to Android, False = to the game controls. Exclusive.

    Android / Game controls force it. Auto: native when the foreground app is flagged
    `enableNativeGamePad` in BlueStacks' config.db (hcall 22; HD-Player's whole auto mode),
    or - an OpenStacks addition - when the loaded scheme has nothing bound to a pad, so a
    controller-native game missing from config.db still gets its pad. A scheme with gamepad
    bindings and no flag stays in game controls, as in BlueStacks."""
    if setting == GAMEPAD_ANDROID:
        return True
    if setting == GAMEPAD_CONTROLS:
        return False
    return bool(app_native) or not scheme_uses_pad


def describe(setting: str, native: bool, pads: int) -> str:
    where = "Android" if native else "game controls"
    how = "" if setting == GAMEPAD_AUTO else " (fixed)"
    if not pads:
        return f"Gamepad: {where}{how}, none connected"
    return f"Gamepad: {where}{how}, {pads} connected"
