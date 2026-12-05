# Home screen back to landscape after a portrait app

Static analysis only. [C] confirmed in code, [I] inferred, [D] design decision. Sources: `svc_T/`,
`svc_R/` (jadx of Android 13/11 `services.jar`), BstCommandProcessor sources, HD-Player 5.21.550 (REA),
SettingsProvider resources (`sp/`), all under `dev/work/re_backlog/`.

**Outcome (NOTES 10ag.1):** the diagnostic of section 3 showed case (a) on Android13 and Pie64 (apps
switch the mode to free); section 4.1 is implemented in `frontend/openstacks/rotation.py`.

## 0. Answer in short

* **HD-Player does nothing when the launcher comes back.** Its only orientation command is gcall
  0x3ed `SetPreferredOrientation`, sent solely from the Rotate button (`PlrBackend::onRotateClicked`
  0x14002f630 and a twin at 0x140037690: `o = (cfg.orientation + 1) & 1; applyOrientation(o, 1);
  gcallSetPreferredOrientationRpc(o)` at 0x1402a5d10). hcall 54 is unrelated (it acknowledges gcall
  0x40c per-app orientation settings). [C]
* The snap-back is **guest-side**, in BlueStacks' patched WindowManager, and works only when the
  display's user rotation is *locked* at the home rotation:
  1. Rotation mode defaults to locked (`def_accelerometer_rotation=false`, `def_user_rotation=0` in
     SettingsProvider on all four images). [C]
  2. `TaskDisplayArea.getOrientation()` passes the top app's requested orientation through
     `DisplayContent.getBstOrientation()` which turns SENSOR/USER/NOSENSOR/FULL_SENSOR/FULL_USER
     (4, 2, 5, 10, 13) into **UNSPECIFIED (-1)**, the landscape family (6, 8, 11) into LANDSCAPE (0) and
     the portrait family (7, 9, 12) into PORTRAIT (1); per-package overrides force 0 or 1. [C]
     (T `DisplayContent.java:2634-2690`, R `:2245-2300`, hook at T `TaskDisplayArea.java:688`)
  3. `DisplayRotation.rotationForOrientation(orientation, lastRotation)`: with mode LOCKED and an
     UNSPECIFIED orientation the result is **mUserRotation** (0) -> landscape again. A launcher that
     still requests LOCKED (14) or reaches the rotation code un-normalized keeps the *current* rotation
     (`preferredRotation = lastRotation`), i.e. stays portrait. [C] (T `DisplayRotation.java:894ff`; note
     BlueStacks feeds `lastRotation` where AOSP uses the sensor rotation in free mode, so in free mode
     everything is sticky too.)
* So OpenStacks stays portrait for one of these reasons [I - needs one `dumpsys` on a live guest, 3]:
  (a) mode is FREE (`accelerometer_rotation=1`) on the instance, (b) `user_rotation` is 1 (set by our
  Rotate button or a `freezeRotation(-1)` while portrait), (c) Lawnchair requests an orientation the
  BlueStacks hook does not normalize (14 LOCKED, or 3 BEHIND), or the re-evaluation does not happen.
* **Minimal mechanism [D]:** when the launcher becomes the top activity (hcall 10) and the guest reported
  a rotation (hcall 7) that differs from the instance's home rotation, QEMU queues gcall 0x3ed with the
  home rotation. That is exactly the API HD-Player's Rotate button uses; it sets the lock + rotation and
  forces a rotation update. Cases (a) and (b) are fixed by it; case (c) additionally needs the per-package
  landscape override for the launcher (gcall 0x40c, section 4.3).

## 1. Guest mechanism in detail [C]

### 1.1 gcall 0x3ed SetPreferredOrientation
Wire `{u32 0x3ed, u32 12, u32 o}` (HD-Player encoder 0x1402a5d10: `alloc(0xc); [0]=0x3ed; [4]=0xc;
[8]=o`). Guest `gcallDecode` case 0x3ed reads `msg+8` -> `gcallSetPreferredOrientationClbk(o)` ->
Java `setPreferredDeviceOrientationClbk(o)` (rejects o outside 0..3) -> `BstUtilsManager.setBstProposedRotation(o)`
-> `BstUtilsService` -> `WindowManagerService.setBstProposedRotation` -> `PhoneWindowManager.setBstProposedRotation`:

