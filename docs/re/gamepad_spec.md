# BlueStacks 5 gamepad passthrough ("native gamepad") - RE spec

Issue #15, `docs/peripherals_plan.md` step 2, NOTES 10ac. How BlueStacks presents a host
controller to Android as a real input device, and how OpenStacks does the same. "[built]"
marks what was implemented and where it differs from the first plan.

Evidence (nothing of BlueStacks is shipped here, only what it does):
- **KO** = `bstinput.ko` from each image's `boot/bstmods/` (in the image's initramfs). Pie64 and
  Rvc64 (4.19.195) and Nougat64 (4.9.95) keep their symbols; Tiramisu64 (5.15.119) is partly
  stripped but has the same function names. Addresses are `.text` offsets in Pie64 unless
  marked. objdump only.
- **GJ** = `/system/lib64/libgcall_jni.so`, **HJ** = `/system/lib64/libhostcall_jni.so`,
  **CP** = `com.bluestacks.BstCommandProcessor.apk` (jadx), all from the Tiramisu64 image.
- **EXE** = `HD-Player.exe` 5.21.550 (base 0x140000000), objdump plus a string-to-VA script;
  .rdata VA = file offset + 0x140001200.
- Live: `getevent -lp/-lt`, `/proc/bus/input/devices`, `dumpsys input`, `Generic.kl`, `config.db`
  and a test app on Android13 (Tiramisu64) and Pie64 (section 6). BlueStacks itself was not
  run for this.

Tags: [C] confirmed in code, [I] inferred, [?] open, [L] observed live in OpenStacks.

## 0. Summary

- Android sees a pad as a **kernel input device created by `bstinput.ko`**, named
  `BlueStacks Virtual Gamepad` (slot 0) or `BlueStacks Virtual Gamepad<N>` (slots 1..3). It has
  bus/vendor/product 0, 12 buttons, two sticks, two analog triggers and a hat. Android maps it
  with `Generic.kl`. No uinput and no userspace daemon is involved.
- The host drives it with **bstinput message type 3** on the same `inp` vmsg service as touch.
  The message is 20 bytes: `{u32 3, u32 kind, u32 code, s32 value, u32 slot}`. Kind 0 is a key,
  1 is an axis, 2 creates or destroys the slot's device. Every key or axis message is followed
  in the guest by its own `SYN_REPORT`.
- **gcall 0x401 `SetGamepadState(bool)` does not create anything.** BstCommandProcessor turns it
  into a broadcast (`com.bluestacks.action.GAMEPAD_STATE`, extra `state`) for
  `com.bluestacks.consolemode/.GamepadStateReceiver`, BlueStacks' console-mode UI app. That app
  is not installed in any of our images. Sending it is optional and only for parity.
- HD-Player routes a pad either to the game-controls engine or **exclusively** to Android
  ("native mode"). The setting `bst.enable_native_gamepad` is 0 = off, 1 = always and 2 = auto
  (the default). In auto mode the guest tells the host, per foreground app, whether to use native
  mode through hcall 22 `SetAppConfigDbParams`, from `/data/downloads/config.db`
  `enableNativeGamePad`. [built] OpenStacks answers that hcall and acts on it (section 4.1).

## 1. Guest: `bstinput.ko` gamepad (InpGamepad.c)

### 1.1 Dispatch [C]

`inpOnReceive(cid, msg)` switches on `u32 msg[0]`. All four images send type 3 to
`inpGamepadDispatch`. Pie64: jump table `.rodata+0x18` -> `.text+0x25` -> `call
inpGamepadDispatch` at 0x30. Tiramisu64: `cmp $0x3,%eax; je 37 -> call inpGamepadDispatch`.
Nougat64 uses a jump table too.

### 1.2 Message layout, type 3 (20 bytes, little-endian) [C]

| off | type | field | notes |
|---|---|---|---|
| +0x00 | u32 | type = 3 | |
| +0x04 | u32 | kind | 0 = key (EV_KEY), 1 = axis (EV_ABS), 2 = create/destroy, other = only SYN |
| +0x08 | u32 | code | evdev KEY_*/BTN_* or ABS_* code (kinds 0, 1); ignored for kind 2 |
| +0x0c | s32 | value | kind 0: non-zero -> 1; kind 1: passed through; kind 2: 1 = create, else destroy |
| +0x10 | u32 | slot | 0..3 (`INP_GAMEPAD_MAX_DEVICES` = 4) |

