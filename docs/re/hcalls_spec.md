# Host calls (hcal, guest -> host): every method, its reply, and what OpenStacks should answer

Status: implemented in `qemu/hw/misc/bst_vmsg.c` and `frontend/openstacks/guestlink.py` (NOTES 10ah.2); section 6 lists what differs from the proposal below. The `work/` paths named in the sources are local analysis files and are not in the repo.

Static analysis only (nothing was run). Evidence tags: [C] confirmed in code, [I] inferred, [D] design decision.
Sources (all under `dev/work/re_backlog/` unless noted):

* guest `libhostcall_jni.so` per image (copies in `work/re_clipboard/<Image>/`), disassembled to
  `dis/hc_<Image>.dis`; method ids and request/reply code extracted by `scripts/rpcs.py`, `scripts/post.py`
  into `ids_<Image>.txt`, `post_<Image>.txt`.
* guest `libgcall_jni.so` (BstCommandProcessor's native lib, also contains its own copy of every
  `hcall*Rpc`) -> `dis/gc_<Image>.dis`.
* guest `bstvmsg.ko` per image (`work/re_storage/initrd_<Image>/boot/bstmods/`) -> `dis/vmsg_<Image>.dis`.
* Java: `svc_T/` and `svc_R/` (jadx of Android 13 / 11 `services.jar`), `fw/src_T/` (Android 13
  `framework.jar`), BstCommandProcessor sources (`work/re_gamepad/cp_jadx` = Tiramisu,
  `work/re_storage/sys_{Pie64,Rvc64}/BCP_src`).
* HD-Player 5.21.550 (`work/HD-Player.exe`, Ghidra via REA): `hcallDecode` = **0x1402ddf20**
  (pseudocode saved in `hcallDecode.c`), extra handlers in `hdp_clbk_more.c`.

## 0. Summary

* Ids are identical on Nougat64, Pie64 and Rvc64 (1..64). Tiramisu64 adds 65..71 (71 sits between 40
  and 41 in the file but has id 0x47). [C] `ids_*.txt`
* **Every method except 1, 5 (pre-Tiramisu) and 68 reads exactly one u32 status at out+0**
  (`processRequest` returns the out-window pointer, the Rpc does `xmem_cpy(&st, out, 4)` and returns
  `st`). [C] (`post_*.txt`, e.g. Tiramisu `hcallOnOrientationChangedRpc` 0x1dc60: `movl $0,0x8(%rsp);
  xmem_cpy(rsp+8, rax, 4)` right after `processRequest`).
* HD-Player answers every method it knows by writing the handler's return value at out+0; every
  handler except GetProps(1), GetTimeInfo(5) and IsAppLaunchAllowed(24) returns **0**. [C]
* The guest never crashes on a *wrong* status: all Java callers only log a non-zero value. The only
  hard failure is the kernel path: if the poll word reads **2** the ioctl returns -EINVAL and
  `VmsgGuestClient::processRequest` calls `xdbgBreak()` (SIGTRAP + exit(1)) - that kills system_server
  for any binder-routed hcall. OpenStacks never writes 2. [C] bstvmsg.ko `vmsgIoctlProcessRequest`
  (Tiramisu 0x2e4: `cmp $0x2,%edx; je -> printk, return -EINVAL`), libhostcall 0x24a86 -> `xdbgBreak`.
* OpenStacks' generic reject (`bst_vmsg.c` "rejected method") writes 0 at out+in[8] and -1 at
  out+in[8]+4 - the GetProps layout. For every other method in[8] is the first *argument* (a string
  length, a bool, an int), so the reject scribbles at a meaningless offset and **leaves out+0 stale**.
  When in[8] is 0 (a `false` bool, or a no-argument method whose in+8 holds stale bytes from an earlier
  request) it writes nothing at all.