```java
this.mDefaultDisplayRotation.setUserRotation(1 /* USER_ROTATION_LOCKED */, i);
this.mDefaultDisplayRotation.callOnProposedRotationChanged();   // -> onProposedRotationChanged(WindowOrientationListener.mBstProposedRotation == 0)
```
(T `PhoneWindowManager.java:3550`, R `:3505`; Pie BCP has the same Java callback, BstCommandLoop.java:443.)
`setUserRotation` persists `accelerometer_rotation=0`, `user_rotation=o` and calls `updateRotation`
when either changed; `onProposedRotationChanged` then either shows the rotation-suggestion button or
calls `mService.updateRotation(false, false)` (T `DisplayRotation.java:245-256`). Net effect = the
`settings put system accelerometer_rotation 0; settings put system user_rotation o` our Rotate button does
over adb, without adb.

### 1.2 Orientation normalization (`getBstOrientationImp`, T DisplayContent.java:2657)
```
pkg = bst.config.top_package_name           (set on every resume: Task.resumeTopActivityInnerLocked ->
                                               ActivityTaskSupervisor.bstOnDisplayedPackageChange)
if isSmallScreenApp(pkg)                  -> 1   (config.db CustomSize 2, or .app.settings "small")
if isPortraitDisabled(pkg) or o in {6,11,8} -> 0 (config.db CustomSize 1, or .app.settings "full")
if o in {7,12,9}                          -> 1
if o in {4,10,13,2,5}                     -> -1
else                                      -> o   (-1, 0, 1, 3 BEHIND, 14 LOCKED pass through)
```
`.app.settings` = `/data/downloads/.app.settings`, lines `<pkg>;full|small`, reloaded by a FileObserver
on `/data/downloads` (BstFilterAppsService.java:4582 `loadUserDefinedCustomAppSettings`, :4689).

### 1.3 rotationForOrientation (T DisplayRotation.java:894, R :767; caller passes `lastRotation = mRotation`)
```
... (docks, lid, hdmi, demo) ...
else if (o == 14 LOCKED)                         pref = lastRotation
else if ((mode == FREE && o in {2,-1,11,12,13}) || o in {4,10,6,7}) pref = lastRotation
else if (mode != LOCKED || o in {5,0,1,8,9})     pref = lastRotation
else                                             pref = mUserRotation        <- launcher with -1, LOCKED
switch (o): 0 -> landscape-ish(pref) else 0; 1 -> portrait-ish(pref) else 1; default -> pref
```

### 1.4 What HD-Player does around it [C]
* hcall 7 -> `onOrientationChangedHcall` (0x140064920): resizes the window only.
* gcall 0x40c `SetCustomAppOrientation` (encoder at 0x1402a5290, one string = JSON array
  `[{"packageName":..., "orientation":"landscape"|"portrait"}]`) is the per-game orientation setting;
  the guest writes `.app.settings` (`landscape` -> `full`, `portrait` -> `small`) and answers with hcall
  54 carrying the same JSON (BCP `setCustomAppOrientationClbk`, Tiramisu BstCommandLoop.java:1713).
* Nothing reacts to hcall 10 for orientation. BlueStacks' own launcher simply works with rule 1.3 [I]
  (it is stripped from our images, so its manifest orientation could not be checked).

## 2. Payloads OpenStacks needs

| direction | message | layout (little-endian) |
|---|---|---|
| guest -> host | hcall 10 OnActivityDisplayed | `[10][msglen][n1][pkg\0][n2][activity\0][n3][callingPkg\0]` (n = strlen+1, packed) |
| guest -> host | hcall 7 OnOrientationChanged | `[7][12][rotation 0..3]` (already handled) |
| host -> guest | gcall 0x3ed SetPreferredOrientation | `{0x3ed, 12, o}`, o = Surface.ROTATION_0..3 |
| host -> guest | gcall 0x40c SetCustomAppOrientation | `{0x40c, 12+n, n, json\0}`, json = `[{"packageName":"app.lawnchair","orientation":"landscape"}]` |
| guest -> host | hcall 54 OnCustomAppOrientationCompleted | `[54][msglen][n][json\0]`; answer u32 0 at out+0 |