`inpGamepadDispatch` (Pie64 0xfa0, 0x116 bytes; Tiramisu64 0x1240), reduced:

```
kind = msg[1]; slot = msg[4];
if (kind != 2 && g_inpGamepadDevice[slot] == NULL) { printk("Bluestacks Gamepad not yet created... returning!"); return 0; }
if (slot > 3) { printk("Gamepad Id is greater than INP_GAMEPAD_MAX_DEVICES ..."); return 0; }
switch (kind) {
case 0: input_event(dev, EV_KEY, code, value != 0); break;          /* 0xffe: setne %cl */
case 1: input_event(dev, EV_ABS, code, value); break;               /* 0x104a: esi=3 */
case 2: if (value == 1) { printk("Gamepad created with Id->%d"); inpGamepadInit(slot); return 0; }
        g_inpGamepadId = slot; printk("Gamepad destroy with Id->%d"); inpGamepadFini(); return 0;
}
input_event(dev, EV_SYN, SYN_REPORT, 0);                             /* 0xfe2: after every event */
```

Consequences for the host:
- **One event per message, each with its own SYN.** A stick move is two messages (X, Y), and
  Android sees them as two motion samples. HD-Player does the same.
- Pie64/Nougat64 test the device pointer before the slot range check, so a slot > 3 with kind
  0/1 reads past `g_inpGamepadDevice[4]` (into the name array). Tiramisu64 checks first
  (`cmp $0x4,%r8d; jae ud1`, which is a BUG() trap). **The host must never send slot > 3.**
- **A second create for a live slot leaks a device.** `inpGamepadInit` allocates and registers
  a new `input_dev` and overwrites the pointer without checking it, so Android sees two pads.
  Destroying a missing slot is harmless. The host must track which slots exist.
- `inpGamepadFini` with `g_inpGamepadId == -1` (module exit) unregisters all 4 slots. With an id
  set it unregisters that slot, then resets the id to -1.

### 1.3 The device `inpGamepadInit(slot)` creates [C]

Pie64 0xcf0. Tiramisu64 0xd70 has the same values with `inpGamepadSetupAbs` inlined.

| property | value | evidence |
|---|---|---|
| name | slot 0: `"BlueStacks Virtual Gamepad"` (inline movabs at 0xe57); slot n>0: `snprintf("BlueStacks Virtual Gamepad%u", n)`, e.g. `BlueStacks Virtual Gamepad1` | `.rodata.str1.1+0x117` |
| id (bus/vendor/product/version) | all 0, because `input_dev->id` is never written | no store to dev+0x18..0x1f |
| phys / uniq | none | |
| open/close | log-only stubs (`inpGamepadOpen` 0xc50, `inpGamepadClose` 0xc30) | |
| evbit | EV_SYN, EV_KEY, EV_ABS (`lock orb $0x1/$0x2/$0x8,0x28(dev)`) | |
| EV_FF | **none**: no rumble from Android | |
| keys (`xpad_common_btn`, .rodata 0x100) | BTN_A 0x130, BTN_B 0x131, BTN_X 0x133, BTN_Y 0x134, BTN_START 0x13b, BTN_SELECT 0x13a, BTN_THUMBL 0x13d, BTN_THUMBR 0x13e, BTN_TL 0x136, BTN_TR 0x137, BTN_TL2 0x138, BTN_TR2 0x139 | 12 keys; **no BTN_MODE (guide)** |
| sticks (`xPadAbs`, .rodata 0xf0: 0,1,2,5) | ABS_X, ABS_Y, ABS_Z, ABS_RZ: min -32768, max 32767, fuzz 16, flat 128 | `inpGamepadSetupAbs` 0xcb9: `mask 0x3f` |
| hat (`xpadAbsPad`, 0x10,0x11) | ABS_HAT0X, ABS_HAT0Y: -1..1, fuzz 0, flat 0 | 0xc96: `mask 0x30000` |
| triggers (`xpadAbsTriggers`, 0xa,0x9) | ABS_BRAKE (10), ABS_GAS (9): 0..255 | 0xcd9: `mask 0x600` |

This is the Linux `xpad` layout, except that the right stick is ABS_Z/ABS_RZ (not RX/RY) and
the triggers are ABS_BRAKE/ABS_GAS (not Z/RZ). Those are the codes Android's generic gamepad
layout expects.

Android mapping (live `/system/usr/keylayout/Generic.kl` on Android13; there is no
`BlueStacks_Virtual_Gamepad.kl` and no `Vendor_0000_Product_0000.kl`, so Generic.kl applies):

