# Game compatibility: which Android version for which game

Tested with **OpenStacks 0.5.0, December 2026**, on one Windows PC (Windows 11, WHPX, the open
renderer). This is a snapshot, not a promise: games update, and a result here says "it worked
when we tried it", not "it will always work". Every game was tried on every Android version in the table; where one cannot be installed, that is the result.

If you only read one thing: **start with Android 11** unless this page says your game needs
something else. It is the version most games were checked on, and nearly everything on the list
ran there.

## What the results mean

| Word | Meaning |
|---|---|
| Works | Started and reached its menu, login screen or first playable screen. Nothing was played for long and no online matches were joined. |
| Broken | Crashed, showed a black or white screen, or never got going. The note says what we saw. |
| Flaky | Worked on some tries and crashed on others. The note says how often. |
| Not installable | The game's own file refuses to install on this Android version (it needs a newer one). |

We never signed in, created accounts, bought anything or joined online matches. "Works" for an
online game means "reached the login or home screen", not "tested a full match".

## Results by game

Android 7 = the `Nougat` image, 9 = `Pie`, 11 = `Rvc`, 13 = `Tiramisu` (the name shown when you
pick the version in New instance).

| Game | Android 7 | Android 9 | Android 11 | Android 13 |
|---|---|---|---|---|
| **Free Fire MAX** (`com.dts.freefiremax`) | Works: login screen after its consent and storage prompts | Works: login screen after its consent and storage prompts | Works: login screen | Works: reaches the login screen. May freeze later in a session, see issue #14 |
| **Free Fire** (`com.dts.freefireth`) | Works: login screen after its consent and storage prompts. The first try stayed black, the second was fine | Works: login screen after its consent and storage prompts | Works | Works to its menu; the same freeze risk as Free Fire MAX (issue #14) |
| **Free Fire India** (`com.garena.game.ffi`) | Works: login screen after its consent and storage prompts | Works: login screen after its consent and storage prompts | Works: login screen, but flaky: the first two tries crashed, the third was fine | Broken: crashes within about 40 seconds of the start and drops back to the home screen. Checked twice: also after the Android 13 patch-library fix of this release (the fault is in the game's Unity thread) |
| **Roblox** (`com.roblox.client`) | Not installable: needs Android 8 or newer (minSdk 26) | Works: sign-in screen | Works: home screen | Works: home screen |
| **Stardew Valley** (`com.chucklefish.stardewvalley`) | Broken: white screen, restarts over and over | Broken: black screen | Broken: black screen, game process stays up | Works |
| **Brawl Stars** (`com.supercell.brawlstars`) | Not installable: needs Android 10 or newer (minSdk 29) | Not installable: needs Android 10 or newer (minSdk 29) | Works | Works since the fix in this release: loads, no crash loop. Before it, an Android 13 instance made with the older 5.22.290 download crashed every app (see below) |
| **Standoff 2** (`com.axlebolt.standoff2`) | Broken: black screen after the storage prompt. The game refuses to run on emulators | Broken: black screen after the storage prompt. The game refuses to run on emulators | Broken: black screen. The game refuses to run on emulators | Broken: drops back to the home screen right after the start. The game refuses to run on emulators |
| **Minecraft** (modded, ARM-only APK, `com.mojang.minecraftpe`) | Not installable: needs Android 10 or newer (minSdk 29) | Not installable: needs Android 10 or newer (minSdk 29) | Broken: exits at launch (issue #26) | Broken: exits at launch (issue #26) |
| **Fall Buddies** (`com.kitkagames.fallbuddies`) | Works: age gate screen | Works: age gate screen | Works | Works: age gate screen |
| **Toca Kitchen 2** (`com.tocaboca.tocakitchen2`) | Not installable: needs Android 9 or newer (minSdk 28) | Works: start screen, but flaky: the first two tries went back to the home screen | Works | Works: start screen |
| **Fishing Food** (`com.dicedpixel.fishingfood`) | Broken: crashes at launch and drops to the home screen (2 of 2 tries) | Works: first playable screen | Works | Works: first playable screen |
| **Iron Ball 2** (`com.pronetis.ironball2`) | Broken: black screen after the app's own start-up error | Works: menu | Broken: crashed to the home screen on 4 of 4 tries (an earlier test run had it working)| Works: menu |
| **I Am Monkey** (`com.NewFolderGames.IAmMonkey`) | Not installable: needs Android 11 or newer (minSdk 30) | Not installable: needs Android 11 or newer (minSdk 30) | Works | Works: start screen |
| **Car** (`io.heseri.car`) | Broken: crashes at launch and drops to the home screen (2 of 2 tries) | Flaky: reached its start screen on 1 of 5 tries, the others crashed (an earlier test run had it working) | Works | Works |
| **Dinosaur Evolution** (`com.dino.runnergames.adventure.evolution`) | Broken: crashes at launch and drops to the home screen (2 of 2 tries) | Works | Works: terms screen | Works: loading screen |
| **Hide Ball** (modded APK, `com.hide.ball.mod`) | Broken: crashes at launch and drops to the home screen (2 of 2 tries) | Works: first playable screen | Broken: crashes to the home screen (3 of 3 tries) | Works: reaches the first puzzle after the notification prompt was allowed, stays up for 2 minutes |
| **Draw Car** (`com.higame.draw.car`) | Broken: crashes at launch and drops to the home screen (2 of 2 tries) | Broken: crashes with the app's own Kotlin error, then comes back showing nothing | Broken: the same app error, comes back showing nothing | Broken: the same app error, back to the home screen |

## Rules of thumb

**ARM-only games.** Many phone games ship only ARM code. OpenStacks runs them through a
translator (houdini, the same one BlueStacks uses). It works for most games but is a different,
slower and sometimes crashier path than a game that has native PC (x86) code. Android 11 and 13
each have their own translator version, and the result can differ between them: Stardew Valley's
ARM build is black or white on Android 7, 9 and 11 but fine on 13. If a game fails on one version,
try another before giving up.

**Free Fire on Android 13.** It starts, but long sessions can freeze (issue #14, a problem inside
the translator). On Android 11 the Free Fire game we tried was fine. Free Fire India crashed on
Android 13 in this test; it reached its login screen on Android 7, 9 and 11 (on 11 only after two crashed tries).

**Games that refuse emulators.** Some games detect an emulator and quit or show a black screen
(Standoff 2). BlueStacks itself fixes some of these by patching the game while it loads; see
the next section. OpenStacks ships only the same support BlueStacks ships, nothing more. If a
game checks for an emulator and is not on BlueStacks' list, it will not run here either.

**Modded or ARM-only APKs.** A sideloaded APK with only ARM code is the hardest case: the whole
game, not just a helper library, runs through the translator. Modded Minecraft crashes when a
world loads (issue #26), and BlueStacks has the same problem. The official Minecraft from the Play
Store ships PC-native code and does not have this problem.

**Old Android versions.** Android 7 and 9 are lighter and start quicker, but many current games
need newer system parts. Use them for older or simpler games, not as the default. Some games cannot be installed at all there: Brawl Stars and Minecraft need Android 10 or newer, I Am Monkey Android 11, Roblox Android 8, Toca Kitchen 2 Android 9. Several ARM-only Unity games that run on 9 and newer crash at launch on Android 7.

## Games that need BlueStacks' app patching

A few games (Brawl Stars, Standoff 2 and about 220 others on BlueStacks' list) only run on
BlueStacks because it patches them as they load. OpenStacks downloads BlueStacks' list and the
matching patch library for each Android version and applies it to games on that list. It
happens automatically; there is nothing to set up.

| Android version | Gets the patch library |
|---|---|
| 7 | Yes |
| 9 | Yes |
| 11 | Yes |
| 13 | Yes, for instances OpenStacks downloaded from BlueStacks build 5.22.290 or later (every Android 13 download, including the older 5.22.290 one, since this release). An instance whose download version is not recorded gets none |

The list and the library refresh themselves about once a day when you start an instance (turn this
off in Settings > Online checks). Anti-cheat and sign-in checks of the games themselves are not
bypassed: a game that bans emulators for its own reasons stays banned.

### The Brawl Stars crash on Android 13, fixed

On an Android 13 instance created from the 5.22.290 download, every app crashed as soon as Brawl
Stars was on the screen (and the game itself never started). The cause was a missing patch
library on that image. This release adds it. After the update the instance re-prepares itself the
next time you start it; there is nothing to do. Tested: Brawl Stars loads and stays up for more
than two minutes (we did not play).

## How to pick an image

1. Is your game listed above? Use the version marked Works for it.
2. Not listed: try **Android 11** first.
3. It crashes at once, shows a black or white screen, or the game says the device is not
   supported: make a second instance with another Android version (instances do not affect each
   other) and try there.
4. It is an old or tiny game: Android 9 or 7 are fine and cheaper on memory.
5. Instances take disk space; delete one you do not need (Delete has an option to remove its disks
   too).

## Reporting a game

Open an issue at <https://github.com/lasatre/OpenStacks/issues> with:

- the game and where you got it (Play Store version number, or "sideloaded APK");
- OpenStacks version and the Android version of the instance;
- what you saw (black screen, crash after N seconds, stuck loading...) and when;
- if it crashes: connect with `adb connect 127.0.0.1:<port>` (the port is in the manager) and send
  the end of `adb logcat -d` right after the crash, and the instance's `logs/<name>.qemu.log`
  from the data folder.

Please do not post account details or tokens. A result for a game or version not on the list is
especially welcome.

## Technical notes

- The images are BlueStacks' own: Nougat32/64 (Android 7), Pie64 (9), Rvc64 (11), Tiramisu64
  (13). Android 11 uses houdini 11.0.1 and Android 13 uses 13.0.1 (both obfuscated); that is why
  an ARM game can behave differently between them.
- The app patch ("hotfix", NOTES 10x, 10aj) is a hook library (`libhpp`) that BlueStacks' own
  loader code in the image dlopens for packages on its rule list (226 hotfix packages in the
  December 2026 list). Lib versions in use: Nougat v2.0.140, Pie v2.0.228, Rvc v2.0.185, Tiramisu
  v2.0.229. Each is sha256-pinned (`patches/assets/hpp_known_libs.json`); a newer one is only
  used after an OpenStacks release lists it, or if you opt in under Settings > Online checks.
- Tiramisu64's lib is only served to BlueStacks clients of build 5.22 or later; the first
  Android 13 images come from 5.22.290. Instances from 5.22.290 were held back from the lib until
  it was seen working on 5.22.296 (NOTES 10aj.6); NOTES 10ao.1 lifts that. Without the lib the
  loader's hook points still run: app processes fault at `0xdead0000`.
- Test method: each game started with the launcher intent, left alone for 2 minutes, a screenshot
  at 20 seconds and at 2 minutes and the crash buffer taken. The first runs used no taps; in the
  full matrix, system permission prompts and plain consent screens were accepted to get past them (no sign-in). Evidence: `work/evidence/full-test/` (local, not in the
  repository), `work/evidence/fix-050/` and `work/evidence/game-matrix/` (with `results.md`: every
  cell with its APK version and ABI splits).
- Every game was tested from one pulled APK set (all `pm path` files plus OBB) installed on all four
  images and checked by sha256: stored in `work/ost-game-apks/<package>/<versionCode>/` on the test
  PC (manifest.json lists versions, hashes and ABI splits). Most are ARM-only (arm64 libraries run
  through houdini); Roblox ships an x86_64 split. Every image reports the same ABI list
  (x86_64, x86, arm64-v8a, armeabi-v7a, armeabi). Results vary a little from run to run on the
  ARM games; cells marked Flaky say so.
- Open problems: Free Fire freeze on Android 13 (#14), ARM-only Minecraft (#26): see
  [BACKLOG.md](../BACKLOG.md).
