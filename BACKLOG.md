# Backlog

Known gaps and ideas, roughly by area. NOTES.md has the background (section numbers in
brackets). Move an item to NOTES when it lands.

## Release
- **Installer and signing** - the release is a portable ZIP. An installer (Inno Setup / MSI)
  with Start menu shortcuts, per-instance shortcuts (`OpenStacks.exe --launch <name>`) and
  a signed exe would avoid SmartScreen warnings.
- **Updates** - the manager shows a notice for a newer GitHub release (daily, setting, never
  downloads) [10aj.3]; applying an update is still by hand (extract over the old folder, `data\` is
  kept).

## Game controls
- **Whole-catalogue mirror of BlueStacks' controls** - per-game download is done
  (`controls/cloud.py`, kmm_controls.md §6), but it asks about each game as it is opened.
  The server has no listing (`content_keymap/` and the CDN path 404/403), so a full mirror
  would need a package list from elsewhere (e.g. a published catalogue) to stop revealing
  which games are opened.

## Display / UX
- **Multi-touch mode** - the wheel scrolls and Ctrl+wheel zooms on the native display
  [10ag.4]; BlueStacks' multi-touch tool (right button as a second finger) is not done, the side
  bar button is a stub. The VNC display has no wheel at all (RFB 3.x has no wheel event; its
  pointer buttons 4/5 could carry it).
- **Keymap editor** (game controls overlay, BlueStacks' signature feature) - the button is a
  stub.
- **Player window minimum height** - the tools in the side bar now scroll (only the three Android
  buttons stay fixed), minimum window 394x360 px at 100% scale instead of 394x702 [10ak.5]. The
  aspect snap works on the laptop at small sizes (542x414 minimum at 1.45x, 10an). Open: the hidden
  tools have no scroll hint.
- **Player resize on the laptop by hand** [10an] - the picture-lag fix was tested with scripted
  XResizeWindow bursts on our own window (XTest is dead there); have the owner drag the corner once
  with an animating game (portrait and landscape) to confirm.
- **Player: vertical snap breaks the aspect** [10ap.10] - dragging the top or bottom edge into the screen edge makes Windows 11
  stretch the window to the work-area height at the old width (no WM_SIZING), so the picture gets bars until the next resize.
  Re-fit the width on that WM_SIZE, or leave it as the user's choice.
- **Linux (laptop) re-test list for 10ak** - player window y over 3 restarts [10ak.5]; zero-gap
  doubled keys over X11 injection [10ak.6]; Stop app and the hostile-folder export on Android 11
  [10ak.2, 10ak.3]. (The VNC display after Rotate [10ak.4] is fixed and verified on the laptop,
  10al: gfxstream's async readback never delivered the last frame of a burst.)
- **First-boot panic "Cannot mount system directory" / A13 boot hang after an unclean kill** [10am.4] -
  the panic string is stage 1's loop mount of the system image inside Root.vhd; a race on `/dev/loop*`
  (timing, `-cpu host`) is the likeliest candidate, not reproducible. The A13 hang after a kill: the data
  disk recovers its journal fine and the serial log matches a healthy boot to 3.2 s, then goes silent
  (userland); no qemu.log of that boot. If either returns, keep `serial.log`, `qemu.log`, the argv and
  `adb logcat -b all` / `dmesg`; try retrying the loop mount a few times in the patched stage 1.
- **Laptop re-test list for 10am** - second `--launch` hands over to the running app (no second manager);
  SIGTERM (`kill <pid>`) ends the app cleanly with instances left running; no stale
  `/dev/shm/openstacks-cam-*` after killing a QEMU and starting the app; VNC display shutdown without a
  traceback; the X11 timestamp cast builds (`gr_display_x11.c.inc`); dragging the window during the
  position correction is left alone.
- **Nougat launcher** - Lawnchair 1.2 is portrait-only at 1600x900/240dpi. A
  landscape-capable launcher for Android 7 would look better [10r].

## Rendering
- **Build our own libshadertranslator** - gfxstream translates guest GLSL ES to desktop GLSL
  with ANGLE's shader translator, loaded at run time from `libshadertranslator.dll`. We only
  have Google's prebuilt copy, pulled from a ~400 MB emulator zip by
  `renderer/fetch_shadertranslator.py`. ANGLE is open source (BSD-3, renderer/ANGLE-LICENSE.txt),
  and the translator is its most self-contained target (no GPU backends). The only extra
  piece is Google's thin C wrapper, whose API is `renderer/third_party/shadertranslator/
  ShaderTranslator.h` (source probably in the AOSP emulator tree; small enough to rewrite
  from the header if not). The point is to relax ANGLE's strict typing where phone drivers
  (Adreno/Mali) are lenient: Roblox's SPIRV-Cross shaders mix `uint` with int literals
  (`(i & 63u) * 1 + 0`), which ANGLE rejects, so those draws render wrong (#22; the scene's
  missing lighting there was a separate bug, BlueStacks' opcode 2477 copy, patch 0010).
  The current workaround (patch 0010, `gles_v2/shader_parser.cpp`, PR #23) makes the
  offending literal unsigned and retranslates after that error; it works, but it is
  text-level, costs extra compiles and only covers the uint/int-literal errors seen so far.
  Plan: (1) build an unmodified translator (GN/depot_tools, or a hand-written CMake file for
  just the translator sources), check it against `st_probe` and against the prebuilt's output;
  (2) patch ANGLE's type checker to allow the implicit conversions phone drivers accept, keeping
  the patches small and next to the gfxstream ones (`renderer/angle-patches/`); (3) drop the
  retry and the 400 MB download. The exports and struct layout must stay ABI-compatible with
  the header. Low priority while the workaround holds.

- **Linux: renderer crash on a first boot** - in WSL (Mesa llvmpipe), QEMU once died with a
  heap error in a gfxstream render thread (`blitFromReadBufferToTextureFlipped` -> llvmpipe
  `free`) while a freshly created Pie64 instance went through its first boot (NOTES 10ab,
  `linux_nonasan_crash_bt.txt`). The ASan build did not reproduce it. Watch for it on real
  Linux desktops.

## Performance
- **Full host CPU model: more hosts** - `cpu_model=host` (-cpu host, AVX-512 etc.) is a per-instance
  option and was stable on a Zen 4 / WHPX box with Android 9 and 13 [10aj.4]; Intel hosts, KVM and a long
  game session are untested.
- **BAR1 (small-slot windows) is still uncachable** - it sits in the 32-bit PCI hole (MTRR UC),
  and surfaceflinger/systemui traffic goes through it. Moving it above 4 GiB needs the guest's
  bstpgaipc.ko to accept a 64-bit BAR at index 1 [10n].
- **Nougat32 BAR2 is uncachable too** - its non-PAE kernel can't map a BAR above 4 GiB
  (`bar2-64=off`), so the HPP big-slot path is slower there [10r].
- **kvm-clock instead of the VMware TSC leaf** - BlueStacks uses the KVM paravirt clock. The
  VMware-leaf TSC works; kvm-clock would need MSR handling in the WHPX backend [10n].

## Peripherals
- **Gamepad: several pads at once** - physical pads work on Windows and Linux, hot-plug
  included (owner's testing, NOTES 10af). Not reported yet: two or more pads at once, and
  which models/connections (Bluetooth, DualSense, Switch Pro) were covered.
- **Gamepad: rumble gaps** - the guest's Vibrator drives the pad (hcall 30, Android 9/11 images,
  NOTES 10ai.2). Open: a physical pad has not been tried; Android 13 has no Vibrator hook (its apps
  never rumble) and Android 7 was not checked; the guest device has no EV_FF (kernel module), so
  apps using the input framework's force feedback cannot rumble; intensity is always full.
- **Gamepad: a flagged game** - no installed game makes the guest send `nativeGamepad=1`
  (hcall 22); that route was only tested with an injected `N` line. Re-check with Minecraft or
  another config.db title that matches `oems` `nxt`.
- **Gamepad: bstinput reload** - the attach/detach path in QEMU (re-create after 1 s) is only
  exercised through a QEMU restart.

## Guest integration
- **Notification text in the QEMU log** - hcall 44 notifications reach the player through
  `logs/<name>.qemu.log` (`[bstvmsg] notification {json}`), so notification titles and texts sit in
  that log. A private channel (the controls line) would keep them out of it [10ah.1].
- **Host calls 9 and 10 are not forwarded** - every hcall is answered (10ah.2), but text-edit
  mode (9: HD-Player pauses its key mapping while the guest types) and the top activity (10) go
  nowhere; both are one `H` line away (`bst_hcall_forwarded`) once something consumes them.
- **More host -> guest commands** - `gm` (10ah.3) can send any gcall; unused so far: uninstall
  (0x3f1), clear data (0x3fa), volume (0x3ff), airplane mode, and on Android 13 the input commands
  (0x415..0x418: tap, swipe, key, text, with hcall 62 replies) for scripted tests. Install ignores
  `.xapk`/`.apks` (adb installs splits); there is no UI for uninstall or clear data.
- **Shared folder gaps** - the share works (one folder at `/mnt/windows/BstSharedFolder`,
  Import/Export through it, NOTES 10ab); links inside the share are followed by the guest
  and a read-only share mounts `ro` [10ai.1]. Open: links that lead outside the share, dangling links
  and (on a Linux host) absolute links are refused on purpose, all with one status so the guest
  learns nothing about the outside (`ls` shows "Protocol error", 10ai.5). chmod is ignored.
  One share only (BlueStacks also offers Documents/Pictures read-only). Removing a USB drive
  while it is shared works (the mount goes away cleanly, NOTES 10af); a share on Android 11 has
  not been reported on. The share itself is not indexed by MediaStore (`.nomedia`), only imports
  are.
- **Shared folder: asynchronous HGCM (phase 2)** - calls complete in the port write on the
  issuing vCPU (without the BQL, NOTES 10ab). A host operation that hangs (dead network share,
  stuck USB device) blocks that vCPU, and anything that pauses all vCPUs (reset, `stop`,
  `quit`) waits for it. VINF_HGCM_ASYNC_EXECUTE + a worker + the HGCM event/IRQ would fix it
  (spec section 3.6).
- **Shared folder: untested corners** - OneDrive/cloud placeholder files are opened with `FILE_OPEN_REPARSE_POINT`
  (they are not name surrogates, so they count as files); whether that opens the placeholder
  instead of hydrating it is untested.
- **Agent import: no media scan, one item per call** - Android 13's agent copies (10ah.4) but
  neither scans nor picks free names, so the front-end still makes two small adb calls per item
  (name, scan) and one gcall per item; BlueStacks' own 0x3f5/0x3f6 need Media Manager, which our
  images lack. Other images use the share + adb `cp`.
- **Camera gaps** - the camera works (bstcamera, off by default, setting + indicator, NOTES
  10ad; Linux live-tested on Fedora 45 after the GLX-abort fix), upright in portrait too
  (10ag.2). Open: rotations 2/3 and camera apps other than AOSP Camera were not checked.
- **AppImage: untested on the real desktop** - QEMU now runs from a verified copy in
  `~/.cache/OpenStacks` [10ai.4], so a dying runtime no longer takes it down (WSL: a killed FUSE
  mount killed a mount-based QEMU and not the copy). Not tried on Fedora / with SELinux or a
  `noexec` home (the start check falls back to the mount); copies of old versions are only
  removed by the next run of a newer one.
- **Microphone gaps** - capture works (off by default, setting + indicator, NOTES 10aa); open: no host input device choice / input volume (Linux `pa`/PipeWire capture confirmed, NOTES 10af).
- **Shared clipboard gaps** - text works both ways on the native and the VNC display (NOTES 10ae,
  10ag.6). Open: no images/files; Android -> host text is cut at 16351 UTF-16 units by the guest's native hook
  (BlueStacks too); the output queue's short-write path and the 8 KiB line drop were only
  reviewed, not stress-tested with a slow reader.
- **Local adb is open to every local process** - the adb port (127.0.0.1, hostfwd to the
  guest's adbd) takes any client, with root through `su` on Magisk images; the controls and
  camera channels now need a per-launch token (NOTES 10af.4), adb does not. adbd's own RSA
  auth (`ro.adb.secure`, a host key the front-end owns) would close it, if the images'
  adbd honours it.
- **Large hcalls crash system_server** (analysis done, not implemented: a 32 MiB BAR1 with 2 MiB
  in-windows would work with every image's driver, nothing in the guest hardcodes the window, and it
  is QEMU-only; but BlueStacks' own window is 16 KiB and no guest sender can exceed today's 256 KiB,
  so the value is low. Do it together with another bst_vmsg change; keep 8 MiB on Nougat32.) -
  `getHostBoundBuffer` calls `xdbgBreak()` in the guest
  for a request above the in window (`VMSG_IN_SIZE` 0x40000, 262131 bytes of payload). Pre-existing
  and independent of the clipboard (its hook is capped at 16351 UTF-16 units, 49053 bytes, by
  the guest's own native code). Fix would be a larger window (BAR1 32 MiB: 8 slots x (2 MiB +
  256 KiB + 4 KiB)), after checking the BAR fits and the guest's `remap_pfn_range` copes [10ae].
- **Google sign-in seeding** - updating Chrome, Play Store or GMS over adb needs a Google
  account (a BlueStacks rule) [10h].
- **bst.version 5.22+ rules** - the per-instance "Reported version" option reports 5.22.296.1002 so
  the newer per-app rules apply; the default stays 5.21.550 because those rules switch on Vulkan
  for ~19 packages that this emulator cannot serve [10aj.5]. Open: how a 5.21 image behaves under a
  5.22 version, a game verified under the 5.22 rules, and a Vulkan-aware way to apply only the
  hotfix / GL rules.
- **Magisk extras** - Zygisk is off and modules are untested. Magisk's db read fails early in
  boot, which the per-boot adb-shell grant works around [10t].
- **Hotfix data: untested corners** - the rules and the lib are refreshed from BlueStacks daily
  and on `--repatch`, the lib only when its hash is on `patches/assets/hpp_known_libs.json`
  [10aj.2, 10aj.6]. Open: Tiramisu64 images from 5.22.290 and 5.22.296 ship libhpp v2.0.229 (Brawl Stars runs with it, 10ao.1; other HPP games
  untested); the known-lib list needs a line (and an OpenStacks release) per new BlueStacks lib, there is no
  UI to force a refresh (`tools/hotfix_refresh.py --update`); rules gated on `prodversion_gte` 5.22+ stay
  off while we report 5.21.550 [10aj.5].
- **houdini crashes loading a Minecraft world from an ARM-only APK** (#26) - a modded APK
  with only `lib/arm64-v8a` runs all of Minecraft through houdini (the official APK has
  x86_64 and runs natively). Loading a world, houdini dereferences a bad guest pointer
  (`0x8001`, libhoudini 11.0.1 +0x125d0e) on a worker thread, then faults again building the
  signal frame on the thread's invalid guest sigaltstack (+0x315cd2, `0x1250(%r13)`, r13 from
  ss_sp + ss_size - 0x1260), so the process dies with no tombstone or minidump. Same on
  Android 13's houdini and on BlueStacks. Ideas: make houdini fall back to the thread stack
  when the alt stack is unusable (gets the game's own crash report, ARM-side location), then
  look for the mistranslated instruction. Found with a static ptrace tool (SIGSEGV regs and
  code bytes) built in the OpenStacksDev distro; the guest's gdbserver64 ignores --attach.

## Images
- **Android 7 beyond boot** - has not been tested much
- **Newer BlueStacks builds** - each client build has its own download key (the only 32-hex
  string in its HD-MultiInstanceManager.exe, also the guid in its installer URL), so add the
  version and key to `images.CLIENT_BUILDS`. Known builds: 5.21.550 (default), 5.22.290 (adds
  Tiramisu64) and 5.22.296.1002 (current in Dec 2026, all five images, tested on Pie64 and
  Tiramisu64). Images the default build has stay on it; newer re-releases of those are opt-in (`--build`) because the renderer DLL
  differs from the installed one, while Tiramisu64 (only in 5.22 builds) comes from the newest, 296 [10aj.1]. Open: the new images with `renderer=bluestacks`, Rvc64/Nougat
  of 296 not booted, and nothing watches for newer builds (find them through the
  `getdownloadnow` redirect).
- **More cleanup** - Lawnchair is the default home screen only because it's the only one
  installed. Lawnchair 15 on Pie64 needs a build that fixes Android 9. System apps (e.g.
  com.bluestacks.settings) would need a Root.vhd-level patch path [10r].- **WHPX xsave read on other CPUs** - the 10ao.5 fix retries with the size WHP reports (2472 B against CPUID's 2432 on a Ryzen
  7 7800X3D). Not tried on an Intel host or an older Windows; watch the QEMU log for `failed to get xsave state: hr=...` [10ao.8.1].
