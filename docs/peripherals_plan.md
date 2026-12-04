# Peripherals: microphone, camera, gamepad, storage, other input (issue #15)

Goal: the host's devices work inside Android the way BlueStacks provides them, on Windows and
Linux. The report asks for the microphone (Gemini / Google voice search), USB storage,
gamepads and "input devices" in general.

The guiding rule is the same as for the rest of OpenStacks: use BlueStacks' own guest-side
paths, which the images already contain, and implement the host side in QEMU. Generic QEMU USB
passthrough is a fallback, not the plan. The BlueStacks kernels and HALs expect their
paravirtual devices, and passthrough takes the device away from the host.

## What exists today

| device | guest side (BlueStacks image) | OpenStacks host side |
|---|---|---|
| speaker | `bstaudio` PCI device, playback ring | done (`bst_audio.c` -> QEMU audiodev) |
| microphone | `bstaudio` capture ring (ops 8/0xa/0xb/0xc, event 13, `+0x1000` ring) | capture starts, but **delivers silence** (`bst_audio.c` "no capture source yet") |
| camera | `bstcamera` PCI device 1002:B574 -> V4L2 `/dev/video0`, per-image camera HAL; HD-Player captures with Qt Multimedia | done (NOTES 10ad): `bst_camera.c` + `camera.py`, per-instance Camera setting (off by default), indicator |
| keyboard / mouse / touch | `bstinput` over bstvmsg (`inpOnReceive` types 0 kbd, 1 IME, 2 touch, 5 multi-touch) | done |
| gamepad (as a gamepad) | `bstinput` type 3 "gamepad"; gcall 0x401 `SetGamepadState` | done (NOTES 10ac): pads reach Android as `BlueStacks Virtual Gamepad` devices, or drive game controls, per instance setting |
| files / storage | vboxsf.ko (VirtualBox shared folders); gcall 0x3f5 `ImportFiles` / 0x3f6 `ExportFiles` | shared folder at `/mnt/windows/BstSharedFolder` (vmmdev VBoxSharedFolders service); Import/Export through it, adb as the fallback (NOTES 10ab) |
| clipboard | gcall 0x3f9 `SetClipboardText` (host -> guest); hcall 18 `SetClipboardText` from ClipboardService (guest -> host) | done (NOTES 10ae, `docs/re/clipboard_spec.md`): `clipboard.py` bridge over the controls channel, per-instance Clipboard setting (default both ways), host text only to the instance in front |

## Plan, in order of value

### 1. Microphone (the reported bug)
**Landed (branch peripherals-mic, NOTES 10aa):** items 1-3 are done on Windows: capture through the audiodev input voice (open only between ops 0xb and 0xc, silence watchdog if it stalls), `mic` / `capture-active` / `capture-sessions` QOM properties, per-instance `microphone` setting (default off, applied live with or without a player window), player rail button, indicator and tab marker, dsound no longer blocks start-up on a PC without a recording device. Verified on Android 13 and 9 with AudioRecord (tone, TTS speech) and Google app voice search on Android 13. Not verified: Gemini voice input (no Gemini app on the images), Linux `pa` (built, not live-tested), the no-recording-device path (reasoned from source). The original plan text follows.

1. **Host capture:** open the QEMU audiodev input voice (`AUD_open_in`) in `bst_audio.c` with
   the rate, bits and channels from capture config (op 0xa). Fill the capture ring
   (`+0x1000`) in periods, bump the completed-periods counter (`+0x800`) and raise event 13,
   the way the silence generator does now. Silence stays the fallback when no input exists.
2. **Backends:** Windows `dsound` (already used for playback) or `wasapi` if the QEMU build
   has it; Linux `pa`/`pipewire` (the AppImage already sets `PULSE_SERVER` and
   `XDG_RUNTIME_DIR` in `qemu_engine.py`). The audiodev line needs `in.*` options;
   check that the existing `-audiodev` enables input.
3. **Privacy:** a per-instance "Microphone" setting (off / on), off by default. Capture opens
   only while the guest records (ops 0xb..0xc), and the player shows a "mic in use"
   indicator. On Windows, the OS microphone permission for desktop apps applies.
4. **Verify:** Gemini and Google voice search, plus `arecord`/a recorder app on Pie64 and
   Tiramisu64. Check the period size against Android's AudioFlinger buffer so there is no
   underrun.

### 2. Gamepad as a real Android controller
Many games and emulators read controllers directly. Before this, a pad only drove
game-control mappings.

**Landed (branch peripherals-gamepad, NOTES 10ac, spec `docs/re/gamepad_spec.md`):** all four
items. The guest's `bstinput` creates a `BlueStacks Virtual Gamepad[N]` per slot from type-3
messages on the `inp` channel (kind key / axis / create-destroy); no uinput, no 0x401 needed
(that only reaches a console-mode app the images lack). Host side: the controls-channel line
`p <slot> <kind> <code> <value>` with slot tracking (never a double create, never slot > 3),
axis coalescing, re-create after `inp` re-attaches, destroy on disconnect; hcall 22 is now
answered and its `enableNativeGamePad` flag forwarded (`N` line). Front-end: SDL2 pads become
Android controllers (hot-plug, a stable slot per pad, only changed values, analog triggers),
with a per-instance "Gamepad: Auto / Game controls / Android" setting. Auto sends the pad to
Android when the foreground app is flagged native or the loaded scheme has no gamepad
binding, otherwise to the controls; it is exclusive, never both. Checked on Pie64 and
Tiramisu64 with SDL's virtual joystick (`getevent`, `dumpsys input`, a test app, mode
switching). Still open: physical pads, rumble, the Guide button (BACKLOG, Peripherals).