| evdev | Android |
|---|---|
| key 304/305/307/308 | BUTTON_A / B / X / Y |
| key 310/311 (TL/TR) | BUTTON_L1 / R1 |
| key 312/313 (TL2/TR2) | BUTTON_L2 / R2 |
| key 314/315 | BUTTON_SELECT / START |
| key 317/318 | BUTTON_THUMBL / THUMBR |
| axis 0x00/0x01 | AXIS_X / AXIS_Y (left stick) |
| axis 0x02/0x05 | AXIS_Z / AXIS_RZ (right stick) |
| axis 0x0a (ABS_BRAKE) | Android 13 Generic.kl: AXIS_LTRIGGER (InputReader also reports it as AXIS_BRAKE). Android 9: AXIS_BRAKE only [L] |
| axis 0x09 (ABS_GAS) | Android 13: AXIS_RTRIGGER (also AXIS_GAS). Android 9: AXIS_GAS only [L] |
| axis 0x10/0x11 | AXIS_HAT_X / AXIS_HAT_Y (D-pad; ViewRootImpl synthesises DPAD keys) |

The same tables are in all four modules: Nougat64 has the same `xpad_common_btn`/`xPadAbs`
bytes at .rodata 0x140/0x12c, Rvc64's code is byte-identical to Pie64's, and Tiramisu64 is
listed above.

## 2. gcall 0x401 SetGamepadState [C]

Host side, EXE `gcallSetGamepadStateRpc(bool)` at 0x1402a5930 (log string 0x140969f70):
`buf = gcalAlloc(12); buf = {u32 0x401, u32 12, u32 state}`. The third word is copied from the
spilled `cl`, so only its low byte is meaningful. Then the message is sent on the `gcal`
channel (0x1402a6910), which is the same path as 0x3fc/0x3fd.

Guest side:
- GJ `gcallDecode` case 0x401 (0x2bf46): `movzbl 0x8(%rbx),%edi; call
  gcallSetGamepadStateClbk`. Only the u8 at +8 is read.
- `gcallSetGamepadStateClbk` (0x223d0) posts a task to the thread pool, which runs
  `_gcallSetGamepadStateClbk(bool)` (0x1d520). That calls the Java static
  `setGamepadStateClbk(boolean)` through JNI (`CallStaticVoidMethod`).
- CP `BstCommandLoop.setGamepadStateClbk(boolean state)`:

```java
Intent i = new Intent(); i.setAction("com.bluestacks.action.GAMEPAD_STATE");
i.setComponent(new ComponentName("com.bluestacks.consolemode", "com.bluestacks.consolemode.GamepadStateReceiver"));
i.putExtra("state", state); context.sendBroadcastAsUser(i, Process.myUserHandle());
```

- There is no reply. Like every gcall it completes the parked `gcal` request.

`com.bluestacks.consolemode` is not installed on Android13 (`pm list packages`, and
/data/downloads has no copy). It is listed in config.db (§4.2), so BlueStacks downloads it on
demand. The reverse direction is hcall `OnConsoleModeStateChanged` (EXE
`hcallOnConsoleModeStateChangedClbk`, log 0x14096d4b0). **0x401 is a UI notification, not a
device hotplug: devices exist only through type-3 kind-2 messages.**

## 3. Host: HD-Player

### 3.1 Type-3 sender [C]

`inpSendGamepad(kind, code, value, slot)` at EXE 0x1402bcdf0:
`m = vmsgAlloc(inpCid, 0x14); m[0]=3; m[1]=kind; m[2]=code; m[3]=value; m[4]=slot;
vmsgSend(inpCid, m)`. `inpCid` (0x140af98f8) is the connection registered for service
`0x706e69` "inp" at 0x1402bcda0 (in/out 0x1000), the same connection as touch and keyboard.
Nine call sites, all described below.

### 3.2 Mode switch: `ImapSetGamepadMode(mode)` at 0x1402e4830 [C]

```
if (mode == mgr->nativeMode /*+0x280*/) return;           /* no change: nothing is sent */
log("ImapSetGamepadMode: {}", mode);
lock(mgr+0x60); mgr->padPointerMode/*+0x27a*/ = 0; mgr->native/*+0x27c*/ = mode; mgr->nativeMode/*+0x280*/ = mode;
for (slot = 0; slot < 4; slot++) inpSendGamepad(2, 0, mgr->native, slot);   /* 0x1402e4a16 */
unlock;
```

