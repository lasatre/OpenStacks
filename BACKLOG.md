# Backlog

Known gaps and ideas, roughly by area. NOTES.md has the background (section numbers in
brackets). Move an item to NOTES when it lands.

## Release
- **Installer and signing** - the release is a portable ZIP. An installer (Inno Setup / MSI)
  with Start menu shortcuts, per-instance shortcuts (`OpenStacks.exe --launch <name>`) and
  a signed exe would avoid SmartScreen warnings.
- **Updates** - no update check; a newer release has to be extracted over the old one
  (`data\` is kept).

## Game controls
- **Whole-catalogue mirror of BlueStacks' controls** - per-game download is done
  (`controls/cloud.py`, kmm_controls.md §6), but it asks about each game as it is opened.
  The server has no listing (`content_keymap/` and the CDN path 404/403), so a full mirror
  would need a package list from elsewhere (e.g. a published catalogue) to stop revealing
  which games are opened.

## Display / UX
- **Home screen stays portrait after a portrait app** - Android keeps rotation 1 when the
  launcher returns, while BlueStacks snaps back to landscape (probably by forcing the
  orientation over gcal / setGameOrientation; hcal 54 is its reply). The Rotate button works
  around it [10o].
- **Mouse wheel and multi-touch on the native display** - the embedded renderer window only
  forwards left-button drags (one finger) and keys [10m]. BlueStacks maps the wheel to
  scroll/zoom and has a multi-touch mode.
- **Keymap editor** (game controls overlay, BlueStacks' signature feature) - the button is a
  stub.
- **Player window sizing** - the window fits the guest's aspect when an instance opens,
  rotates or its tab is selected. Open: keep the aspect while resizing by hand, and remember
  the size per instance.
- **Manager thumbnails are black with the native display** - they come from a readback that
  the native GPU path skips (`GR_READBACK=0`). Use `adb screencap` or a renderer snapshot.
- **VNC console is not rotated** - the readback frame is the unrotated panel (display=vnc only).
- **Nougat launcher** - Lawnchair 1.2 is portrait-only at 1600x900/240dpi. A
  landscape-capable launcher for Android 7 would look better [10r].
- **Slow instance shutdown** - "Shut down" waits for QEMU's graceful stop (around 10 s)
  before it falls back to killing the process.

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
- **Full host CPU model** - SSE4, AVX/AVX2, FMA, BMI, F16C and MOVBE are exposed on a qemu64
  base. `-cpu host` (AVX-512 etc.) is untested since the CPUID 0xD fix [10p].
- **BAR1 (small-slot windows) is still uncachable** - it sits in the 32-bit PCI hole (MTRR UC),
  and surfaceflinger/systemui traffic goes through it. Moving it above 4 GiB needs the guest's
  bstpgaipc.ko to accept a 64-bit BAR at index 1 [10n].
- **Nougat32 BAR2 is uncachable too** - its non-PAE kernel can't map a BAR above 4 GiB
  (`bar2-64=off`), so the HPP big-slot path is slower there [10r].
- **kvm-clock instead of the VMware TSC leaf** - BlueStacks uses the KVM paravirt clock. The
  VMware-leaf TSC works; kvm-clock would need MSR handling in the WHPX backend [10n].
- **bstaudio ISR spam** - its ISR logs `Unknown cmd = 0` for every interrupt on its shared
  line. Harmless with loglevel=3, but it fills dmesg [10m, 10n]. On Android 13 it shares IRQ 10
  with virtio-net and vboxguest (about 300 lines in 15 s of camera use, from network traffic;
  bstcamera is on IRQ 11) [10ad].

## Peripherals
- **Gamepad: physical controllers** - the passthrough (NOTES 10ac) was only checked with SDL's
  virtual joystick. Try a real Xbox, DualShock/DualSense and Switch Pro pad (wired and
  Bluetooth) on Windows and Linux (the Linux build is untested live), including hot-plug and
  several pads at once.
- **Gamepad: rumble** - the guest device has no EV_FF, so Android apps cannot rumble. HD-Player
  vibrates from its controls engine (`bst.enable_gamepad_vibration`); OpenStacks does not.
  Would need either that (SDL_GameControllerRumble from control events) or an EV_FF device.
- **Gamepad: Guide button** - the guest device has no BTN_MODE, so Guide/Home/Share are not
  sent. Could open a host menu instead.
- **Gamepad: a flagged game** - no installed game makes the guest send `nativeGamepad=1`
  (hcall 22); that route was only tested with an injected `N` line. Re-check with Minecraft or
  another config.db title that matches `oems` `nxt`.
- **Gamepad: bstinput reload** - the attach/detach path in QEMU (re-create after 1 s) is only
  exercised through a QEMU restart.

## Guest integration
- **Unanswered host calls** - methods 3, 5, 6, 8, 10, 62 and others are rejected
  (24, 7, 22, 44 and 68 are answered). They all share one reply window, so a call that reads its answer
  from a different offset than the reject path writes sees stale bytes; that's how
  IsAppLaunchAllowed and Android 13's su broke. Audit each hcall*Rpc reply format in
  libhostcall_jni and answer them explicitly [10o, 10t].
- **gcal host->guest calls** - the channel is parked, so nothing sends BlueStacks host
  commands (open URL, install from host, etc.) [10n].
- **Shared folder gaps** - the share works (one folder at `/mnt/windows/BstSharedFolder`,
  Import/Export through it, NOTES 10ab). Open: host links (junctions, symlinks) are listed but
  never followed, so `ls` shows "Protocol error" for them; following links whose target stays
  inside the share (Windows: final-path check on the link itself; Linux: `openat2`
  RESOLVE_BENEATH) and a share-relative READLINK would fix it. chmod is ignored. A read-only
  share is still mounted "rw" by mountsf (writes fail per call with EROFS); answering the first
  rw mount attempt with an error would make mountsf retry ro. One share only (BlueStacks also
  offers Documents/Pictures read-only). Removing a drive while it is mounted and Android 11 are
  untested. The share itself is not indexed by MediaStore (`.nomedia`), only imports are.
- **Shared folder: asynchronous HGCM (phase 2)** - calls complete in the port write on the
  issuing vCPU (without the BQL, NOTES 10ab). A host operation that hangs (dead network share,
  stuck USB device) blocks that vCPU, and anything that pauses all vCPUs (reset, `stop`,
  `quit`) waits for it. VINF_HGCM_ASYNC_EXECUTE + a worker + the HGCM event/IRQ would fix it
  (spec section 3.6).
- **Shared folder: untested corners** - the Linux host layer holds one fd per open guest
  handle (up to 1536) plus the process's other fds: a low `ulimit -n` (1024 is common) makes
  opens fail with EMFILE before our cap; raise the soft limit at QEMU start or lower the cap
  on Linux. OneDrive/cloud placeholder files are opened with `FILE_OPEN_REPARSE_POINT`
  (they are not name surrogates, so they count as files); whether that opens the placeholder
  instead of hydrating it is untested.
- **Export over adb: child names unchecked** - for an exported guest *folder*, only the share
  route checks the names inside it (the device refuses them); the adb fallback relies on
  `adb pull`'s own handling, untested against hostile names (a child named `..\x` on a Windows
  host). Pull into a temp folder and validate every entry, or walk the folder over adb.
- **Import via the guest's own agent** - BlueStacks' gcall 0x3f5/0x3f6 need Media Manager,
  which our images lack; Android 13's BstCommandProcessor has gcall 0x419/0x41a (JSON, copies
  files as system without adb) but needs string gcalls in bst_vmsg (spec section 5.3).
- **Camera gaps** - the camera works (bstcamera, off by default, setting + indicator, NOTES
  10ad; Linux live-tested on Fedora 45 after the GLX-abort fix); open: no rotation for
  portrait instances (HD-Player's crop-rotate path, `*_camera_orient` stay 0; confirmed with
  GrapheneOS Camera: the picture is 90 degrees off in portrait; needs the display rotation in
  CameraBridge and the right direction per facing, since QEMU mirrors the back camera after
  the front-end's transform);
  frame scaling runs on the GUI thread (about 4 ms per 720p frame), move it to a worker if
  several instances stream at once.
- **AppImage: QEMU after the runtime itself dies** - AppRun keeps the AppImage mounted while
  a QEMU started from it runs (NOTES 10ad), which covers front-end crashes, closing the app and
  a terminal's Ctrl+C. Killing the runtime's FUSE process (or a logout ending the session's
  processes) still unmounts under a running QEMU, which then dies with SIGBUS. Covering that
  needs QEMU off the mount: copy `qemu/` (with its libraries and pc-bios) once per version to
  e.g. `~/.cache/OpenStacks/qemu-<version>/` and launch it from there.
- **Microphone gaps** - capture works (off by default, setting + indicator, NOTES 10aa); open: Linux `pa` path untested, no host input device choice / input volume.
- **Shared clipboard gaps** - text works both ways on the native display (NOTES 10ae). Open:
  the VNC display mode has no clipboard (the bridge rides the controls channel, which only the
  native display opens; vnc.py already parses ServerCutText); Linux is built but not
  live-tested (Wayland's `ownsClipboard()` is unreliable, the text comparison covers it); no
  images/files; Android -> host text is cut at 16351 UTF-16 units by the guest's native hook
  (BlueStacks too); the output queue's short-write path and the 8 KiB line drop were only
  reviewed, not stress-tested with a slow reader.
- **Controls socket has no authentication** - the game-controls / clipboard channel
  (127.0.0.1, monitor port + 2000) accepts any local process, which can inject input or push
  clipboard text into the guest (and read the guest's copies). Pre-existing; a per-launch
  token in the chardev handshake would fix it [10ae].
- **Large hcalls crash system_server** - `getHostBoundBuffer` calls `xdbgBreak()` in the guest
  for a request above the in window (`VMSG_IN_SIZE` 0x40000, 262131 bytes of payload). Pre-existing
  and independent of the clipboard (its hook is capped at 16351 UTF-16 units, 49053 bytes, by
  the guest's own native code). Fix would be a larger window (BAR1 32 MiB: 8 slots x (2 MiB +
  256 KiB + 4 KiB)), after checking the BAR fits and the guest's `remap_pfn_range` copes [10ae].
- **Google sign-in seeding** - updating Chrome, Play Store or GMS over adb needs a Google
  account (a BlueStacks rule) [10h].
- **bst.version 5.22+ rules** - .config.db has per-app tweaks gated on prodversion_gte 5.22,
  and we report 5.21.550 [10i].
- **Magisk extras** - Zygisk is off and modules are untested. Magisk's db read fails early in
  boot, which the per-boot adb-shell grant works around [10t].
- **Hotfix rule-db / lib upkeep** - the HPP app patching itself is done (NOTES 10x,
  spec docs/re/hotfix_hpp_spec.md): `patches/all/30_hpp_hotfix.py` fetches the per-image
  libhpp64.so and ships the 225 `hotfix` rules extracted from BlueStacks' .config.db.
  Left open: the stock rule DB's own refresh source - com.bluestacks.home's
  `ConfigDbManagerService` (`configDbUrl`, `subscribeConfigDb`, base path
  `/public/appsettings/profiles/`) re-downloads /data/downloads/.config.db with fresh
  per-package rules (the image's factory config.db is older: 59 hotfix packages, missing
  e.g. Standoff 2). Our copy is a static snapshot committed as data, so newly listed
  games need a re-extraction (or pinning that URL). Same for the lib: a newer served
  so_version is only picked up on `--repatch` (BlueStacks checks hourly).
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
  string in its HD-MultiInstanceManager.exe), so add the version and key to
  `images.CLIENT_BUILDS`. Known builds: 5.21.550, and 5.22.290 (adds Tiramisu64). Their
  renderer DLL may differ from the installed one, so newer image re-releases are opt-in
  (`--build`) [10q].
- **More cleanup** - Lawnchair is the default home screen only because it's the only one
  installed. Lawnchair 15 on Pie64 needs a build that fixes Android 9. System apps (e.g.
  com.bluestacks.settings) would need a Root.vhd-level patch path [10r].