### 3. Files and USB storage
**Landed (branch peripherals-storage, NOTES 10ab, spec `docs/re/storage_spec.md`):** items 1
and 2. vmmdev serves VBoxSharedFolders (host 6.1.36, page lists, path confinement, read-only
shares, no BQL stall); a per-instance "Shared folder" (any folder or drive, off by default,
read-only option) mounts at `/mnt/windows/BstSharedFolder` on Android 7, 9 and 13. "Import
files" (rail button, drag and drop) lands pictures/videos in the gallery and the rest in
Download, through the share or over adb; Export goes through the share too. BlueStacks' gcall
0x3f5/0x3f6 were not wired: their receiver (Media Manager) is not in our images. Item 3: the
image kernels have no USB stack at all (no usbcore, HCD or usb-storage), so passthrough is off
the table (spec section 6). Linux host: live-tested in WSL with KVM. Not verified: Android 11, removing a drive while mounted. The
original plan text follows.

"USB disk" really means getting files from host storage into Android.
1. **Shared folder (recommended):** implement the VBoxSharedFolders HGCM service in our
   vmmdev. The images already load vboxsf.ko, which is BlueStacks' "Media folder". Expose a
   chosen host folder, removable drives included, read/write, mounted where BlueStacks mounts
   it (to find in the image's init scripts). This replaces copying files for most uses.
2. **Import/Export:** wire gcall 0x3f5/0x3f6 so "Import files" lands in the Android media store
   (gallery and file pickers see them), as BlueStacks' "Import from Windows" does.
3. **Raw USB mass storage:** not planned by default. It needs a USB controller in the guest
   kernel (to verify: `/sys/bus/usb`, `/proc/config.gz` on each image) and it detaches the
   drive from the host. If a kernel supports it, offer it later as an advanced per-instance
   "USB passthrough" (QEMU `qemu-xhci` + `usb-host`, libusb on Linux, UsbDk on Windows).

### 4. Camera
**Landed (branch peripherals-camera, NOTES 10ad, spec `docs/re/camera_spec.md`):** both items.
The transport is BlueStacks' own PCI device (not bstvmsg): `bst_camera.c` implements its
registers, frame slots and INTx; the front-end captures with Qt Multimedia only while an app
streams and the Camera setting is on (Off / system default / a chosen camera, applied live),
scales to any size the guest asks for, and hands BGRA frames to QEMU through a shared mapping
plus a socket line; QEMU converts to YUYV. With the setting off apps get a black picture (a
refused stream wedges the camera3 HAL). Player indicator as for the microphone. Verified with
a real webcam on Android 13 and 9 (Camera app preview and photos, back/front mirroring, on/off
mid-stream, repeated opens at three sizes), Android 7 and 11 opens; a qtest-based device test
runs on Windows and Linux. Not verified: Linux capture with a real webcam. The original plan
text follows.

1. **Reverse** the camera path: the guest HAL, its transport (a bstvmsg service, a PCI
   device or shared memory), and the frame format, from HD-Player's `QCamera` use and the
   image's camera HAL.
2. **Host side:** capture with Qt Multimedia in the front-end, which mirrors HD-Player, and
   pass the frames to QEMU (shared memory, not the line channel). Select the device per
   instance, off by default, with an in-use indicator as for the microphone.

### 5. Other input
- **Clipboard:** done (NOTES 10ae). Text only; images/files and the VNC display mode are in BACKLOG.
- **IME / text input:** `bstinput` type 1 (IME) exists. Check non-Latin keyboard layouts and
  host IME composition (CJK) on the native display window.
- **Sensors:** the accelerometer is done (gcall 0x3fc). Gyroscope/orientation is only if a game
  needs it.
- **Location:** a fixed or host-provided location (BlueStacks has a location setting), later.

## Order and size

| step | size | depends on |
|---|---|---|
| microphone | small: QEMU audio input into an existing ring | none |
| per-device privacy settings + indicators | small | program/instance settings UI |
| gamepad passthrough | medium: RE type 3 + 0x401, SDL2 reuse | controls channel |
| shared folder (vboxsf HGCM) | medium-large: HGCM protocol in vmmdev | none |
| import/export gcalls | small | gcal queue (done) |
| camera | medium (done): a small PCI device + Qt Multimedia capture | none |
| USB passthrough | large and optional | guest kernel support |

Every step gets a headless check where possible (QEMU unit-level: ring contents and counters
for audio; channel lines for gamepads) and one live check per image, Pie64 and Tiramisu64.