So HD-Player **creates or destroys all four slots together** on every mode change, whether or
not four pads are connected. `mgr` = `*0x140af9968` (the input-mapper manager of
kmm_controls.md). Other manager fields:
- +0x278: gamepad detection enabled (set by 0x1402e4820). With it off, gamepad events are
  dropped entirely (0x1402e9b56).
- +0x27a: the controls-mode "gamepad pointer mode" toggled by key 0x8e (Start); see
  kmm_controls.md.

Callers and what they pass:

| site | when | mode passed |
|---|---|---|
| 0x14005c799 | player start-up | `cfg = bst.enable_native_gamepad; cfg == 2 ? 0 : cfg` |
| 0x14006534c (fn 0x140065210) | per-app config applied (hcall 22, §4) | only if `cfg == 2`: `appNative && padCount > 0` |
| 0x1400d149a (fn 0x1400d13b0) | pad hotplug (count changed) | `appNative && padCount > 0` |
| 0x14003af6f (fn 0x14003ae70, [I] slot `plrGamepadDetectionToggle(bool on)`) | Settings: gamepad detection on/off | `on ? (cfg==2 ? appNative && padCount>0 : cfg) : unchanged`; sets mgr+0x278 = on |
| 0x14003b09f (fn 0x14003afb0, [I] slot `plrSetNativeGamepadMode(int)`) | Settings: native gamepad mode | `m==2 ? appNative && padCount>0 : m`, only if `bst.enable_gamepad_detection` |

`appNative` = global `*0x140af6950`+0x3a8 and `padCount` = +0x404 (the size of the pad vector
at 0x140acd010).

The two Settings slots and the hotplug handler also call `gcallSetGamepadStateRpc`:
- detection toggle: `SetGamepadState(on && resolvedMode != 0)`;
- mode change: `SetGamepadState(m != 0)`;
- hotplug, when the player is running (`*global == 3`) and 0x14033cd70 holds:
  `SetGamepadState(bst.enable_native_gamepad != 0)`, else `SetGamepadState(0)`.

On hotplug HD-Player also shows the "Gamepad detected" popup, once (global+0x400).
`bluestacks.conf` on this machine: `bst.enable_gamepad_detection="1"`,
`bst.enable_native_gamepad="2"`, `bst.enable_gamepad_vibration="1"`,
`bst.show_gamepad_detection_message="1"`.

The mode names in the slot column are inferred from the moc string table, where
`plrGamepadDetectionToggle`, `plrSetNativeGamepadMode` and `nativeGamepadMode` sit next to
each other at 0x14094da1b. The moc dispatcher calls these functions at 0x14015c258 and
0x14015c26b.

### 3.3 Routing: exclusive, no double input [C]

- Analog: `imapOnGamepadAnalog(slot, data)` at 0x1402e9890. If `mgr+0x27c` is set it calls
  `sendNativeGamepadAnalog` (0x1403048f0) and **nothing else**. Otherwise the data goes to
  pointer mode (0x140301540) or to the controls' gamepad handlers.
- Keys: in the key dispatcher, a gamepad-originated event (`flags & 0x800`) with
  `mgr+0x278 && mgr+0x27c` goes to `sendNativeGamepadKey` (0x140304a90) and then jumps to the
  end (0x1402e9b77 -> 0x1402e9cc7). Controls never see it.

### 3.4 Buttons: `sendNativeGamepadKey` at 0x140304a90 [C]

The input is the BlueStacks key name with an optional `.N` slot suffix (`GamepadA.2`; parsed by
0x140300520, default slot 0) and the down state (0x1402e93c0).
- `GamepadDpad*` becomes an axis on the hat: Up = (1, HAT0Y, -1), Down = (1, HAT0Y, +1),
  Left = (1, HAT0X, -1), Right = (1, HAT0X, +1). On release it sends value 0 (0x140304d88:
  `value = pressed * dir`).
- Every other name goes through the table built at 0x1402fd910 (ImapUtils.cpp) and is sent as
  `(0, code, pressed)` (0x140304e73). An unknown name logs "Couldn't find guest key for
  Gamepad key %s".

| BlueStacks name | evdev |
|---|---|
| GamepadA / B / X / Y | 0x130 / 0x131 / 0x133 / 0x134 |
| GamepadStart / GamepadBack | 0x13b / 0x13a |
| GamepadLeftThumb / RightThumb | 0x13d / 0x13e |
| GamepadLeftShoulder / RightShoulder | 0x136 / 0x137 |
| GamepadLTrigger / RTrigger | 0x138 / 0x139 (digital, see 3.5) |

