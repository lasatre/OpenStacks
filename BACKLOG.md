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

## Game controls (cont.)
- **Aim-mode camera spins on big mouse moves (Pan re-centre teleport)** - the real cause,
  found by logging Pan finger coords (OST_PAN_LOG): host motion is clean (raw input, below),
  and Pan's finger slides smoothly, but when it leaves the view it re-centres by lifting and
  re-pressing at the anchor (runtime.py `_move`, `_out`). That is an instant position
  teleport (e.g. y 0 -> 37), and games that drive the camera from the touch's absolute
  position (Fall Buddies) read each teleport as a reverse swipe -> spin. Happens often on
  vertical motion (the finger crosses the whole screen height in ~4 events, 17 re-centres in
  one burst). Re-pressing on a different contact id did NOT help (the game keys on position,
  not id). Likely fix: sequence the re-centre so the guest sees a real touch-up gap before
  the re-press (a frame/ms delay, cf. the Tweaks 0x800 state-10 path which already waits
  20ms), or RE BlueStacks' exact Pan re-centre timing. Needs live testing per game.
  DONE this round (keep): RAWINPUT (WM_INPUT) relative deltas while locked in gr_render.c,
  replacing `GetCursorPos - center` (which clamped at the window edge); the visible cursor is
  only parked+hidden. This is a genuine fix but orthogonal to the spin above.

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
  line. Harmless with loglevel=3, but it fills dmesg [10m, 10n].

## Guest integration
- **Unanswered host calls** - methods 3, 5, 6, 8, 10, 22, 44, 62 and others are rejected
  (24, 7 and 68 are answered). They all share one reply window, so a call that reads its answer
  from a different offset than the reject path writes sees stale bytes; that's how
  IsAppLaunchAllowed and Android 13's su broke. Audit each hcall*Rpc reply format in
  libhostcall_jni and answer them explicitly [10o, 10t].
- **gcal host->guest calls** - the channel is parked, so nothing sends BlueStacks host
  commands (open URL, install from host, etc.) [10n].
- **Live shared folder** - files move over adb (Files window, drag & drop) [10s]. A mounted
  host folder needs the VBoxSharedFolders HGCM service in vmmdev; vboxsf.ko already loads
  and only stubs answer.
- **Microphone** - bstaudio capture delivers silence [10g].
- **Shared clipboard** - copy/paste between the host and the guest doesn't work. The VNC
  console already parses ServerCutText / extended clipboard; the native display has no
  path. Options: BlueStacks' own clipboard host calls (find them in libhostcall_jni), or an
  adb-based bridge (`cmd clipboard` / a small guest helper) polled by the player.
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