* Real impact found (beyond 24 and 68, already fixed):
  1. **Method 5 GetTimeInfo on Nougat/Pie/Rvc** reads an 8-byte time and a timezone string from the
     window and, if the stale status word is 0 and the stale time non-zero, *sets the guest clock*
     (`AlarmManager.setTime`) and timezone (`bst.host_timezone`; `setTimeZone("")` -> fallback
     "Asia/Calcutta"). Today it is saved only because the stale status is usually non-zero. It is also
     the feature BlueStacks uses to give Android the host's timezone, which OpenStacks lacks.
  2. **Method 68 GetDeveloperMode (Tiramisu su / libgcall)**: the guest requires value==1 **and**
     status (out+4) == 0. OpenStacks writes only out+0; out+4 is whatever the slot held (props text
     if the cid was last used by `bstconf`). Fragile.
  3. Everything else only produces "rval = N" warnings in logcat (BACKLOG's 3, 5, 6, 8, 10, 62 included).
* Recommended change [D]: replace the generic reject by "**status 0 at out+0 (and 0 at out+4)**" for
  every method, plus explicit handlers for 1 (unchanged), 5, 24 (unchanged), 68 (add out+4=0), and
  forward a few to the front-end (9, 10, 26, 54, 62, 70). See section 4.

## 1. Transport facts needed for the table

### 1.1 Request [C]
`getHostBoundBuffer(n)` returns the mmap'ed in window (`this+0x18`); the Rpc writes
`u32 method, u32 msglen (= n, whole message incl. header), args...`, then `processRequest(buf, n)`:
`ioctl(fd, 0x7603)` (kernel writes cid to BAR0+0x30, then sleeps while the poll word is 1) and returns
`this+0x20` = in window + (hostOff - guestOff) = **the out window**.
String args are `u32 n (= strlen+1), n bytes incl. NUL`, packed with no padding. Bools are a u32 whose
low byte is the value (`lea 0x17(%rsp)` single-byte stack slots copied as 4 bytes, so the upper 3
bytes are stack garbage - QEMU must test only the low byte).

### 1.2 Who owns which connection (one out window per connection) [C]
| connection | opened by | methods that use it |
|---|---|---|
| system_server `BstHostCallService` (binder service `bsthostcall`, `native_init` in libhostcall_jni) | SystemServer.java:918 | **all** calls made through `BstHostCallManager` from services, framework and apps (BstCommandProcessor included) |
| BstCommandProcessor `libgcall_jni` `hcallLibInitGuest` (persistent) | BCP start | 5, 34..42, 49, 70, 71 (completion replies to gcalls) and 31 (Pie) |
| `hcallIsDeveloperModeLocked` (libgcall_jni, connect/flock/disconnect per call) | Tiramisu su | 68 |
| `/boot/bin/bstconf` (same VmsgGuestClient code) | boot | 1 |

So a stale word in system_server's window is the last answer of *any* binder-routed hcall (today:
1 after hcall 24, 0 after 7/18/22/44).

### 1.3 HD-Player side [C]
* Service `hcal` registered at 0x1402d87e0 (`FUN_140467770('hcal', 2, 0x4000, 0x4000, cb)`) - **in and
  out windows are 16 KiB** in BlueStacks.
