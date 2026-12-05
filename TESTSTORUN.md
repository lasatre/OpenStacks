# Tests to run

Things that are built or fixed but were only checked on one host, one image, or with a fake, and
still need a run on another host, image or device. Grouped by area; each bullet says what to test
and where. Hosts: Windows dev box, the Fedora 45 KDE Wayland laptop ("laptop"), or a named
image or device. When a test passes, move the result to NOTES; when it fails, make a BACKLOG item.

## Release
- **Update notice on a real desktop** - the notice bar's look has not been checked on a real
  desktop (Windows and the laptop) [10aj.3].

## Display / UX
- **Player window minimum height on the laptop** - on KDE/Xwayland at 1.45x, confirm the aspect
  snap works below ~1560 px wide and the minimum window (394x360 px at 100%) fits [10ak.5].
- **Player window y over restarts (laptop)** - the frame y must stay put over 3 restarts on KDE
  (the saved y used to creep 179 -> 151 -> 123) [10ak.5].
- **Zero-gap doubled keys over X11 injection (laptop)** - a doubled key typed with no gap after the
  release must not be lost; needs zero-gap injection on X11 through Xwayland [10ak.6].
- **Stop app and hostile-folder export on Android 11 (laptop)** - Stop app verifies with pidof and
  falls back to am force-stop; export a hostile folder (names that made the guest's tar spin)
  [10ak.2, 10ak.3].
- **Second `--launch` and SIGTERM (laptop)** - a second `--launch` hands over to the running app
  (no second manager); `kill <pid>` ends the app cleanly with instances left running [10am.3].
- **No stale camera frame files (laptop)** - kill a QEMU with the camera on, start the app, check
  that no `/dev/shm/openstacks-cam-*` remains [10am.2].
- **VNC display shutdown (laptop)** - closing the VNC display gives no traceback; the X11 timestamp
  cast builds (`gr_display_x11.c.inc`); dragging the window during the position correction is left
  alone [10am].
- **Window size on Linux and mixed DPI** - the aspect snap path on Linux and a mixed-DPI setup
  (none attached on the dev box) [10ag.3].
- **VNC display on Pie64 and Linux** - Pie64 in VNC mode (`display=vnc`) is not verified, and the
  VNC display on Linux (same Python code, not run there) [10ag]. Pie64's VNC clipboard is part of
  the same check [10ag.6].

## Rendering
- **Linux renderer crash on a first boot** - in WSL (Mesa llvmpipe), QEMU once died with a heap
  error in a gfxstream render thread (`blitFromReadBufferToTextureFlipped` -> llvmpipe `free`)
  while a freshly created Pie64 instance went through its first boot (NOTES 10ab,
  `linux_nonasan_crash_bt.txt`). The ASan build did not reproduce it. Watch for it during first
  boots on real Linux desktops (laptop); keep the crash backtrace if it returns.

## Performance
- **Full host CPU model (`cpu_model=host`) on more hosts** - stable on a Zen 4 / WHPX box with
  Android 9 and 13 [10aj.4]. Not tried: Intel hosts, KVM, and a long game session.

## Peripherals
- **Gamepad: several pads at once** - physical pads work on Windows and Linux, hot-plug included
  (NOTES 10af). Not reported yet: two or more pads at once, and which models or connections
  (Bluetooth, DualSense, Switch Pro) were covered [10af].
- **Gamepad: a physical pad for rumble** - no physical pad has been tried for rumble. SDL maps
  XInput / DualShock / DualSense / Switch Pro rumble itself; on Linux the pad's force-feedback
  evdev node must be writable, and Bluetooth DualSense rumble depends on SDL's HIDAPI driver.
  Also run rumble from a real game (touch feedback aside, none was run) [10ai.2].
- **Gamepad: rumble on Android 7** - not checked (Android 9 and 11 were) [10ai.2].
- **Gamepad: a flagged game** - no installed game makes the guest send `nativeGamepad=1`
  (hcall 22); that route was only tested with an injected `N` line. Re-check with Minecraft or
  another config.db title that matches `oems` `nxt` [10ac].
- **Gamepad: bstinput reload** - the attach/detach path in QEMU (re-create after 1 s) has only
  been exercised through a QEMU restart. Unplug and replug a pad without restarting QEMU [10ac].
- **Camera: rotations 2 and 3** - not checked [10ag.2].
- **Camera: apps other than AOSP Camera** - not checked [10ad].
- **Shared clipboard: slow reader** - the output queue's short-write path and the 8 KiB line drop
  were only reviewed, not stress-tested with a slow reader (pipe the guest into a stalled host
  reader) [10ae].

## Guest integration
- **Shared folder on Android 11** - a share has not been reported on Android 11 [10ab].
- **Shared folder: OneDrive placeholders (Windows)** - placeholder files are opened with
  `FILE_OPEN_REPARSE_POINT` so they count as files; whether that opens the placeholder instead of
  hydrating it is untested. Test with a OneDrive folder as the share [10ab].
- **AppImage on the real desktop** - QEMU runs from a verified copy in `~/.cache/OpenStacks`
  [10ai.4]. Not tried on Fedora (laptop), with SELinux, or with a `noexec` home (the start check
  falls back to the mount).
- **Agent import and gm commands on Android 11 and 7** - the gm commands were checked on Android 13
  and Pie64, the agent import on Android 13; Android 11 and 7 were not checked [10ah.3, 10ah.4].
- **Host call 26 from a guest app** - not checked end to end; it needs an app that sets
  `openOnHostBrowser`. Only the selftest and a synthetic `H 26` line were run [10ah].
- **Magisk modules** - Magisk modules are untested [10t].

## Images
- **Android 7 beyond boot** - Android 7 has not been tested much beyond boot.
- **New BlueStacks builds** - the new images with `renderer=bluestacks` are not checked. The
  Rvc64 and Nougat images of 5.22.296 have not been booted (Pie64 and Tiramisu64 were tested)
  [10aj.1].
- **Hotfix lib on 5.22.296 images** - images from 5.22.296 ship libhpp v2.0.229 (new Tiramisu64);
  no HPP game has exercised it yet. Run an HPP game on a 5.22.296 Tiramisu64 instance [10aj.2,
  10aj.6].
- **bst.version under a 5.21 image** - how a 5.21 image behaves when reported as 5.22 (per-instance
  "Reported version" option) [10aj.5].
- **A game under the 5.22 rules** - a game verified under the 5.22 rules (with "Reported version"
  set to 5.22.296.1002) [10aj.5].
