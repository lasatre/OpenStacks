# BlueStacks 5 "app hotfix" (HPP game patching) - implementation spec

Static + live RE, 2026-11-28. BlueStacks client 5.21.550.1031 (nxt), image Rvc64 (Android 11).
Live verification on the user's installed BlueStacks (adb root): Brawl Stars
(com.supercell.brawlstars) was launched and inspected via /proc/<pid>/maps.

Notation:
- HOME = guest `com.bluestacks.home` APK + vdex (BlueStacks home screen app; lives in the
  guest /data/downloads/com.bluestacks.home; its dex is CDEX inside the vdex, carved with
  vdexExtractor, disassembled with `vdexExtractor --dis`; cut views in hpp_work/home_dex/cut/).
- NB / NL = guest `libnativebridge.so` / `libnativeloader.so` in the **ART apex**
  (`/apex/com.android.art.release/lib64/`, patched by BlueStacks; stock AOSP has no such code).
- LIBBINDER = guest `/system/lib64/libbinder.so` (patched, BlueStacks symbols).
- HPP = `/data/downloads/.hpp/libhpp64.so` (the downloaded hook library; x86_64, SONAME
  libhpp.so, exports `hppa`, `hppb`, `hook_x86App`).
- The GL-graphics "HPP transport" (docs/re/hpp_spec.md, HD-Player HppHost.cpp) is a
  DIFFERENT, unrelated feature that only shares the name. "Enable HPP for %s" in Player.log
  is per-GL-connection bookkeeping, not patching.

## 0. TL;DR

Some games self-kill at startup (SIGILL / fault addr 0xdead0000 - the game's own
integrity/anti-tamper check) unless BlueStacks injects a hook chain into the game process:

```
/data/downloads/.hpp/libhpp64.so   (x86_64, downloaded per image from BlueStacks' cloud)
   -> dlopened into every hotfix-listed app's process by the patched ART-apex
      libnativebridge.so / libnativeloader.so (present in every stock BlueStacks image)
   -> hooks libart.so / libhoudini.so / dlopen, spoofs /proc files
   -> writes a per-app AArch64 hook lib code_cache/libarmhk.so (v2.0.185) into the game's
      data dir before the game's protected lib is loaded; the game then loads it from
      code_cache and the integrity check passes.
```

WHO decides to download the lib: `com.bluestacks.home` (`com.bluestacks.svc.utils.AppHotFix`).
WHEN: a background service cycle (com.bluestacks.svc.services.Master) started by home, then
every hour (0x36ee80 = 3,600,000 ms); at process start it always re-checks, and re-downloads
when the served `so_version` differs from the local pref `hotfix_version`.
WHAT it asks: `POST https://cloud.bluestacks.com/app_player/get_patch_so_file` -> JSON
`{"so_version": "...", "so_file_cdn_url": "https://.../so_patch/prod/<Image>/<ver>/libhpp64.zip"}`.
The per-app gate that triggers the load: `/data/downloads/.config.db` `"hotfix": "true"`
rules (225 packages), served by the guest `bstfilterapps` binder service, read from the
patched apex libs at app-process init.

## 1. Files and their roles (guest)