* Request callback 0x1402d8850: if shutting down (`global+0x118`) returns 1 (stay pending); else
  `ok = hcallDecode(0, in, 0x4000, out)`; returns `ok ? 0 : 2`. hcallDecode returns false only for
  `len < 8` and for an id outside 1..64 (default case logs "invalid"). [C]; that the callback value
  becomes the guest poll word is [I] (matches the kernel's 0/1/2 states).
  => On real BlueStacks 5.21.550 the Tiramisu-only ids 65..71 would hit the error path; Tiramisu ships
  with 5.22 whose HD-Player presumably knows them.
* Handler addresses (case -> function, all write their int return at out+0 unless noted): table below.

## 2. Reply formats that are not "u32 status at out+0" [C]

| id | images | guest reads | HD-Player writes |
|---|---|---|---|
| 1 GetProps | all | request `[1][0x14][bufLen][?][4]`; reply: bufLen bytes of props text at out+0, u32 outWritten at out+bufLen, **status at out+bufLen+4** | `plrGetPropsHcall` (0x1402d91b0) |
| 5 GetTimeInfo | Nougat, Pie, Rvc | request `[5][0x14][8][tzlen][tzlen]` (tzlen = 0x100 from libgcall 0x16fc2 Pie); reply **u64 msecsUTC at out+0** -> `*arg0`, **tz string at out+8** (tzlen bytes) -> `arg1`, **status at out+8+tzlen** | `FUN_1403e5850` (NtpClient `ntpGetTime`): msecs = NTP time (0 on NTP timeout), tz = `QTimeZone::id()` (IANA, e.g. "Europe/Berlin"; "Asia/Calcutta" if it does not fit), status 0 |
| 5 GetTimeInfo | Tiramisu | request `[5][8]` only, status at out+0 (the time then comes back as gcall 0x3fe with arguments, gcal spec) | (5.21.550 decodes it as the old layout - mismatch, not our concern) |
| 24 IsAppLaunchAllowed | all | copies 4 bytes into a 1-byte stack slot and returns that **byte** (non-zero = allowed) | `*out = (u8)FUN_140063a40(pkg, fromRecents)`: 1 unless HD-Player already has that package open in another tab (then it switches tabs and returns 0) |
| 68 GetDeveloperMode | Tiramisu | **value u32 at out+0, status u32 at out+4**; caller `hcallIsDeveloperModeLocked` (libgcall 0x2d320): `result = (value == 1 && status == 0)` | not in 5.21.550 |

Pie's GetTimeInfo consumer (libgcall Pie 0x16fa0): `rc = hcallGetTimeInfoRpc(&ms, tz, 0x100); if (rc == 0 && ms != 0) gcallSetTimeInfo(ms, tz)` -> Java `setLocalTimeClbk(ms, tz)`: sets
`bst.host_timezone`, `AlarmManager.setTimeZone(tz)` when `auto_time_zone == 1` (fallback "Asia/Calcutta"
on exception), then `AlarmManager.setTime(ms)` (BCP Pie BstCommandLoop.java:808). Called from BCP start
(`native_getLocalTime`) and from gcall 0x3fe (Pie `synchronizeTimeClbk()` -> `native_getLocalTime()`).

## 3. The table

Columns: **Req** = request after `[id][msglen]` (s = string `u32 n + bytes`, b = bool u32, i = int u32).
**Guest caller** (T = Android 13 sources, R = Android 11; same callers on Pie unless noted).
**HD** = HD-Player handler (all return 0 at out+0 unless noted). **OST now**: `A` answered, `R` generic
reject (writes 0/-1 at out+in[8] / +4, out+0 stale), `R0` reject that writes nothing (in[8] == 0).
**Risk** of the current behaviour. **Rec** = recommended answer [D].

| id | name | Req | guest caller (when) | guest on failure | HD | OST now | risk | Rec |
|---:|---|---|---|---|---|---|---|---|
| 1 | GetProps | bufLen,?,4 | `/boot/bin/bstconf` at boot | aborts props | props text | A | - | keep |
| 2 | InitInputDebuggingStatus | b showTouches, b pointerLoc | BCP `initInputDebuggingStatus()` at boot | log | 0x1402d9b70 stores flags | R / R0 | low | 0 |
| 3 | InitImeStatus | s imeId | BCP `initImeStatus()` at boot (Settings.Secure default_input_method) | log | 0x1402d9a50 stores IME | R | low | 0, forward IME id to front-end (optional) |
| 4 | InitVolume | b mute, i vol, i max | BCP `initVolume()` at boot | log | 0x1402d9c40 volume UI | R | low | 0 |
| 5 | GetTimeInfo | NPR: 8, tzlen, tzlen / T: none | BCP start + gcall 0x3fe | log; **on stale 0 status with non-zero stale time: sets guest clock + tz** | NTP time + IANA tz | R (writes 0 at out+8 => empty tz, -1 at out+12) | **medium** (latent clock/tz corruption; missing host-timezone feature) | real answer, 4.2 |
| 6 | SyncInstalledApps | s json | BCP `BstBootCompletedReceiver` -> `syncInstalledApps()` (json <= 16353 bytes T / 16367 chars P, else written to `/mnt/windows/BstSharedFolder/InstalledAppsData_<inst>_<ms>.json` and `{"filename":..}` sent) | log | 0x1402dd540 app list | R | low | 0 |
| 7 | OnOrientationChanged | i rotation | WMS `sendOrientationToHostAsync` (T WMS.java:6625) | log "Failed to send Host Orientation" | 0x1402dbec0 -> applyOrientation | A | - | keep |
| 8 | OnImeChanged | s imeId | IMMS on IME switch (T IMMS.java:3694) | none (return ignored) | 0x1402db590 | R | low | 0 |
| 9 | OnTextEditModeChanged | b textEdit | IMMS `bstSendSetInputMapperStatusAsync` when a text field gains/loses input | log | 0x1402dc2d0 posts to UI: **HD-Player turns its key mapping off while typing** | R/R0 | low (but feature gap) | 0 + forward `T <0/1>` to front-end so game controls stop eating keys |
| 10 | OnActivityDisplayed | s pkg, s activity, s callingPkg | WMS on every top-activity change (T WMS.java:2850; skips FallbackHome) | log "ERROR in sending topDisplayedPackage" | 0x1402da0f0: player state ready, boot screen off, clipboard push, app tab | R | low | 0 + forward to front-end (`A <pkg> <activity>`), used by orientation spec |
| 11 | OnScreenshotSaved | s file | screenshot path (not found in T services/framework; SystemUI/app [I]) | log | 0x1402dc000 | R | low | 0 |
| 12 | OnLocaleChanged | s locale | AMS on locale config change (T AMS.java:1096) | none | 0x1402dbb80 | R | low | 0 |
| 13 | OnAppInstalled | s json | BCP package receiver | log | 0x1402da500 shortcuts/app list | R | low | 0 (front-end may use for app list) |
| 14 | OnAppUninstalled | s pkg | BCP package receiver | log | 0x1402da9d0 | R | low | 0 |
| 15 | ExportFiles | s folder | Media Manager (absent) | - | 0x1402d9090 | R | none | 0 |
| 16 | StartImportFiles | s mime, b multi | Media Manager (absent) | - | 0x1402dd410 opens file dialog | R | none | 0 |
| 17 | StartExportFiles | - | Media Manager (absent) | - | 0x1402dd380 | R0 | none | 0 |
| 18 | SetClipboardText | s text | ClipboardService hook | log | 0x1402dcdb0 | A | - | keep |
| 19 | OnVolumeChanged | b mute, i vol(0..15) | AudioService `bstSendVolumeToHost` (T :3199) | log | 0x1402dc610 volume UI | R/R0 | low | 0 |
| 20 | OnGoogleLoginCompleted | s email | AccountManagerService (T :1377) | none | 0x1402db160 | R | low | 0 |
| 21 | OnBluestacksLoginCompleted | s email | BlueStacks apps (absent) | - | 0x1402daaf0 | R | none | 0 |
| 22 | SetAppConfigDbParams | s pkg, b, b, s cursor, b native | WMS with 10 | log | 0x1402dcbb0 | A | - | keep |
| 23 | GoogleAccountListUpdated | s email, i action | AccountManagerService (:1381, :4018) | none | 0x1402d9630 | R | low | 0 |
| 24 | IsAppLaunchAllowed | s pkg, b fromRecents | not in T services/framework; app side (launcher/SystemUI recents) [I]; NOTES 10o saw it on launcher launches | launch refused when byte 0 == 0 | bool byte | A (u32 1) | - | keep |
| 25 | OnCursorLocationChanged | i x, i y | framework `Editor.java:5073` (text cursor moved) | none | 0x1402dad50 IME window placement | R/R0 | low | 0 |
| 26 | OpenUrl | s url | framework `Instrumentation.fwdIntentToHost` (:493): an app's VIEW intent with extra `openOnHostBrowser=true` | the intent is swallowed either way | 0x1402dc800 opens host browser | R | low (feature gap) | 0 + forward `U <base64 url>`; front-end opens http/https only, after a prompt |
| 27 | CreateDesktopShortcut | s pkg | BlueStacks launcher (stripped) | - | 0x1402d8db0 | R | none | 0 |
| 28 | SetGoogleAdId | s id | BCP (:1793) | log | 0x1402dced0 | R | low | 0 (never forward: an ad id) |
| 29 | LaunchBsx | - | BlueStacks launcher (stripped) | - | 0x1402da080 | R0 | none | 0 |
| 30 | OnVibrate | i ms, s pkg | VibratorService (R :842) | none | 0x1402dc3e0 (needs player state 3, `bst.enable_gamepad_detection` and `_vibration`; then both motors of every pad at 0xFFFF for `ms`, loop 0x14043ec60) | R | low | 0 + forward `H 30` (pad rumble, NOTES 10ai.2) |
| 31 | AvailableNowggAccounts | i, s json | now.gg (absent); Pie libgcall `_gcallGetNowggAccountsClbk` | - | 0x1402d88a0 | R | none | 0 |
| 32/33 | OnNowggAccountAdded/Removed | s | AccountManagerService (now.gg type) | - | 0x1402dbc80/0x1402dbda0 | R | none | 0 |
| 34 | OnSetDeviceProfileCompleted | i status | libgcall after gcall 0x3e8/0x3e9 | log | 0x1402dc120 | R | none | 0 |
| 35 | OnSetLocaleCompleted | i status | libgcall after gcall 0x3ea | log | 0x1402dc1c0 | R | none | 0 (+ forward status if 0x3ea is used) |
| 36 | OnRootDeviceCompleted | i | libgcall after 0x3eb | log | 0x1402dbf60 | R | none | 0 |
| 37 | OnEnableInputDebuggingCompleted | i | libgcall after 0x3ec | log | 0x1402db0c0 | R | none | 0 |
| 38 | OnInstallApkCompleted | i status, s apk, s err, s attemptId, s pkg | BCP `_bstInstallApk` after gcall 0x3ef / own installs | none | 0x1402db830 | R | none | 0 + forward (result of gcall 0x3ef) |
| 39 | OnUninstallAppCompleted | i | libgcall after 0x3f1 | log | 0x1402dc370 | R | none | 0 + forward |
| 40 | OnLaunchActivityCompleted | i status | libgcall after 0x3f3 | log | 0x1402dbb10 | R | none | 0 + forward |
| 41 | OnEnableAdbCompleted | i | libgcall after 0x3f7 | log | 0x1402db020 | R | none | 0 |
| 42 | OnClearAppDataCompleted | i | libgcall after 0x3fa | log | 0x1402dac10 | R | none | 0 |
| 43 | OnImportFilesCompleted | i status, s folder | Media Manager (absent) | - | 0x1402db6c0 deletes folder | R | none | 0 |
| 44 | OnAppNotificationReceived | s json | NotificationManagerService (T :8769) | log | 0x1402da8b0 | A | - | keep |
| 45 | SetUsageStatsUpdateInterval | i secs | BlueStacks apps [I] | - | 0x1402dd2e0 | R | none | 0 |
| 46 | OnConsoleModeStateChanged | b | consolemode app (absent) | - | 0x1402dacb0 | R/R0 | none | 0 |
| 47 | CreatorsStudioEffectControl | i, s, s | Nougat only | - | 0x1402d8ed0 | R | none | 0 |
| 48 | OnAffiliateTrackingCompleted | s pkg | bluestacks.home (stripped) | - | 0x1402da3e0 | R | none | 0 |
| 49 | OnStopAppCompleted | i | libgcall after 0x409 | log | 0x1402dc260 | R | none | 0 + forward |
| 50 | SetMouseAction | s pkg, s activity, s action | WMS (:2889), InputManagerService `requestPointerCapture` (:2328 "enablePan"/"disablePan"), View.java:13196 | log | 0x1402dd080 (mouse lock/pan) | R | low (feature gap: pointer capture) | 0 + forward `M <action>` (optional) |
| 51 | UpdateQuestRules | s | quest app (stripped) | - | 0x1402dddd0 | R | none | 0 |
| 52 | OnDifferentImagePkgClicked | s pkg | BlueStacks launcher | - | 0x1402daf00 | R | none | 0 |
| 53 | OnWalletMessage | s | BlueStacks apps | - | 0x1402dc6e0 | R | none | 0 |
| 54 | OnCustomAppOrientationCompleted | s json | BCP `setCustomAppOrientationClbk` (after gcall 0x40c) | none | 0x1402dade0 | R | low | 0 (needed if orientation spec uses 0x40c) |
| 55 | ScreenRecordingStarted | b, b, i | SystemUI recorder [I] | - | 0x1402dcb40 | R/R0 | none | 0 |
| 56 | ConfigVDNoFlush | b | BCP Pie (:477..915, around installs) | log | 0x1402d8d30 | R/R0 | low | 0 |
| 57 | OnAdsInfoClick | - | ads (stripped) | - | 0x1402da350 | R0 | none | 0 |
| 58 | HandleCustomIAP | s type, s data | framework `PaymentRedirectProxyActivity` | - | 0x1402d9770 | R | none | 0 |
| 59 | RemoveBootLoadingScreen | b isAdShown | BlueStacks launcher (stripped) | - | 0x1402dc920 | R/R0 | none | 0 |
| 60/61 | InterstitialAdCompleted / OnNowbuxUpdated | s,s / - | ads (stripped) | - | 0x1402d9d20 / 0x1402dbbf0 | R | none | 0 |
| 62 | CommonCommand | i code, s name, s data | IMMS (T :1759: code 6 = password field focused with IME, 7 = otherwise), BCP `handleGcallCmdResponse` (code 10, "SUCCESS"/"FAILED", message) after Tiramisu input gcalls, code 11 smart downloads | log | 0x1402d8b60 | R | low | 0 + forward codes 6/7/10 (optional) |
| 63 | OnIAPCompleted | s,s | BCP | - | 0x1402db280 | R | none | 0 |
| 64 | UnzipFile | s,s,s,s | BCP | - | 0x1402dd660 | R | none | 0 |
| 65 | AllowInstallApkGameCenter | s pkg | T BCP (:1653) | log | (5.22) | R | none | 0 |
| 66 | OnNowggSigninClicked | s,s | T now.gg | - | (5.22) | R | none | 0 |
| 67 | OnDataCheck | s | T [I] | - | (5.22) | R | none | 0 |
| 68 | GetDeveloperMode | - | T su / libgcall `hcallIsDeveloperModeLocked` | su refuses | (5.22) | A (out+0 only) | **medium** (status at out+4 stale) | out+0 = root, **out+4 = 0** |
| 69 | OnUiDumpCompleted | s file | T BCP after gcall 0x414 | - | (5.22) | R | none | 0 |
| 70 | AgentFileTransferCompleted | s requestId, s resultJson | T BCP after gcall 0x419/0x41a | log | (5.22) | R | none | 0 + forward (needed if Import uses 0x419) |
| 71 | OnReLaunchActivityCompleted | i | T libgcall after 0x41b | log | (5.22) | R/R0 | none | 0 |

Notes on the BACKLOG list (3, 5, 6, 8, 10, 62): only **5** can change guest state; the others are
fire-and-forget notifications whose callers log a warning. None of them can explain a crash.
IsAppLaunchAllowed (24) and su (68) were the two where the stale word changes behaviour; 68 is still
half-answered.

## 4. Implementation (bst_vmsg.c) [D]

### 4.1 Default answer
Replace the final `else if (buf_len != 0 ...) { reject }` branch with:

```c
} else {
    /* HD-Player answers every known method with its handler's return value at out+0, and every
     * handler but GetProps/GetTimeInfo/IsAppLaunchAllowed returns 0 (hcallDecode 0x1402ddf20).
     * All guest callers read out+0 (68 also out+4). Never touch the poll word with 2: the guest
     * ioctl returns -EINVAL and the caller xdbgBreak()s (kills system_server). */
    stl_le_p(out + 0, 0);
    stl_le_p(out + 4, 0);
    log_unknown_hcall_once(method, in);   /* keep the printable payload dump, rate-limited per id */
}
```
Keep the existing explicit handlers (1, 7, 18, 22, 24, 44). The `out+bufLen` writes in the 22/18/44
handlers are harmless but unnecessary; leave them.
Do not log payloads of 18, 28 (ad id), 20/23/32/33 (account e-mails) - extend the existing "never log
hcall 18" rule to these ids.

### 4.2 Method 5 GetTimeInfo
```c
} else if (method == 5) {
    uint32_t ml = ldl_le_p(in + 4);
    if (ml >= 0x14) {                       /* Nougat/Pie/Rvc: [5][0x14][8][tzlen][tzlen] */
        uint32_t a = ldl_le_p(in + 8), tzlen = ldl_le_p(in + 0xc);
        if (a == 8 && tzlen >= 1 && tzlen <= c->out_size - 16) {
            stq_le_p(out + 0, host_utc_msecs());          /* g_get_real_time() / 1000 */
            memset(out + 8, 0, tzlen);
            g_strlcpy((char *)out + 8, s->host_tz, tzlen); /* IANA id from the front-end, "" if unknown */
            stl_le_p(out + 8 + tzlen, s->host_tz[0] ? 0 : 1);  /* status 1 = guest keeps its clock/tz */
        } else {
            stl_le_p(out + 0, 0); stl_le_p(out + 4, 0);    /* malformed: write a 0 time so nothing is set */
        }
    } else {                                 /* Tiramisu: [5][8]; status only */
        stl_le_p(out + 0, 0);
        if (s->host_tz[0]) queue_gcall_synctime(s);       /* 0x3fe with ms+tz, gcal spec 3.3 */
    }
}
```
* The timezone must come from the front-end (new controls line `tz <IANA id>`, e.g. from
  `tzlocal`/`QTimeZone.systemTimeZoneId()`; Windows names must be mapped to IANA, which Qt does). Until
  the front-end sent one, answer status 1 (Pie/Rvc) so the guest does nothing - same as today's
  effective behaviour but deterministic.
* The guest applies the tz only when `Settings.Global.auto_time_zone == 1` (BCP setLocalTimeClbk);
  `bst.host_timezone` is set regardless. `def_auto_time_zone` is **true** in SettingsProvider on all four
  images (`sp/SP_<Image>/resources/res/values/bools.xml`) [C], so a fresh instance follows the host tz
  until the user turns automatic time zone off.
* The front-end can re-trigger sync after a host tz change by sending gcall 0x3fe (Pie/Rvc/Nougat: no
  args -> guest calls hcall 5; Tiramisu: args, gcal spec).

### 4.3 Method 68
`stl_le_p(out + 0, root); stl_le_p(out + 4, 0);`

### 4.4 Front-end forwarding (optional, one line each on the controls channel)
| id | line | use |
|---|---|---|
| 9 | `T <0/1>` | pause keyboard game controls while Android edits text (HD-Player behaviour) |
| 10 | `A <pkg> <activity>` (both validated `[A-Za-z0-9._/$]`) | orientation fix, app tab title |
| 26 | `H 26 <base64>` (as implemented, NOTES 10ah.2/10ah.5) | open in host browser after a confirmation box (host in punycode on its own line); http/https only, never local/private hosts; per-instance setting Ask / Never |
| 38/39/40/49/70 | `H <id> <base64>` (as implemented; `H <id> -` = longer than 4 KiB) | results of front-end-issued gcalls |
| 62 | `X <code> <base64 name>` (codes 6, 7, 10 only) | password-field hint, results of Tiramisu input gcalls |

Payloads are guest-controlled: copy once out of the window, bound every length by msglen and the
window size (same pattern as hcall 22), never log e-mails/ad ids/clipboard.

## 5. Open points
* The exact HD-Player callback -> poll-word mapping (that return 2 reaches the guest as poll 2) was not
  traced into the vmsg host core [I].
* Who sends 24 on our images was not found in Tiramisu `services.jar`/`framework.jar`; it must be in an
  app or SystemUI (not decompiled). Its answer is already correct.
* Pie64's `services.jar` is vdex-only and was not decompiled; Pie callers are assumed equal to Rvc/Tiramisu
  (the Pie libhostcall request/reply code is equal except method 5).

## 6. What was implemented (NOTES 10ah.2)

* Default answer: u32 0 at out+0 and out+4 for every method without its own handler (needs
  `out_size >= 8`); the first call of each id logs `hcal <id> (<name>) answered 0`. No payload is
  logged (NOTES 10ah.1; `OST_HCALL_DEBUG_PAYLOADS=1` is the RE-only exception, never for 18/28).
* 68: value at out+0, status 0 at out+4.
* 5: the front-end sends `zone <IANA id>` (Qt's `QTimeZone.systemTimeZoneId()`, which is IANA on
  Windows too, so no mapping table); Nougat/Pie/Rvc get UTC msecs + zone + status 0, or time 0 and status 1
  while no zone is known (or when it does not fit the guest's buffer); Tiramisu gets status 0 and the
  time arrives as gcall 0x3fe `{q msecs, s zone}`. A zone line that changes pushes 0x3fe again (the
  front-end re-reads the zone every 60 s).
* Forwarded to the front-end as `H <id> <base64 of the message after its 8-byte header>` (2 KiB cap,
  `bst_hcall_forwarded`): 26, 35, 38, 39, 40, 42, 49, 54, 62 (code 10 only), 69, 70, 71. The
  front-end parses them. Only 26 acts on its own: http/https URL, user confirmation, default
  browser. 9 (text-edit mode) and 10 (top activity) are not forwarded: nothing consumes them.