### 3.5 Axes: `sendNativeGamepadAnalog(slot, s)` at 0x1403048f0 [C]

`s` is the raw XINPUT_GAMEPAD tail `{u8 LT, u8 RT, s16 LX, s16 LY, s16 RX, s16 RY}`. It is not
deadzoned (the float copies with deadzone at +0xc.. are for the controls).
- Slots > 3 are ignored.
- Per slot and per axis, the sender keeps a "last sent was non-zero" byte (0x140acfc58 +
  4*axis + slot). It **sends whenever the value is non-zero, and sends one 0 when the axis
  returns to 0**. There is no dedup, so a held stick is re-sent on every poll.

| field | message |
|---|---|
| LT | `(1, ABS_BRAKE, LT >= 128 ? 255 : 0)`: `movzbl; sar $7` on the byte, so the trigger is **binarised** |
| RT | `(1, ABS_GAS, RT >= 128 ? 255 : 0)` |
| LX | `(1, ABS_X, LX)` |
| LY | `(1, ABS_Y, -LY)` (XInput up is +; -(-32768) = 32768 exceeds max, unclamped) |
| RX | `(1, ABS_Z, RX)` |
| RY | `(1, ABS_RZ, -RY)` |

### 3.6 Polling and pad sources [C]

- `UiGamepadWinnt.cpp`. XInput is loaded dynamically (`xinput1_4.dll`, else `xinput9_1_0.dll`).
  `XInputGetState` -> 0x140afa7b0, `XInputSetState` -> 0x140afa7b8. DirectInput pads are
  enumerated too (`UiGamepadDinput`, "Enumerating Dinput device(s)...").
- A thread loop (0x14043ec60) runs `sleep_until(now + 16 ms)` (`add $0xf42400`), then calls each
  pad's `poll` (vtable 0x1409cbec8 slot 1 = 0x140442110 for XInput), which reads
  `XInputGetState(userIndex)` and runs 0x140442350. **The poll rate is about 62.5 Hz.**
- 0x140442350 diffs the button bits and posts key events:
  - XInput bit i (0..9, 12..15) maps to key 0x8a + i' (DpadUp, Down, Left, Right, Start, Back,
    LThumb, RThumb, LShoulder, RShoulder, A, B, X, Y = 0x8a..0x97, table at 0x1409cc360);
  - the triggers become keys 0xa0/0xa1 (+24 per slot) with the XInput threshold 30;
  - it then calls the analog callback (0x140afa768) with the raw struct every poll.
  - It skips the state when `wButtons & 0xc00` (bits XInput does not define) or
    `dwPacketNumber == 10000000`.
- The pad slot is the XInput user index (`this+8`).
- An 800 ms single-shot QTimer (0x140443f7e) debounces detection/hotplug.
- There is no `gamepad.db` in the 5.21.550 install and no string referencing one. The mapping
  is the fixed XInput layout above. DirectInput pads get one from their device properties [?].
- Vibration (`bst.enable_gamepad_vibration`, `XInputSetState`) is not driven by the controls
  engine (keymaps have no vibration points) but by the guest's Vibrator: hcall 30 `OnVibrate`
  `[i ms][s pkg]` -> while the duration lasts every pad's two motors are at 0xFFFF (a 16 ms loop at
  0x14043ec60, handler 0x1402dc3e0, which also needs `bst.enable_gamepad_detection`). [built,
  NOTES 10ai.2] The guest device has no EV_FF, so apps using the input framework's force feedback
  cannot rumble; only `Vibrator.vibrate()` reaches the pad (Android 9/11 images).

## 4. Per-app native flag: hcall 22 `SetAppConfigDbParams` [C]

### 4.1 Wire format (guest -> host on `hcal`)

HJ `hcallSetAppConfigDbParamsRpc(const char *pkg, bool macrosDisabled, bool showFeedbackPopup,
const char *mouseCursorStyle, bool nativeGamepad)` at 0x1f370. P and S are the string lengths
including the NUL:

| off | type | field |
|---|---|---|
| +0 | u32 | method = 22 (`movl $0x16`) |
| +4 | u32 | msglen = strlen(pkg) + strlen(style) + 0x1e |
| +8 | u32 | P |
| +0xc | char[P] | package |
| +0xc+P | u32 | macrosDisabled (low byte; upper bytes are stack garbage) |
| +0x10+P | u32 | showFeedbackPopup (low byte) |
| +0x14+P | u32 | S |
| +0x18+P | char[S] | mouseCursorStyle |
| +0x18+P+S | u32 | **nativeGamepad** (low byte) |