| path | mtime | role |
|---|---|---|
| `/data/downloads/.hpp/libhpp64.so` | replaced on update | x86_64 hook library (below) |
| `/data/downloads/.hpp/libhpp64.so.bak` | previous version | kept when the lib is replaced |
| `/data/downloads/.tmp/.pmf` + `/data/downloads/libpmf.so` | | separate "PMF" per-app patch-manifest feature (clashmini/clashofclans); read by NB but not needed by Brawl Stars |
| `/data/downloads/.tmp/.bstABI2Apps` (`10154;com.supercell.brawlstars`) | refreshed every boot | per-app ABI override (NB overrides `Build.CPU_ABI`/`SUPPORTED_ABIS` per app) |
| `/data/downloads/.tmp/.bstMemorySizeApps`, `.bstZeroMappedPageApps`, `.nsleep`, `.modelProp`, `.hpm`, `.bstXcpuApps` | idem | other per-app tweaks (`getMemorySize`, `isZeroMappedPageReqd`, `nsleep`, model spoof, xcpu) |
| `/data/downloads/.config.db` | | THE per-app rule store for the `bstfilterapps` service (5238 packages; keys `hotfix`, `hpp`, `GLMBRH`, `abilist`, `arch`, `XperfMode`, `vms`, `oh`, `xprop`, ...) |
| `/data/downloads/.config_user.db` | | user/override rules, same schema; the service re-reads it live (used by OpenStacks' 25_gl_map_host.py) |
| `<app>/code_cache/libarmhk.so` | written at game start | per-app AArch64 hook (v2.0.185, matches HPP's embedded version string `libsupercell_clv2.0.185`) |
| `<app>/code_cache/.hptc_kache_cell.<pkg>` | written at game start | per-app HPP cache blob (4.1 MB, encrypted/signed) |
| `/data/downloads/.xp/lib64/arm64/libefp.so`, `libstagefright_httpcommon.so` | | per-app library replacement (Xperf), optional |
| `/data/downloads/.tmp/cpu8`, `.tmp/cpufreq_3200`, `.oh/cpuinfo/<abi>/cpuinfo` | | cpuinfo spoofing for translated apps |

## 2. Download path (HOME)

`com.bluestacks.svc.services.Master` (a background component of home; its reload method
calls, in order: `reloadAppSettings`, `reloadAppsUpdates`, `reloadUpdateCdnApps`,
**`reloadAppHotFix`**, `reloadIapSettings`, then reschedules after 0x36ee80 ms = 1 h).
Evidence: HOME dis, Master private method at codeOff 871f4.

`com.bluestacks.svc.utils.AppHotFix` (HOME, AppHotFix.java):
- `reloadAppHotFix()`:
  1. `AppHotFixServiceGenerator.getClient(ctx).create(AppHotFixApiClient.class)` ->
     base url = `Constants.getBluestacksCloudBaseUrl(ctx)` (strings: `https://cloud.bluestacks.com`,
     `https://cdn3.bluestacks.com`).
  2. `getPatchSoFile()` (retrofit, path annotation `/app_player/get_patch_so_file`).
  3. Parses the JSON response: keys `so_version` + `so_file_cdn_url`. Empty strings (or
     `null` response for e.g. an unknown image) mean "no patch for this image" -> skip.
  4. Local version from shared prefs `hotfix_version` (per instance). If `so_version` equals
     the local one -> just refresh `hotfix_last_update_time`. Else -> `downloadHotFixFile(
     new HotFixFile(so_version, so_file_cdn_url))`.
- `isHotFixExpired()`: `Utils.isUpdateRequired(last_update_time, 3600000)` -> hourly refresh.
- `downloadHotFixFile(HotFixFile)`:
  1. `FileDownloaderApiClient.downloadFile(url)` (okhttp) -> `Utils.writeResponseBodyToDisk`.
  2. `Utils.unZipFile(zip, dest)` -> the zip contains `libhpp64.so` (77,670 B zip for v2.0.185).
  3. `Utils.copyHotFixFileAndChangeFilePermission(src, dst)` -> installs into
     `/data/downloads/.hpp/` with shell `mkdir /data/downloads/.hpp/`,
     `chmod 755 /data/downloads/.hpp/`, `chown system:system /data/downloads/.hpp/`.
     The previous lib is left as `.bak`.
  4. Saves prefs `hotfix_version` = so_version, `hotfix_last_update_time` = now.
- `getHotFixFileName()`: `"libhpp32.so"` if `ro.product.cpu.abilist64` is empty else
  `"libhpp64.so"`. `getHotFixPath()`: `"/data/downloads/.hpp/" + name`.

### 2.1 Live-verified API (2026-11-28, plain requests, no auth)

```
GET https://cloud.bluestacks.com/app_player/get_patch_so_file?oem=nxt&player_version=5.21.550.1031&android_image=Rvc64
-> {"so_file_cdn_url":"https://ak-build.bluestacks.com/public/appsettings/so_patch/prod/Pie64/v2.0.185/libhpp64.zip",
    "so_version":"v2.0.185"}
```
- `oem=nxt` alone -> `null` (player_version and android_image needed).
- Per image: Rvc64 (5.21.550) -> v2.0.185; Pie64 (5.21.550) -> v2.0.226; Nougat32 ->
  `so_patch/prod/Nougat32/v2.0.140/libhpp32.zip`; unknown image -> `{"so_file_cdn_url":"","so_version":""}`.
  (The CDN path bucket always says `Pie64` for the 64-bit versions - server-side quirk; the
  artifact is what the image uses.)
- The zip for Rvc64/v2.0.185 is byte-identical (sha256 78dc468d...) to the libhpp64.so
  installed in the guest. No special UA/cookies needed for the API or CDN.
- The in-app client POSTs a form body built from `bst.*` system properties: `android_id`,
  `android_image`, `campaign_hash`, `country`, `guid`, `hypervisor`, `install_id`,
  `instance`, `locale`, `machine_id`, `oem`, `player_version`, `session_id`,
  `version_machine_id`, `instance_abi` (int derived from `bst.abi_list`),
  `installed_apps`; UA `Mozilla/5.0 (Macintosh; Intel Mac OS X 10.12; rv:50.0)
  Gecko/20100101 Firefox/50.0 HomeServices/7104`. None of it is required (verified).

## 3. Load path (why it reaches the game process)

Both apex libs are patched (present in every stock BlueStacks image; stock AOSP has no such
code). BlueStacks symbols/strings (lib64 copies; lib copies identical):

Trigger summary (guest `com.bluestacks.home` service receivers, HOME dex): the Master
reload cycle runs on **boot** (BootReceiverBSServices), on **package install/modify**
(PackageModifiedRecevier / InstallAppBroadcastReceiver) and **hourly**; the rule DB itself
is fetched/refreshed by `com.bluestacks.svc.services.ConfigDbManagerService`
(`configDbUrl`, `subscribeConfigDb`) which writes `/data/downloads/.config.db` (engg
variant `engg_config.db`).

NB `libnativebridge.so` (20,344 B, ART apex): strings `/data/downloads/.hpp/libhpp64.so`,
`libbinder.so`, `bstIsHotFixApp`, `hppa`, `hppb`, `bst_nbpname`, `.bstXarchApps`,
`.bstAbilistApps`, `.pmf`, `/data/downloads/libpmf.so`, `.xp/lib64/arm64/libefp.so`,
cpuinfo spoof paths, and hardcoded inline compares for `jp.co.mixi.monsti.monsterstrike` /
`monsterstrikeTW`.
- `PreInitializeNativeBridge(appDataDir, instruction_set)` (0x34a0): takes the app data dir
  basename (== package name), stores it in a static struct (bss 0x74f0, 256 B; exported via
  `bst_nbpname()`), builds `<dir>/code_cache`, and bind-mounts a per-abi cpuinfo over
  /proc/cpuinfo and /etc/cpuinfo (`/data/downloads/.oh/cpuinfo/<abi>/cpuinfo`, fallback
  `/system/lib64/<abi>/cpuinfo`).
- `InitializeNativeBridge` (0x3a60): JNI block reads `android.os.Build` and per-uid checks of
  `/data/downloads/.tmp/.bstXarchApps` (0x3c2e, getuid) and `.bstAbilistApps` (0x3ecf)
  (helper at 0x3960: file + uid + arg 0x40), then OVERRIDES `Build.CPU_ABI`, `CPU_ABI2`,
  `SUPPORTED_ABIS`, `SUPPORTED_32_BIT_ABIS` per app (SetStaticObjectField) - the per-app ABI
  forcing feature.
- Static-init block at 0x4c00: `dlopen("libbinder.so")` -> `dlsym("bstIsHotFixApp")` ->
  `bstIsHotFixApp(&name)` -> if true: `dlopen("/data/downloads/.hpp/libhpp64.so")` ->
  `dlsym hppa`/`dlsym hppb` -> cache both -> `hppb(&name)` immediately.

NL `libnativeloader.so` (319,488 B): strings `/data/downloads/.hpp/libhpp64.so` (x2),
`bstIsHotFixAppByUid`, `bst_isXPerfMode`, `bst.enable_high_fps`, `hook_x86App`, `nopreload`,
`/data/downloads/.xp/.../libstagefright_httpcommon.so`. Patched code at 0x225e5..0x22940 and
0x238ee/0x3f00c: the same gate by uid (`bstIsHotFixAppByUid` dlsym'd from libbinder.so), then
`dlopen("/data/downloads/.hpp/libhpp64.so")` + `dlsym("hook_x86App")` and a call - a second,
independent trigger on the library-load path.

LIBBINDER `/system/lib64/libbinder.so` (795,744 B) exports the C wrappers
`bstIsHotFixApp(char*)` (0x5f1e0) and `bstIsHotFixAppByUid(int)` (0x5f380) plus the full
BlueStacks filter client (`android::BstFilterAppsManager::*`: `isHotFixApp(String16)`,
`isLoadLibHackReqd`, `isPreloadBstHookLibraryApp`, `isHppEnabled`, `isXarchApp`, `isXArmApp`,
`getMemorySize`, `isZeroMappedPageReqd`, `isShowOrigCpuinfoArmApp`, ...). Each is a binder
transaction to the guest system service `bstfilterapps`
(com.bluestacks.server.BstFilterAppsService), whose rule store is
`/data/downloads/.config.db` (+ `.config_user.db`, re-read live; verified in the GLMBRH fix,
NOTES 10w).

Rule evidence in the extracted `.config.db` (2,243,889 B, JSON `{"packages":[{"pkgname",
"rules":[...]}]}`): 225 packages carry `"hotfix": "true"` rules (gated by `oems`,
`countries`, `prodversion_gte`, `android_images`, `modelProp`), including
`com.supercell.brawlstars` (rule with `EnableImageDetection`, `soft` activity and
`prodversion_gte 5.21.500.0`) and `com.axlebolt.standoff2`. Full list extracted to
hpp_work/hotfix_packages.json. Related keys in the same file: `hpp` (GL transport list),
`abilist`, `arch` (arm/x86 forcing), `XperfMode`, `vms` (memory size), `xprop`, `modelProp`,
`GLMBRH`, ...

Service side (guest system_server, from the BstFilterAppsService decompile): the binder
service `bstfilterapps` is started by SystemServer.startBootstrapServices; transaction
codes `isHppEnabled`=83, `isHotFixApp`=84, `isPreloadBstHookLibraryApp`=65. It loads rules
from `/data/downloads/.config_user.db`, then `.config.db`, then the FACTORY `config.db`
shipped inside the image (OpenStacks' debloat patch keeps it; the factory list has 59
hotfix packages incl. com.supercell.brawlstars but NOT com.axlebolt.standoff2), and watches
/data/downloads with a FileObserver for hot reload. `"hotfix": "true"` -> the hotfix app
list; `"hpp": "false"` -> disables the GL-transport HPP per app (it is ON by default for
every package); `"pbhl"` -> preload-hook-library list (no in-image caller; likely consumed
by libhpp64.so itself).

## 4. What libhpp64.so does (summary)

x86_64 ELF, SONAME `libhpp.so`, NEEDED libc/libm/libdl (bionic); 174,568 B (v2.0.185) /
166,920 B (v2.0.167, the .bak). Exports `hppa`, `hppb`, `hook_x86App`.
Strings: hooks `libart.so`/`libhoudini.so` (ARM-on-x86 translation), `android_dlopen_ext`,
spoofs `/proc/self/{maps,stat,cmdline,cpuinfo}` (hide the hook and the translation),
reads `/data/downloads/.tmp/cpu8`, `/data/downloads/.tmp/cpufreq_3200`,
`/data/downloads/.oh/cpuinfo/arm64/cpuinfo_8`, `/mnt/windows/Bst` (host shared folder),
drops `/code_cache/libarmhk.so` into the target app, and embeds hundreds of protected game
package names (supercell/klab/ubisoft/netease/tencent/hoyoverse/yostar/...), per-game target
lib names (`libsupercell_boombeach.so`, `libsupercell_hayday.so`, `libsupercell_clv2.0.185`)
and `libarmhk.so`. `libarmhk.so` (48,640 B, AArch64, clang 17.0.2, "kernel 4.9.148...") is
the ARM-side half: strings `AnoSDKGetReportData`/`AnoSDKIoctl` (NetEase anti-cheat SDK),
`libhoudini.so`, `libart.so`, `libnb.so`, `libTTMachineCore.so`. Together they satisfy the
game's integrity check so the deliberate 0xdead0000 self-kill never happens.

Live proof (Rvc64, Brawl Stars launch): the game process (pid 5663) had
`/data/downloads/.hpp/libhpp64.so` and `/data/data/com.supercell.brawlstars/code_cache/
libarmhk.so` both mapped; libarmhk.so's mtime equals the launch time; neither lib was mapped
in zygote(64) (not a preload), no `wrap.*` property, no LD_PRELOAD in the app environment.

## 5. OpenStacks integration plan

The loader (patched ART apex libs) and the rule service are ALREADY inside the OpenStacks
guest (same Root.vhd; the apex libs ship in every BlueStacks image). OpenStacks strips
com.bluestacks.home (the downloader), so the guest never downloads the lib and nothing
installs `/data/downloads/.hpp/` - that is the only gap. Two pieces, both by the established
ramdisk-patch mechanism (cf. patches/all/25_gl_map_host.py):

1. **The library**: fetch once at image-prepare/repatch time
   `GET https://cloud.bluestacks.com/app_player/get_patch_so_file?oem=nxt&player_version=<pv>&android_image=<Image>`
   -> download `so_file_cdn_url` (plain zip) -> extract `libhpp64.so` (Nougat32:
   `libhpp32.zip`) -> record `so_version` + sha256 in the image manifest (update = re-run
   `--repatch`, mirroring home's hourly pref check). Ship it in the boot ramdisk as
   `boot/ost/hpp/libhpp64.so`; the boot script (stage2 hook, like 25) copies it to
   `/data/downloads/.hpp/` with `chown 1000:1000` + `chmod 755` every boot (same commands
   home uses). Optional `OST_HPP_PIN=<sha256>` to hard-pin instead of following updates.
2. **The rules**: merge the 225 hotfix packages (their real rule entries from BlueStacks'
   .config.db, 74 KB JSON) into `/data/downloads/.config_user.db` - the same file the
   25_gl_map_host patch already writes, so the two patches must merge their `packages`
   arrays (25 runs first alphabetically; 30 loads what's there and appends). The rule
   service answers `bstIsHotFixApp` from it; per-app gates (image/version/country) are
   preserved by keeping the original rule objects.

No `.tmp` lists are needed for the hotfix path (ABI override / pmf / xperf are separate
features and stay inert, as today). If a game still misbehaves, revisit `.tmp/.bstAbilistApps`
(Build ABI override) and `.xp/` lib replacement.

## 6. Open items
- ~~Source URL of the stock `.config.db`~~ found (NOTES 10aj.2): `GET https://cloud.bluestacks.com/get_config_file_info`
  (no parameters) -> 302 to `https://ak-build.bluestacks.com/public/appsettings/config_db_files/.config.db_<unix time>`.
  OpenStacks refreshes the hotfix subset from it (patches/_hpp.py); the committed
  patches/assets/hpp_hotfix_rules.json is the offline fallback.
- `hook_x86App` vs `hppa`/`hppb` call argument details inside libhpp64 (only string-level
  RE so far); not needed for integration.
- Whether `.bak` renaming is done by home or by libhpp itself.
- Deep-dive of `.pmf` / `libpmf.so` (separate patch-manifest feature; clashmini/clashofclans)
  and the `.xp/` per-app library replacement (XperfMode).
- `libnativeloader.so` also honors `bst.enable_high_fps` gating around `bst_isXPerfMode`
  (high-fps XPerf feature; unrelated to the hotfix).

## 7. What was implemented (patches/all/30_hpp_hotfix.py)

- Fetches the per-image lib once at image-prepare/`--repatch` time
  (API + zip verified byte-identical to what BlueStacks itself installs), caches it in
  deps/hpp/<Image>/<so_version>.zip, ships it inside the boot ramdisk as
  `boot/ost/hpp/libhpp64.so` (Nougat32: libhpp32.so), and installs it every boot to
  `/data/downloads/.hpp/` (chown 1000:1000, chmod 755 - home's own commands) from a
  stage2.sh hook (same pattern as 25_gl_map_host.py).
- Merges the 225 hotfix package rules (BlueStacks' own entries) into
  `/data/downloads/.config_user.db` (same file 25 writes; merged by pkgname, `*` wildcard
  kept last). With that, BstFilterAppsService answers isHotFixApp the same way real
  BlueStacks does, the in-image loader dlopens the lib, and the game's own hook
  (code_cache/libarmhk.so) is created by libhpp itself - no guest-side changes needed.
- Env knobs: `OST_HPP_PLAYER_VERSION` (default 5.21.550.1031, must match the reported
  bst.version), `OST_HPP_PIN=<sha256>` (hard-pin), `OST_HPP_OFFLINE=1` (cache only).
- No-op when the download fails and the cache is empty (games stay unsupported as today).
- Untested on hardware: the next step is a real instance run with Brawl Stars installed
  (boot, launch, expect no 0xdead0000; check /proc/<pid>/maps for both libs).
