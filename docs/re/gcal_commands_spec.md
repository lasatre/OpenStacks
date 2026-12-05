# gcal: host -> guest commands (BstCommandProcessor), payloads, effects, and which to use

Status: LaunchUrl, LaunchActivity, StopApp, InstallApk, SetLocale, SynchronizeTime and the Tiramisu agent import/export are used by OpenStacks (`gm` line in `bst_vmsg.c`, `frontend/openstacks/guestlink.py`; NOTES 10ah.2-4). The `work/` paths named in the sources are local analysis files and are not in the repo. Measured differences from the text below are listed in section 7.

Static analysis only. [C] confirmed, [I] inferred, [D] design decision. Sources: guest `libgcall_jni.so`
per image (`work/re_clipboard/<Image>/`, disassembly `dis/gc_<Image>.dis`, case extraction
`scripts/gcases.py` -> `gcases_<Image>.txt`, callback signatures `clbk_<Image>.txt`), BstCommandProcessor
Java (Tiramisu `work/re_gamepad/cp_jadx`, Pie/Rvc `work/re_storage/sys_*/BCP_src`), HD-Player 5.21.550
encoders (`GcallEnc.cpp`, REA). Earlier work: `docs/re/kmm_controls.md` 3.16.1 (opcode list),
`docs/re/clipboard_spec.md` 1, `docs/re/storage_spec.md` 5.

## 0. Summary