0x3ed already passes through the existing `g` controls line: the builder (`bst_vmsg_gcal_queue`) writes
length `4*(n+1)` with n counting the opcode, so `g 1005 0` gives `{0x3ed, 12, 0}`. 0x40c needs the string builder from the gcal spec (section 4).

## 3. One diagnostic before coding [D]
With a portrait app closed and the launcher stuck portrait, on the guest:
```
settings get system accelerometer_rotation ; settings get system user_rotation
dumpsys window displays | grep -E "mUserRotation|mLastOrientation|mRotation="
dumpsys activity activities | grep -E "mResumedActivity|screenOrientation"
getprop bst.config.top_package_name
```
* `accelerometer_rotation=1` -> case (a); `user_rotation=1` -> case (b): 4.1 fixes both.
* `mLastOrientation=14` (LOCKED) or `3` with Lawnchair on top -> case (c): use 4.3.
* `top_package_name` still the game -> the game is in config.db as a "small" app and the resume hook did
  not run; 4.1 alone will not help, report it (not expected from the code).

## 4. Mechanism to implement [D]

### 4.1 QEMU/front-end: re-assert the home rotation (all images)
* Front-end keeps `home_rot` per instance: 0 for a landscape instance (natural orientation of the panel),
  updated when the user presses Rotate while the launcher is in front (so a deliberately portrait home
  stays portrait).
* On hcall 10 (forwarded as `A <pkg> <activity>`, hcalls spec 4.4) with `pkg` = the instance's launcher
  (`app.lawnchair` or `ch.deletescape.lawnchair`; read `cmd package resolve-activity -c
  android.intent.category.HOME` once, or take it from `patches/all/10_debloat_lawnchair.py`), and the last
  hcall 7 rotation != `home_rot`: wait ~300 ms (let the closing transition finish), then if the rotation is
  still wrong send `g 1005 <home_rot>`.
* Debounce: at most once per launcher activation; never while a non-launcher package is on top.
* Replace the Rotate button's adb commands by `g 1005 <target>` (works without adb, same effect).
* If `user_rotation` already equals `home_rot`, `setUserRotation` changes nothing; the rotation update
  then relies on `callOnProposedRotationChanged()` -> `updateRotation(false,false)` (when the rotation
  suggestion is not offered). If the diagnostic shows no hcall 7 after the gcall in that case, send
  `g 1005 <other>` immediately followed by `g 1005 <home_rot>` (two queue entries; the second wins) [I].

### 4.2 Why not other options
* `wm fixed-to-user-rotation enabled` (Android 10+) makes *every* app ignore its requested orientation
  -> portrait games would run sideways. Rejected.
* HD-Player-style "do nothing": not enough on our images (the observed bug).

### 4.3 Fallback for case (c): force the launcher landscape (landscape instances only)
Send gcall 0x40c with `[{"packageName":"<launcher>","orientation":"landscape"}]` once after boot (BCP
merges it into `/data/downloads/.app.settings` as `<launcher>;full` and the WM's FileObserver reloads it);
`getBstOrientationImp` then returns 0 for the launcher regardless of what it requests. Answer the hcall 54
that follows with 0. To undo (user wants portrait home): `"orientation":"portrait"` maps to `small`
(forces portrait), so to remove the entry the front-end must rewrite the file over adb or send the
package with any other value (BCP ignores values other than landscape/portrait and keeps the old entry,
[C] `setCustomAppOrientationClbk` only `put`s) -> removal needs adb: `sed -i '/^<launcher>;/d'
/data/downloads/.app.settings`.
Do **not** use this on portrait-native instances (720x1280): orientation 0 there is landscape.

## 5. Open points
* Which of (a)/(b)/(c) actually happens on our images (one dumpsys, section 3).
* Pie64 `services.jar` is vdex-only and not decompiled; the hooks are assumed equal to Android 11 (BCP Pie
  has the same 0x3ed callback, so 4.1 works there at least as far as `setUserRotation`).
* Nougat: Lawnchair 1.2 is portrait-only at 240 dpi (NOTES 10r) - it requests PORTRAIT (1) and will
  legitimately stay portrait; 4.1 must skip Nougat (or the launcher must change).