HD-Player `hcallSetAppConfigDbParamsClbk` (0x1402dcbb0) logs `"%s : package = %s,
macrosDisabled = %d, showFeedbackPopup = %d, mouseCursorStyle = %s, nativeGamepad = %d"` and
queues lambda 0x1402d75e0. That calls 0x140065210, which sets `appNative` (global+0x3a8) and,
in auto mode, calls `ImapSetGamepadMode(appNative && padCount > 0)`.

The guest sends it each time an activity comes to the front (hundreds of times in a normal
session). [built] `bst_vmsg.c` parses it, answers u32 0 at the start of the reply window (and
at +P like hcall 44) instead of the old reject, and forwards a change of (package, flag) to the
front-end as the line `N <0|1> <package>` (also re-sent when the front-end connects). The
reply is the first u32 of the out window, as for hcalls 7 and 24; the reject path wrote -1 at
out+P+4, so the caller read a stale word. [L] Both images log `hcal 22 ... package=<pkg>
nativeGamepad=0` for every app seen.

### 4.2 Source of the flag

`/data/downloads/config.db` is JSON (`{"packages":[{"pkgname", "rules":[...]}]}`) despite the
name. On Android13 it has 5222 packages and 167 rules with `"enableNativeGamePad": "true"`
(never "false"). Examples: com.mojang.minecraftpe, com.chucklefish.stardewvalley,
com.and.games505.TerrariaPaid, com.Psyonix.RL2D, com.ea.gp.apexlegendsmobilefps,
com.epicgames.fortnite*, com.bluestacks.consolemode. Free Fire, Brawl Stars, Standoff 2, CoD
Mobile and PUBG have no flag, so in auto mode they use game controls. The guest evaluates the
rules itself (the `oems`, `prodversion_gte` and image filters) and sends the result in hcall 22
[L]: Roblox's flagged rule lists `oems: nxt_mac2`, we serve `bst.oem=nxt`, and the guest sent
`nativeGamepad=0` for it. 121 of the 167 flagged rules match `nxt` or `*`. No flagged game is
installed in the test images, so the `1` case was only exercised by feeding an `N 1 <pkg>`
line to the front-end (section 6). `/data/downloads/.config_user.db` (a user-rules file with
one `GLMBRH` rule) is not writable from adb root on Android13.

## 5. OpenStacks implementation [built]

### 5.1 bst_vmsg.c

- **Control line** (front-end -> QEMU): `p <slot> <kind> <code> <value>`, the type-3 message as
  text. Slot 0..3 only (anything else is ignored), kind 0/1/2.
  - kind 2: `value != 0` marks the slot *wanted*; if the guest's `inp` session is settled it
    is created at once, never twice (the guest leaks a device on a second create). `value == 0`
    clears it and destroys a live device. QEMU answers each creation with the line `P <slot> 1`
    (the front-end then re-sends what it holds).
  - kind 0/1: dropped unless the slot is live. Keys are 0/1; axis values are clamped to what
    the device declares (sticks -32768..32767, triggers 0..255, hat -1..1) and only the eight
    declared axes are accepted, so nothing out of range reaches the guest.
- **Queue and the no-loss guarantee:** the 64-entry push queue is shared with touch. An axis
  update replaces a queued update of the same (slot, code) while only other axis updates sit
  behind it (the hat is never merged, so taps are kept); keys and create/destroy never reorder
  against it. Axis updates are accepted only while the queue holds fewer than 48 entries.
  A message that does not fit is not lost: QEMU keeps the last value the front-end asked for
  per (slot, key/axis) and the last value queued; whatever differs is "dirty" and is retried
  whenever a pop makes room (and on the next line from the front-end). So a drop can delay a
  value or swallow a tap that was both pressed and released while the queue was full, but it
  cannot leave a button or stick stuck. Create and destroy are state, not events: `gp_live`
  changes only when the message was really queued, and a pending one is retried the same way,
  so a drop can neither leak a device (second create) nor leave a pad dead, and a destroy that
  is pending when the front-end reconnects simply keeps the existing device.
- **Re-attach:** when `inp` attaches (module load, QEMU restart) the live set is forgotten and
  queued type-3 messages are purged; after 1 s (bstinput must register its receive callback
  first) every wanted slot is created again. When `inp` detaches the same reset happens. A
  guest reboot ends QEMU (`-no-reboot -no-shutdown` leaves it paused), so this is the path a
  restart takes.