* Transport (already built, NOTES 10n/10ae): BstCommandProcessor parks a method-0 request on service
  `gcal`; QEMU completes it with one message in the out window; the guest copies **exactly 0x1000 bytes**
  and runs `gcallDecode(copy, len)` on a thread pool. A message is `{u32 opcode, u32 total_len (header
  included), args}`, total_len <= 4096 (HD-Player's allocator 0x1402a6810 aborts above 0x1000). [C]
* `gcallDecode` refuses len <= 7; opcode range: **0x3e8..0x412 on Nougat64/Pie64/Rvc64, 0x3e8..0x41b on
  Tiramisu64** (jump tables: Nougat 0x3bab4, Pie 0x34be4, Rvc 0xee50, Tiramisu 0x10620, `cmp $0x2a` /
  `cmp $0x33` after `lea -0x3e8(op)`). Out-of-range ops only log "invalid opcode". [C]
* Argument encoding, identical in every case and image [C]: `u32` ints/bools in order; strings are
  `u32 n` (= strlen+1) followed by n bytes including the NUL, **packed back to back without padding**;
  the guest finds string k+1 at `prev_string + n_k` and passes `char*` to the callback (only the NUL
  matters for the last string; the n fields are used to walk). u64 is little-endian 8 bytes.
  Proof for 3 strings (Tiramisu case 0x3ef @0x2b12b): `s1 = msg+0xc; n2 = *(msg+0xc+n1); s2 = msg+0x10+n1;
  s3 = msg+0x14+n1+n2`; HD-Player `gcallInstallApkRpc` 0x1402a3c10 writes total = `n1+n2+n3+0x14`.
* Useful for OpenStacks: **LaunchUrl 0x3f4, LaunchActivity 0x3f3, StopApp 0x409, InstallApk 0x3ef
  (APK in the shared folder), UninstallApp 0x3f1, SetLocale 0x3ea, SetPreferredOrientation 0x3ed,
  SynchronizeTime 0x3fe, SetVolume 0x3ff, ClearAppData 0x3fa, EnableClickSound 0x408, SetMaxFps 0x3ee**,
  and on Tiramisu **AgentImport/Export 0x419/0x41a** and **Input tap/swipe/key/text 0x415..0x418**.
  They all need only BstCommandProcessor (present on all four images) and, for file ops, the shared folder.
* Needed in QEMU: a string-capable line on the controls channel (4.1); the queue already holds byte
  blobs (`gq[32][0x1000]`).

## 1. Receive path [C]
`gcallMsgThread` (Nougat 0x2043e, Pie 0x1b658, Rvc 0x27ae0, Tiramisu 0x2a82a): `processRequest` (parked
method 0) -> `xmem_alloc(0x1000); memcpy(copy, out, 0x1000)` -> thread pool `gcallDecode(copy, n)`.
Callbacks run on BCP's pool threads and call Java `BstCommandLoop.<name>Clbk` via JNI; several then send a
completion hcall (34..42, 49, 70, 71) on BCP's own hcal connection (hcalls spec 1.2). Order of execution
across messages is **not** guaranteed (thread pool) [I]; do not send dependent commands back to back
without waiting for the completion hcall.

## 2. Opcode table

Layout column: after `{op, total_len}`; `s` = string, `i` = u32, `b` = bool u32 (low byte), `q` = u64.
Images: all = Nougat64/Pie64/Rvc64/Tiramisu64. "Works here" = on OpenStacks images (launcher, home,
gamecenter, quest, now.gg, consolemode, Media Manager are absent or stripped by
`patches/all/10_debloat_lawnchair.py`).

| op | name | layout | Java effect (Tiramisu BstCommandLoop unless noted) | reply hcall | works here |
|---|---|---|---|---|---|
| 0x3e8 | SetDeviceProfile | s profileCode, s carrierCode | `changeDeviceProfile`, sets `bst.device_carrier_code`, `persist.sys.pcode`, **clears Play Store + GMS data** | 34 | yes, destructive |
| 0x3e9 | SetCustomDeviceProfile | s manufacturer, s brand, s model, s carrier | same with custom values | 34 | yes, destructive |
| 0x3ea | SetLocale | s locale `ll-CC` or `ll-Ssss-CC` | `bstSetLocale`: matches `LocalePicker.getSupportedLocales`, changes system locale (he->iw, id->in). **Must contain '-'** or `split("-")[1]` throws | 35 | yes |
| 0x3eb | RootDevice | b | `bst.config.bindmount = <b>` | 36 | yes (do not use; Magisk path) |
| 0x3ec | EnableInputDebugging | b showTouches, b pointerLocation | Settings.System `show_touches`, `pointer_location` | 37 | yes |
| 0x3ed | SetPreferredOrientation | i rotation 0..3 | `setBstProposedRotation` -> lock user rotation to it + update (orientation spec) | - | yes |
| 0x3ee | SetMaxFps | i fps | `bst.max_fps` prop | - | yes [effect depends on the renderer] |
| 0x3ef | InstallApk | s fileName, s attemptId, s source | installs `/mnt/windows/BstSharedFolder/<fileName>` (.apk, or .xapk -> `installXapk`); launcher progress broadcasts (harmless) | 38 (status, path, error, attemptId, pkg) | yes, share mounted |
| 0x3f0 | InstallStudioApkZip | s folder, s attemptId, s source, s pkg | Creators Studio zips | - | no use |
| 0x3f1 | UninstallApp | s pkg | `_uninstallApp` | 39 | yes |
| 0x3f2 | TakeScreenshot | - | injects KEYCODE_SYSRQ (120) down/up | (11 from SystemUI [I]) | yes |
| 0x3f3 | LaunchActivity | s pkg, s activity, s extrasJson | MAIN/LAUNCHER intent for `pkg`/`activity` (`.Cls` or `pkg/.Cls` accepted), flags NEW_TASK + RESET_TASK_IF_NEEDED; T: extras JSON with `action/data/type/categories/flags/extras` builds a deep-link intent instead; brings an existing task to front | 40 (status) | yes |
| 0x3f4 | LaunchUrl | s url | `ACTION_VIEW` on the URI, prefers `com.android.chrome` if it resolves, NEW_TASK | - | yes (needs a browser/handler) |
| 0x3f5 | ImportFiles | s folder | starts `com.bluestacks.filemanager/.service.GetFilesFromWindowsService` | 43 (by Media Manager) | **no** (Media Manager absent) |
| 0x3f6 | ExportFiles | s folder | Media Manager export service | 15 | **no** |
| 0x3f7 | EnableAdb | b | `bst.enable_adb_access` prop | 41 | yes (affects BlueStacks' adb gate) |
| 0x3f8 | EnableNativeMouse | b enable, b flag | uinput "Bluestacks Mouse Device" (kmm_controls 3.16) | - | yes (built) |
| 0x3f9 | SetClipboardText | s text | clip "simpleText" (clipboard spec) | - | yes (built) |
| 0x3fa | ClearAppData | s pkgList (comma separated) | `initiateClearUserData` per package | 42 | yes |
| 0x3fb | LaunchAppStore | s store, s pkg, s extra, s source | opens the store page (`_launchRequiredAppStore`); gamecenter only on nxt_cn | - | Play only [I] |
| 0x3fc | SendAccelerometerData | i x, i y, i z | sensor (built) | - | yes (built) |
| 0x3fd | SendMouseData | i action, i x, i y, i wheel | uinput mouse (built) | - | yes (built) |
| 0x3fe | SynchronizeTime | NPR: **none**; T: **q msecsUTC, s tz** | NPR: guest calls hcall 5 and applies its answer; T: `setLocalTimeClbk(ms, tz)` directly (sets `bst.host_timezone`, tz if `auto_time_zone`, clock) | NPR: hcall 5 | yes |
| 0x3ff | SetVolume | b mute, i volume | `setVolume` on all streams (media scale) | - | yes |
| 0x400 | LaunchAppStoreSearch | s store (null/"" -> Play), s query | Play Store search | - | if Play installed |
| 0x401 | SetGamepadState | b | broadcast to `com.bluestacks.consolemode` | - | **no** (absent) |
| 0x402 | (internal) | - | NPR: reconnects BCP's hcal client; N: CreatorsStudioEffectControl [I from log-string order] | - | never send |
| 0x403 | AffiliateTrackingForPackage | s pkg, s source, s attemptId | `com.bluestacks.home` service | - | **no** |
| 0x404..0x406 | Get/Add/RemoveNowggAccount(s) | i / s json / s name | now.gg accounts app | 31 | **no** |
| 0x407 | EnableSignInPopup | b | `bst.enable_sigin_gamelaunch` | - | harmless |
| 0x408 | EnableClickSound | b | Settings.System `sound_effects_enabled` | - | yes |
| 0x409 | StopApp | s pkg | `stopApp` (force-stop) | 49 | yes |
| 0x40a | showNativeMousePointer | b | `bst.config.show_mouse_ptr` + `bstReloadPointerIcon` | - | yes (built) |
| 0x40b | SetDifferentImagesPkg | s fileInShare | copies to `/data/downloads/.different_image_pkgs` | - | no use |
| 0x40c | SetCustomAppOrientation | s json `[{"packageName","orientation":"landscape"\|"portrait"}]` | merges into `/data/downloads/.app.settings` (`full`/`small`), WM forces 0/1 for that package | 54 (same json) | yes (orientation spec 4.3) |
| 0x40d | SetAirplaneMode | b | `bst.airplane_mode_active` prop only | - | prop only |
| 0x40e | StartRecording | b | `bst.config.getevents` | - | no use |
| 0x40f | EnableAndroidAds | b, s extra | broadcast to `com.uncube.launcher3` | - | **no** |
| 0x410 | AndroidInterstitialAdSetting | s json | launcher props | - | no use |
| 0x411 | CommonCommand | i code, s name, s data | T codes: 4 now.gg sign-in popup, 5 `handleGPAppInstall(name)`, 6 `handleAutoExecutor(name)`, 9 smart downloads, 10 `handleDeleteText(name)` | - | 10 maybe |
| 0x412 | OnUnzipFileCompleted | i code, s folder, s attemptId, s source, s pkg | studio zip install | - | no use |
| 0x413 | StartInstallAppGameCenter | s pkg | gamecenter | - | T, **no** |
| 0x414 | StartUiDump | - | accessibility UI dump to `/mnt/windows/BstSharedFolder/.ui_dump_<inst>_<ms>.json` | 69 (file name) | T, needs BCP's accessibility service enabled [I] |
| 0x415 | InputSwipeCommand | i x1, i y1, i x2, i y2, i ms | waits for UI quiet, `input swipe` | 62 code 10 SUCCESS/FAILED | T |
| 0x416 | InputTapCommand | i x, i y | `input tap` | 62 code 10 | T |
| 0x417 | InputPressKeyCommand | i keycode | `Instrumentation.sendKeyDownUpSync` | 62 code 10 | T |
| 0x418 | InputSetTextCommand | s text (or a temp-file path in the share) | IME / `input text` | 62 code 10 | T |
| 0x419 | AgentImportFiles | s requestId, s json | copies share -> guest as system (storage spec 5.2) | 70 (requestId, result json) | T, share mounted |
| 0x41a | AgentExportFiles | s requestId, s json | copies guest -> share | 70 | T, share mounted |
| 0x41b | ReLaunchActivity | s pkg, s activity, s extras | StopApp, wait up to 3 s, LaunchActivity | 71 | T |

Sizes: the whole message must stay <= 4096 bytes (the guest copies 4 KiB, a longer one loses its NUL).

## 3. Recommended commands with exact encodings [D]

All examples little-endian; `n(s) = strlen(s)+1`.

### 3.1 Open a URL in the guest - 0x3f4
`{0x3f4, 12+n, n, url\0}`. Example "https://a.b" (11 chars): `f4 03 00 00 | 18 00 00 00 | 0c 00 00 00 |
68 74 74 70 73 3a 2f 2f 61 2e 62 00`. Front-end: http/https/market only (the guest opens any scheme with
`ACTION_VIEW`, e.g. `intent:` URIs - do not forward arbitrary host text). No completion; success shows up
as hcall 10 for the browser.

### 3.2 Launch / stop an app - 0x3f3 / 0x41b / 0x409
* Launch: `{0x3f3, 20+n1+n2+n3, n1, pkg\0, n2, activity\0, n3, extras\0}`; `extras` = "" (n3 = 1) for a
  plain launch. The activity is required (component intent); get it with
  `cmd package resolve-activity --brief -c android.intent.category.LAUNCHER <pkg>` (last line) or let the
  front-end remember it from hcall 10. Tiramisu also accepts extras JSON
  `{"action":"android.intent.action.VIEW","data":"<uri>"}` (deep link, activity ignored). Completion:
  hcall 40 `{40, 12, status}` (0 ok, -1 fail).
* Relaunch (Tiramisu): same layout with op 0x41b, completion hcall 71.
* Stop: `{0x409, 12+n, n, pkg\0}`, completion hcall 49.

### 3.3 Time and timezone - 0x3fe
* Nougat/Pie/Rvc: `{0x3fe, 8}`; the guest then sends hcall 5 and QEMU answers with time + IANA tz
  (hcalls spec 4.2).
* Tiramisu: `{0x3fe, 0x14+n, msecs(u64), n, tz\0}` (decode @0x2bcce: `rdi = *(u64*)(msg+8)`, `rsi =
  msg+0x14`), e.g. tz "Europe/Berlin": total `0x14+14 = 0x22`. Send after BCP parks (first gcal method 0)
  and whenever the host tz changes.

### 3.4 Install an APK without adb - 0x3ef
1. Copy the APK into the share root as `Bst-<ms>-<rand>.apk` (BlueStacks names it `Bst-<ms><orig>.apk`;
   avoid spaces/quotes; the guest uses the name as-is under `/mnt/windows/BstSharedFolder/`).
2. `{0x3ef, 0x14+n1+n2+n3, n1, fileName\0, n2, attemptId\0, n3, source\0}`, e.g. attemptId = a UUID,
   source = "apk_dragdrop".
3. Wait for hcall 38 `[38][len][i status][n][apkPath][n][error][n][attemptId][n][pkg]`, match attemptId,
   delete the file. status 0 = installed. Splits/`.apks` are not supported (only `.apk` and `.xapk`).
Only when the share is mounted read/write in the guest (transfer.py already checks); keep adb as fallback.

### 3.5 Locale - 0x3ea
`{0x3ea, 12+n, n, "de-DE"\0}`; completion hcall 35 `{35, 12, status}`. Validate `^[a-z]{2,3}(-[A-Za-z]{4})?-[A-Za-z]{2}$` on the host.

### 3.6 Files on Tiramisu - 0x419 / 0x41a
`{0x419, 0x10+n1+n2, n1, requestId\0, n2, json\0}`, json as in storage spec 5.2
(`{"sharedDir","guestDest","files":[{"src","dst"}]}`), total <= 4096 (so a few dozen files per request).
Result hcall 70 `[70][len][n1][requestId][n2][{"status":"success"|"failure","failed_files":[...]}]`.
Copies run as system (no adb, no media scan; follow with a media scan over adb or `content` if needed).

### 3.7 Rotation, volume, misc
`{0x3ed, 12, rot}`, `{0x3ff, 16, mute, vol}`, `{0x408, 12, b}`, `{0x3ec, 16, touches, pointer}`,
`{0x3fa, 12+n, n, "pkg1,pkg2"\0}` (completion 42).

### 3.8 Tiramisu input commands (automation)
`{0x416, 16, x, y}`, `{0x415, 28, x1, y1, x2, y2, ms}`, `{0x417, 12, keycode}`, `{0x418, 12+n, n, text\0}`.
Coordinates are screen pixels in the current rotation (`input tap`). Each waits for "UI quiet" (up to
2 s) and reports hcall 62 `{code 10, "SUCCESS"/"FAILED", message}`. Not needed for normal use (touch
already goes through bstinput); handy for scripted tests.

## 4. QEMU / front-end changes [D]

### 4.1 Controls-channel line for typed gcalls
Keep `g <op> <int>...` for integer-only calls. Add

```
gm <op> <tok>...     tok = i<decimal u32> | q<decimal u64> | s<base64 bytes without NUL>
```
QEMU builds `{op, total, fields...}`: `i` -> 4 bytes, `q` -> 8 bytes, `s` -> `u32 len+1`, bytes, NUL.
Validation (as implemented, `qemu/hw/misc/ost_gcal_typed.h`, tested by `qemu/tests/gcal_typed_test.c`):
the op must be on an **allow list** (0x3ea, 0x3ef, 0x3f3, 0x3f4, 0x409, 0x419, 0x41a: what the
front-end sends) and within the image's range (`gmax <n>` from the front-end, default 0x412, Tiramisu
0x41b); tokens are strict (no trailing or double space, numbers in range, strict base64 with padding,
no NUL inside a string); total <= 0x1000; line <= 8 KiB. The integer-only `g` line has its own allow
list (0x3ed, 0x3f8, 0x3fc/`a`, 0x3fd, 0x3fe, 0x40a; the ones the controls engine and rotation code send).
Then `bst_vmsg_gcal_queue_msg` + `bst_vmsg_gcal_kick`. Coalescing: 0x3ed and 0x3fe join the "latest
replaces queued" set. When the 32-entry queue is full only a state/stream call (the `g` list) is
dropped; a request that has a completion (install, launch, locale, agent, ...) is never dropped: the
new one is refused instead. A request carries a tag token (`x<1..32 hex>`, first on the line, not part
of the message); a refused or dropped `gm` makes QEMU send `E <op> <tag>` (only when the opcode parsed
cleanly) and the front-end fails exactly that request. Log op and total only (never strings: URLs/text can be private).

### 4.2 Completion hcalls back to the front-end
Answer 35, 38, 39, 40, 42, 49, 54, 62 (code 10), 69, 70, 71 with u32 0 at out+0 (hcalls spec 4.1) and
forward `H <id> <base64 of the message after its 8-byte header>` (as implemented; up to 4 KiB, a
longer one is sent as `H <id> -` so the front-end fails fast) so the front-end can match requests
(attemptId/requestId) and show failures.

### 4.3 Readiness
Only send after BCP's `gcal` connection parked its first method-0 request (QEMU already logs "gcal cid=N:
wait-for-host-call parked"; expose it as a `ready gcal` line). The queue keeps 32 messages until then, but
a launch/URL sent during boot may run before the launcher is up.

## 5. Not usable on our images
Import/Export 0x3f5/0x3f6 (Media Manager), 0x401 (consolemode), 0x403/0x40f/0x410/0x413 (stripped
BlueStacks apps), now.gg 0x404..0x406 (absent), 0x3f0/0x412 (Creators Studio). 0x3e8/0x3e9 work but
wipe Play Store/GMS data - expose only deliberately (device profile spoofing).

## 6. Open points
* Nougat 0x402 meaning (log-string order says CreatorsStudioEffectControl) [I].
* Whether BCP's accessibility service is enabled on our images (0x414, 0x418 fall back to `input text`).
* Play Store presence per image (0x3fb/0x400, and LaunchUrl's `market:`).

## 7. Measured on Pie64 and Android13 (NOTES 10ah.3)

* LaunchActivity (0x3f3): the short activity form (`.Main`, as `resolve-activity` prints it) failed
  with status -1 on both images; the fully-qualified class (`pkg.Main`) started the app (status 0).
  The front-end expands `pkg/.Cls`. Launching with the activity `pkg/.Cls` form was not answered
  within 6 s.
* InstallApk (0x3ef): a file in a staging subfolder of the share works
  (`fileName` = `Bst-<ms>-<hex>/install.apk`, relative to the share root). Reply hcall 38 arrives
  before the guest's agent writes the app's icon as `<package>.png` into the share root, which the
  front-end deletes (that exact name, a regular file, written since the install started).
* SetLocale (0x3ea) `de-DE` and back `en-US` changed `persist.sys.locale` and answered hcall 35
  status 0 on both images.
* LaunchUrl (0x3f4) opened Chrome with the page (Android 13: Chrome's first-run screen first).
* The typed line is `gm <op> <tok>...` (`i`/`q`/`s<base64>`), the per-image range is `gmax <n>`
  (0x412; Tiramisu 0x41b); QEMU refuses 0x3e8/0x3e9 (Play/GMS data wipe), 0x3f9 (own line) and
  0x402, anything over 4 KiB, NUL inside a string.
