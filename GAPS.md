# Known gaps

Known limitations that are not planned work: things we cannot fix, accepted trade-offs, and items
blocked on an outside party (a certificate, a Google account, an upstream build). Each bullet gives
the reason and the NOTES section. If a gap becomes fixable, move it to BACKLOG.md; work to test
things goes to TESTSTORUN.md.

## Guest hardware and kernels
- **No USB in the guest kernels** - the Android kernels have no `usbcore`/`xhci`/`usb-storage`
  that we can build (the modules are `modversions`-checked, so they need BlueStacks' exact kernel
  config, which we do not have). USB passthrough is not viable; vold would auto-mount `usb*` and
  `sr*` devices if they existed [10ab].
- **No force feedback on the guest gamepad** - the guest pad is `bstinput`'s evdev device, made by
  the guest kernel module, with no `EV_FF` and no effect upload. An app using the input framework's
  force feedback (`InputDevice.getVibrator()`) finds no vibrator. Changing it needs a rebuilt
  `bstinput.ko` for each of the four kernels and a back channel for the effect events [10ai.2].
- **Android 13 apps never rumble a pad** - Android 13 has no vibrator HAL (`cmd vibrator_manager
  list`: "No vibrator found"), so the Vibrator hook that drives rumble on Android 9 and 11 has
  nothing to hook into [10ai.2].
- **Rumble intensity is always full** - the Android amplitude is ignored, as HD-Player does; both
  motors run at 0xFFFF, capped at 5 s [10ai.2].
- **Nougat32 BAR2 is uncachable** - the non-PAE kernel cannot map a 64-bit BAR above 4 GiB
  (`bar2-64=off`), so the HPP big-slot path is slower there [10r].

## Shared folder and files
- **Links that leave the share are refused** - links that lead outside the share, dangling links,
  and absolute links (on a Linux host) are refused on purpose, all with one status, so the guest
  learns nothing about the outside (`ls` shows "Protocol error") [10ai.5].
- **chmod is ignored** on the shared folder [10ab].
- **The share is not indexed by MediaStore** - it drops a `.nomedia`; only imports are scanned
  into MediaStore [10ab].
- **AppImage keeps old copies** - copies of old versions of QEMU in `~/.cache/OpenStacks` are only
  removed by the next run of a newer one [10ai.4].

## Clipboard
- **Android to host text is cut at 16351 UTF-16 units** - the guest's native clipboard hook caps it
  (BlueStacks does the same) [10ae].

## Gamepad
- **The Guide button may open the Xbox Game Bar on Windows** - it is a system setting, and
  OpenStacks cannot suppress it [10af].

## Guest integration and images
- **Magisk's db read fails early in boot** - the per-boot adb-shell grant works around it [10t].
- **Google sign-in is needed to update Chrome, Play Store or GMS over adb** - BlueStacks' rule
  needs a Google account, which is the user's to provide [10h].
- **Lawnchair 15 on Pie64 is blocked** - it needs a Lawnchair build that fixes Android 9 [10r].

## Release
- **No code-signing certificate** - the exe is unsigned, so Windows SmartScreen warns on first run.
  A signed exe needs a certificate from an outside issuer; no NOTES section yet.