- **Front-end disconnect** (`CHR_EVENT_CLOSED`): held values are zeroed (released first), then
  every live slot is destroyed and the wanted set cleared, so no phantom pad or held button
  stays. The settle delay uses the VM clock (a paused VM does not count it).
- **hcall 22:** section 4.1.
- gcall 0x401 is not sent (section 2: only the console-mode app listens).

### 5.2 Front-end (`controls/padnative.py`, `gamepad.py`, `engine.py`, `session.py`)

- **Mapping** (`padnative.values`, SDL GameController -> evdev; GUID-independent because SDL's
  database maps every pad to the Xbox layout):

| SDL | line |
|---|---|
| A, B, X, Y | key 304, 305, 307, 308 |
| LEFTSHOULDER, RIGHTSHOULDER | key 310, 311 |
| BACK, START | key 314, 315 |
| LEFTSTICK, RIGHTSTICK | key 317, 318 |
| GUIDE, MISC1, paddles, touchpad | not sent (the device has no BTN_MODE) |
| DPAD left/right, up/down | axis 16 (HAT0X), 17 (HAT0Y): -1 / 0 / +1 |
| LEFTX, LEFTY | axis 0, 1, raw -32768..32767 |
| RIGHTX, RIGHTY | axis 2 (ABS_Z), 5 (ABS_RZ), raw |
| TRIGGERLEFT | axis 10 (ABS_BRAKE) = v * 255 / 32767, and key 312 (BTN_TL2) from 30/255 |
| TRIGGERRIGHT | axis 9 (ABS_GAS), and key 313 (BTN_TR2) |

  - SDL's stick Y is already down-positive like Android's AXIS_Y, so nothing is negated
    (HD-Player negates because XInput's Y is up-positive).
  - Decisions: full analog triggers (HD-Player binarises to 0/255) plus the digital keys as it
    does; no host deadzone (raw values; the device's `flat 128` and Android's flat apply); only
    changed values are sent, no keep-alive; 16 ms tick (the engine's, same as HD-Player's poll).
  - Native routing does not depend on window focus (HD-Player's poll thread doesn't either);
    game-controls routing keeps its focus rule.
  - One owner of the pads per process (`gamepad.claim`): the player window gives them to the
    tab in front. With several instance tabs only the owner's engine reads the pads; an engine
    that loses them releases the pad keys its controls hold and zeroes then destroys its native
    slots, and the new owner creates its own. Without this every tab would send the same pad to
    its own guest.
- **Slots** (`NativePads`): one per connected pad, the lowest free of four, kept while the pad
  lives; a fifth pad is ignored. HD-Player creates all four at once on every mode change; here
  only connected pads exist, so Android reports the right controller count. On unplug the held
  keys/axes are released, then the slot is destroyed. SDL hot-plug is scanned about four times
  a second.
- **Setting** per instance (`gamepad=auto|controls|android` in instances.conf, Manager >
  Settings > Gamepad and the game-controls button's menu "Gamepad goes to"). The decision
  (`padnative.decide`, `Engine.update_route`) is exclusive:
  - Android: always native. Game controls: never.
  - Auto: native when the foreground app has `enableNativeGamePad` (hcall 22) **or** the loaded
    scheme has no gamepad binding (no `Gamepad*` key, no `GamepadStick`) or game controls are
    off. The second condition is an OpenStacks addition (BlueStacks' auto mode uses only the
    flag); without it a controller-native game that config.db doesn't list would get no pad.
    A scheme with gamepad bindings and no flag stays in game controls, as in BlueStacks.
  - It is re-evaluated when the foreground package, the scheme, the setting, an `N` line or the
    enabled state changes. Switching to native first releases every `Gamepad*` key and stick
    the controls hold; switching back destroys the devices after zeroing them.
  - The player shows it: the game-controls rail button's tooltip ("Gamepad: Android, 1
    connected"), a status/activity-log line on routing changes and pad hot-plug.
- Keyboard and mouse game controls keep working in native mode; only the pad is diverted.
- Channel reconnect (QEMU restart): the front-end forgets its slots and creates them again.

## 6. Verification [L]

Test hook (not used in normal runs): with `OST_VIRTUAL_PAD=<port>` the front-end opens an SDL2
virtual joystick (`SDL_JoystickAttachVirtual`, which SDL maps like an Xbox controller) and
takes scripted commands on that port (`controls/vpad_test.py`, driver `tools/gamepad_vpad.py`).
SDL state is per process, so the pad lives inside the real app and takes the real code path.
`tools/gamepad_tester` builds a small test app (lists controllers, held keys, axis values,
last events; no permissions).

- Both images: `getevent -lp` lists `BlueStacks Virtual Gamepad` with exactly the section 1.3
  keys and axes; `getevent -lt` shows the scripted events with the expected codes and values:
  A -> BTN_GAMEPAD, X -> BTN_NORTH, Y -> BTN_WEST, LB/RB -> BTN_TL/TR, Back/Start ->
  BTN_SELECT/START, stick clicks -> BTN_THUMBL/R, D-pad -> HAT0X/Y -1/0/1, stick down ->
  ABS_Y +32767, right stick -> ABS_Z/ABS_RZ, triggers -> ABS_BRAKE/ABS_GAS 0..255 with BTN_TL2/TR2.
  `dumpsys input` lists it as `KEYBOARD | GAMEPAD | JOYSTICK` (sources 0x1000511).
  The device disappears on unplug, on switching to game controls and when the front-end
  closes; dmesg shows equal numbers of creates and destroys (no leaked device).
- The test app sees the pad with all axes; held buttons and stick positions are reported
  (screenshots in the evidence folder).
- Android 13 only: the app-level `InputDevice` name is `Synaptics-<id>` (the image's framework
  renames it: the literal `Synaptics` is in `framework.jar`'s classes3.dex, not in services.jar
  or the native input libraries; the kernel, InputReader and `dumpsys input` keep
  `BlueStacks Virtual Gamepad`). Apps that match a pad by name or VID/PID (all 0) see an
  unknown generic pad, as on BlueStacks. Triggers arrive both as AXIS_BRAKE/GAS and
  AXIS_LTRIGGER/RTRIGGER (Generic.kl maps 0x0a/0x09 to LTRIGGER/RTRIGGER, InputReader adds
  BRAKE/GAS). Android 9 reports BRAKE/GAS only (games that support pads read both).
- Forced drops (VM paused with `stop`, 100+ pad messages, `cont`): "push queue full" appears
  at the 48 and 64 limits; afterwards the test app shows nothing held and every axis at 0 (the
  releases that were dropped were re-sent). With the front-end disconnecting while the queue is
  full and a new one connecting, the guest has one create and no second device, and A/LB/X that
  were held at the time are released.
- Two tabs (Android13 + Pie64 in one app, one pad): `getevent` shows input only on the tab that
  owns the pad, the other has no gamepad device; moving the ownership with a key held releases
  it on the old guest before its device is destroyed.
- Slots 0, 1 and 3 together: `BlueStacks Virtual Gamepad`, `...Gamepad1`, `...Gamepad3`; three
  creates of one slot give one device; slots 4, 7 and -1 and undeclared axes are ignored; axis
  values 99999 / 999 / 5 arrive as 32767 / 255 / 1.
- Routing on Android13 with a game that has a gamepad scheme (a Dpad bound to `LeftStick`) and
  no flag: Auto sends no type-3 frames, the controls produce touch events from the stick (touch
  device only in `getevent`); the setting Android reverses it. An `N 1` line for the foreground
  package switches Auto to Android, `N 0` back.
- A QEMU restart with the pad plugged in: the slot is created once, 1 s after `inp` attaches.

## 7. Open points

1. [?] A physical controller has not been tried (SDL's virtual joystick stands in; mapping for
   real hardware comes from SDL's database).
2. [?] A flagged game (hcall 22 with 1) was not available; the QEMU side parses the flag as in
   section 4.1 but only `0` was seen from the guest.
3. [C] Rumble: done through the guest's Vibrator (hcall 30, section 3.6); the guest device
   still has no EV_FF (a kernel-module limit). A physical pad is untested.
4. [?] The Guide button (no BTN_MODE on the device) is not sent.
5. [?] DirectInput pads in HD-Player (`UiGamepadDinput`): irrelevant here (SDL's database).
6. [I] The moc slot names for 0x14003ae70/0x14003afb0 are inferred from behaviour and adjacent
   moc strings.
7. [?] The condition at 0x14033cd70 in HD-Player's hotplug handler and the global state `== 3`
   were not identified.
8. [?] A reload of `bstinput` without restarting QEMU (the detach/attach path in 5.1) was not
   exercised; the module is in use by Android's input stack.
9. Nougat64 was not booted; its module has the same tables (section 1.3).
