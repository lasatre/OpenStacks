# Shared clipboard: gcall 0x3f9 and hcall 18 (SetClipboardText)

Issue #15, `docs/peripherals_plan.md` step 5 "Clipboard", BACKLOG "Shared clipboard". Scope: how
BlueStacks 5 (HD-Player 5.21.550 and the four images) shares text between Windows and Android,
the wire formats, and a plan for `bst_vmsg.c` and the front-end.

Confidence tags as in the other specs: **[C]** confirmed (code read), **[I]** inferred, **[D]** a
decision taken here (nobody was available to ask). Static analysis only; nothing was run.

Evidence lives in `work/re_clipboard/` (gitignored, local): per image `<Image>/libhostcall_jni.so`,
`libgcall_jni.so`, `services.jar` / `services.vdex` / `services.odex` (dumped from
`/root/re_storage/<Image>.ext4` in the OpenStacksDev distro by `dump.sh`), jadx output
`<Image>/src/{ClipboardService,BstHostCallService}.java` (Tiramisu64, Rvc64; Nougat64 from the
dex inside `services.odex`, checksum fixed), `Nougat64/BCP.odex`. Reused: `work/re_storage/`
(BstCommandProcessor jadx `sys_<img>/BCP_src`, `T13/BCP_src`, `T13/gcall.dis`, `hdp.dis` =
objdump of HD-Player.exe), `work/re_gamepad/hostcall.dis` (Tiramisu libhostcall_jni).
HD-Player import names were resolved from its IAT with pefile.

---

## 0. Summary

* **Both directions exist in every image** (Nougat64, Pie64, Rvc64, Tiramisu64) and in
  HD-Player, and they are symmetric "set text" calls: [C]
  * host -> guest: **gcall 0x3f9 `SetClipboardText`** on the `gcal` channel, received by
    BstCommandProcessor, which calls `ClipboardManager.setPrimaryClip(ClipData.newPlainText(
    "simpleText", text))`.
  * guest -> host: **hcall 18 (0x12) `SetClipboardText`**, sent from **system_server**: BlueStacks
    patched AOSP `ClipboardService` so every `setPrimaryClip` whose label is *not* `"simpleText"`
    calls `BstHostCallService.setClipboardText()` -> `libhostcall_jni` ->
    `hcallSetClipboardTextRpc`. No polling and no guest app listener.
* Both payloads are the same shape: `{u32 op, u32 total_len = 13 + strlen, u32 n = strlen + 1,
  char text[n]}` with the NUL included and no padding. Text is UTF-8 (host side) / JNI
  modified UTF-8 (guest side).
* **Loop prevention**: guest side by the clip label (`"simpleText"` = came from the host, not
  forwarded); host side by `QClipboard::ownsClipboard()` (HD-Player set it itself = came from
  the guest, not forwarded).
* **Android 10+ background-clipboard limits don't apply**: the guest -> host hook runs inside
  system_server (it sees writes, it never reads), and host -> guest is a *write* by a system app,
  which Android never restricted.
* **Hard size limit host -> guest: the whole gcall message must fit in 4096 bytes** (every
  image's `gcallMsgThread` copies exactly 0x1000 bytes of the out window). HD-Player cuts the
  text to 4000 UTF-16 units and then 4000 UTF-8 bytes.
* Guest -> host is limited only by the hcal in window (ours: 0x40000). A longer clip makes
  `getHostBoundBuffer` call `xdbgBreak()` **inside system_server** (the same crash as NOTES
  10j). Pre-existing risk, also present for any other hcall; see 4.6.
* Today in OpenStacks: hcall 18 falls into the generic reject path (the guest only logs the
  status), and nothing ever sends 0x3f9 (the gcal queue holds u32 words only and the
  controls-channel `g` line only takes integers).
* `cmd clipboard` does **not** exist on any image (no shell command in `ClipboardService`), so
  there is no adb fallback worth having. None is needed: all four images have both pieces.

---

## 1. Host -> guest: gcall 0x3f9 `SetClipboardText`

### 1.1 Wire format [C]

Written by HD-Player `gcallSetClipboardTextRpc(const char *utf8)` at **0x1402a5140**
(GcallEnc.cpp, log string `gcallSetClipboardTextRpc` at 0x140969e10):

```
1402a51b0  mov rbx,-1 / inc rbx / cmp byte [rbx+rbp],0 / jne     ; rbx = strlen(s)
1402a51c0  inc ebx                                                ; n = strlen + 1
1402a51c2  lea ecx,[rbx+0xc]  ; total = n + 12                    ; -> [rsp+0x70]
1402a51ca  call 0x1402a6810   ; gcal buffer alloc(total)
1402a51d5  mov dword [rsp+0x68],0x3f9  -> buf+0                   ; opcode
1402a51fc  [rsp+0x70]                  -> buf+4                   ; total_len
1402a520b  mov [rdi+0x8],ebx                                      ; n
1402a520e  memcpy(buf+0xc, s, n)                                  ; text incl. NUL
1402a521b  call 0x1402a6910   ; send(buf, total)
```

| offset | size | field |
|---|---|---|
| +0x0 | u32 | `0x3f9` |
| +0x4 | u32 | total length = `strlen + 13` |
| +0x8 | u32 | `n = strlen + 1` |
| +0xc | n | text bytes, NUL-terminated |

The allocator 0x1402a6810 starts with `cmp rcx,0x1000 / ja <log + abort>`: HD-Player never sends
a gcall above 4096 bytes. [C]

### 1.2 Guest receive path [C]

All four images, `libgcall_jni.so` (loaded by BstCommandProcessor):

1. `gcallMsgThread` loops on `VmsgGuestClient::processRequest` (the parked method-0 request,
   NOTES 10n), then **`xmem_alloc(0x1000)` + `memcpy(copy, out_window, 0x1000)`** and queues
   `gcallDecode(copy)` on a thread pool. Same code on every image:
   Nougat64 0x2043e, Pie64 0x1b658, Rvc64 0x27ae0, Tiramisu64 0x2a82a. A message longer than
   4096 bytes is truncated; the text would lose its NUL and `strlen` would run off the 4 KiB
   heap copy.
2. `gcallDecode` (Tiramisu 0x2ab10) case 0x3f9: logs `gcallSetClipboardText (%p(%u))` with
   `msg+0xc` and `msg+8`, then `gcallSetClipboardTextClbk(msg + 0xc)` (0x2b92f..0x2b936). Only
   the NUL-terminated string is used; the `n` field is only logged.
3. `gcallSetClipboardTextClbk` (0x21600): `strlen`, copies into a `std::string`,
   `xthrPoolAddTask` -> `_gcallSetClipboardTextClbk(std::string)` (0x1cb90): JNI
   `NewStringUTF` (vtable +0x538) and `CallVoidMethod(setClipboardClbk)`.
4. Java, `com.bluestacks.BstCommandProcessor.BstCommandLoop` (Pie64 l.795, Rvc64 l.803,
   Tiramisu64 l.1502; Nougat64 has the same strings in its odex):

```java
private void setClipboardClbk(String text) {
    ClipData clip = ClipData.newPlainText("simpleText", text);
    mBstClipboardManager.setPrimaryClip(clip);     // getSystemService("clipboard")
}
```

BstCommandProcessor is a privileged system app (`/system/priv-app/com.bluestacks.
BstCommandProcessor`); `setPrimaryClip` from the background is allowed on every Android version.
The patches keep it (`patches/all/10_debloat_lawnchair.py` docstring). [C]

Encoding: `NewStringUTF` takes JNI *modified* UTF-8. HD-Player sends standard UTF-8 (4-byte
sequences for emoji), which ART's decoder tolerates [I: not run]. Tiramisu64 is
`ro.debuggable=1` (CheckJNI may be on for app processes), so OpenStacks sends the strict form:
supplementary characters as two 3-byte surrogates (CESU-8), U+0000 dropped. [D]

### 1.3 When HD-Player sends it [C]

* **On every host clipboard change**: `QClipboard::dataChanged` is connected (0x1400dcbe5..
  0x1400dcc49, `connectImpl`) to the slot 0x1400caef0:

```
call 0x140085570 ; player state
cmp  eax,3       ; 3 = ready (set in plrOnActivityDisplayedHcall after "Player state: ready")
jne  skip
QGuiApplication::clipboard()->ownsClipboard() ; true -> skip (we set it from the guest)
text(Clipboard).left(4000).toUtf8().left(4000).constData() -> gcallSetClipboardTextRpc
skip: clipboard()->text().toStdString() -> 0x140342dd0 (hands the text to the keymapping
      module; [I] used by its own paste/text features, not relevant here)
```

* **Once at boot**: `plrOnActivityDisplayedHcall` (hcall 10, PlrHcall.cpp), on the first
  activity, after `fUiHideBootProgressBar`, calls 0x1400daf10 = the same
  `text().left(4000).toUtf8().left(4000)` -> gcall, **without** the `ownsClipboard` check
  (0x14005c51f). So the guest starts with the host's clipboard.
* No focus trigger, no setting gate found. The byte cut `QByteArray::left(4000)` can split a
  UTF-8 sequence (a BlueStacks bug we don't copy).

---

## 2. Guest -> host: hcall 18 (0x12) `SetClipboardText`

### 2.1 Where it comes from [C]

BlueStacks patched AOSP `com.android.server.clipboard.ClipboardService` (system_server). The hook
runs on every `setPrimaryClip` from any app, after the clip is stored:

Tiramisu64 `setPrimaryClipInternalLocked(ClipData clip, int uid, String sourcePackage)`
(`Tiramisu64/src/ClipboardService.java` l.474-491); Rvc64 `setPrimaryClipInternal(ClipData,
int)` (l.307-332); Nougat64 inline in `setPrimaryClip` (l.152-163); Pie64 is compact dex (jadx
can't read it) but `services.vdex` has the same strings (`simpleText`, `Clipdata from host`,
`BstHostCallManagerService setClipboardText method returned: `, `native_setClipboardText`).

```java
if (clip != null && (clip.getDescription() == null || clip.getDescription().getLabel() == null
        || !clip.getDescription().getLabel().toString().equals("simpleText"))) {
    ClipData.Item clippedItem = clip.getItemAt(clip.getItemCount() - 1);
    if (clippedItem != null && clippedItem.getText() != null && clippedItem.getText().length() > 0) {
        int rval = this.mBstHostCallManagerService.setClipboardText(clippedItem.getText().toString());
        ...
    }
} else if (debug) {
    Slog.d("ClipboardService", "Clipdata from host");
}
```

(`clip != null` only on Tiramisu; Rvc64/Nougat64 dereference `clip` unconditionally.)

* Label `"simpleText"` = the clip came from the host (1.2) -> not sent back. An app that happens
  to use that label is never forwarded either.
* Only the last item, only `getText()` (an HTML item's text part; URIs and intents aren't sent).
* `mBstHostCallManagerService` = `getSystemService("bsthostcall")` ->
  `com.bluestacks.server.BstHostCallService.setClipboardText(String)` ->
  `private static native int native_setClipboardText(String)` (all images, same strings).

### 2.2 Native side [C]

`libhostcall_jni.so` (registered by `frameworks/base/services/java/com/bluestacks/server/native/
com_bluestacks_server_BstHostCallService.cpp`): the JNI string is read with `GetStringUTFChars`
(JNIEnv +0x548 in `getStringFromJstring`, Tiramisu 0x13555), copied into a `std::string`, and a
lambda calls `hcallSetClipboardTextRpc(const char *)` (Tiramisu lambda body 0x19ea0 ->
0x19eb1; Nougat's symbols name it `setClipboardText(JNIEnv*,jobject,jstring)::(anonymous
class)::operator()`). [I: the lambda runs on the library's thread pool, so the Java call
doesn't wait for the host.]

`hcallSetClipboardTextRpc` (Tiramisu 0x1ed50, Rvc64 0x1ed60, Pie64 0x154b0, Nougat64 0x1a4a0),
identical on every image:

```
strlen(s) ; r12 = len+1 ; total = len+13
buf = VmsgGuestClient::getHostBoundBuffer(total)
movl $0x12 -> buf+0          ; method 18
total      -> buf+4
r12        -> buf+8          ; n = strlen+1
memcpy(buf+0xc, s, n)
rv = processRequest(buf, total)
status = *(u32 *)rv          ; first u32 of the out window; returned to Java (logged only)
```

| offset | size | field |
|---|---|---|
| +0x0 | u32 | `0x12` (18) |
| +0x4 | u32 | total = `strlen + 13` |
| +0x8 | u32 | `n = strlen + 1` (the generic "bufLen" slot) |
| +0xc | n | text, modified UTF-8, NUL-terminated |

Reply: u32 status at out+0, 0 = OK. Java only logs a non-zero value
(`ERROR in sending setClipboardText request`).

Encoding: `GetStringUTFChars` = modified UTF-8. No embedded NULs (U+0000 is `C0 80`).
Supplementary characters come either as 4-byte UTF-8 (what ART emits [I]) or as CESU-8
surrogate pairs; the host decoder must accept both.

`getHostBoundBuffer(len)` (Tiramisu 0x24870): `cmp %r14d,0x4(%rbx) / jb` -> log
`len %u, mMaxHostBoundSize %u` -> **`xdbgBreak()`** (0x2498d). The maximum is the slot's in
size from the shm header (ours: `VMSG_IN_SIZE` 0x40000). A clip with more than 262131 bytes of
modified UTF-8 crashes system_server.

### 2.3 HD-Player handler [C]

* `hcallDecode` (HcallDec.cpp) case 18 (0x1402df095..0x1402df164): logs
  `hcallSetClipboardText (%p(%u))` with `msg+0xc` and `msg+8`, calls
  `hcallSetClipboardTextClbk(msg+0xc)` (0x1402dcdb0), stores its return value in the reply word
  and logs `hcallSetClipboardText returning (%d)`.
* `hcallSetClipboardTextClbk` (Hcall.cpp): copies the C string into a `std::string`, posts a
  `std::function` (RTTI `<lambda_1>@?1??hcallSetClipboardTextClbk@@YAHPEBD@Z`, vtable
  0x14096dbe0, `_Do_call` 0x1402d7610) and **returns 0** at once.
* The lambda (0x140065730): `QString::fromUtf8(str)`, then
  `QMetaObject::invokeMethod(QCoreApplication::instance(), <slot 0x14005b120>, Queued)`.
* Slot 0x14005b120 (GUI thread):

```
QGuiApplication::clipboard()->setText(text, QClipboard::Clipboard)
if (clipboard->supportsSelection())
    clipboard->setText(text, QClipboard::Selection)      // X11 PRIMARY; false on Windows
```

* No size cap and no setting gate on this side. Loop prevention: after `setText` HD-Player owns
  the clipboard, so the `dataChanged` slot (1.3) sees `ownsClipboard() == true` and does not
  send it back. (Even if it did, the guest wouldn't loop: the label is `"simpleText"`.)
  `QString::fromUtf8` turns CESU-8 surrogates into U+FFFD, so BlueStacks itself loses emoji
  if ART emits that form [I].

---

## 3. Per image

| | Nougat64 (7.1.2) | Pie64 (9) | Rvc64 (11) | Tiramisu64 (13) |
|---|---|---|---|---|
| BCP `setClipboardClbk` ("simpleText") | yes (odex strings) | yes (jadx) | yes (jadx) | yes (jadx) |
| libgcall_jni 0x3f9 -> `setClipboardClbk` | yes | yes | yes | yes |
| gcal 4 KiB copy in `gcallMsgThread` | 0x2043e | 0x1b658 | 0x27ae0 | 0x2a82a |
| ClipboardService hook -> hcall 18 | yes (jadx) | yes (strings; cdex) | yes (jadx) | yes (jadx) |
| `hcallSetClipboardTextRpc` id 0x12 | 0x1a4a0 | 0x154b0 | 0x1ed60 | 0x1ed50 |
| `cmd clipboard` | no | no | no | no |
| background clipboard *read* limit | none | none | yes (API 29) | yes |
| "<app> pasted from your clipboard" toast | no | no | no | yes, stock A12+ (`showAccessNotificationLocked`) |

[C] for every cell except where marked by source. The pieces are the same code on every image;
only the hook's surrounding method differs. The Android 10+ restriction (`clipboardAccessAllowed
(29, ...)` in `getPrimaryClip` etc.) gates reads by apps that are not focused/IME; BlueStacks
needs no workaround because neither direction reads from an app: the guest -> host path is
inside the service's write path, and the host -> guest path is a write. On Tiramisu, pasting a
host-sourced clip into an app other than BCP shows the stock access toast once per app (same on
BlueStacks). AOSP's own emulator paths (`HostClipboardMonitor` on `ro.kernel.qemu`, Rvc;
`EmulatorClipboardMonitor` on `ro.boot.qemu`, Tiramisu) are off: those props are not set, and
we must not set them (they talk to a goldfish pipe that doesn't exist). [C for the code, I for
the props]

Other hooks found but not needed: Tiramisu BCP `getClipboardContent()` is used only by its
`UiAutomationExecutor`.

---

## 4. OpenStacks implementation plan [D]

Base: `bst_vmsg.c` as on `peripherals-gamepad` (identical on `peripherals-camera`, 1357 lines;
master's copy has no gcal queue yet).

### 4.1 bst_vmsg.c: gcall queue with byte messages

Today `gq[32][16]` u32 entries, filled with `stl_le_p` per word, fed by the `g`/`a` lines.

* Change the entry to a byte message: `uint8_t gq[VMSG_GCAL_SLOTS][VMSG_GCAL_MAX]` with
  `VMSG_GCAL_MAX 0x1000` and `uint16_t gq_len[]` (128 KiB of device state; fine). Integer gcalls
  are encoded into it as before (`{op, 4*(n+1), args...}` little-endian).
* `bst_vmsg_gcal_fill`: `memcpy(out, m, len)`. Assert `len <= 0x1000` and `len <= out_size`.
* `gcal_is_move` / the 0x3fc coalescing: read the fields with `ldl_le_p(m + 4*i)`.
* New `bst_vmsg_gcal_queue_str(s, op, const uint8_t *txt, size_t len)`: builds
  `{op, 13+len, len+1, txt, 0}`, refuses `13 + len > 0x1000`. For **0x3f9 the newest replaces
  any queued 0x3f9** (only the latest clipboard matters; also bounds memory when the guest is
  not parked yet).
* Queued calls wait while BCP is not attached (before boot or after a BCP crash); the
  coalescing keeps that to one clipboard entry. This also gives HD-Player's "push the host
  clipboard at boot" for free: the front-end sends the current text when the channel connects,
  and it is delivered when BCP parks method 0.

### 4.2 bst_vmsg.c: hcall 18

Add before the generic reject branch, using the copy-once pattern of hcall 22:

```c
} else if (method == 18) {
    /* hcallSetClipboardTextRpc: [18][13+len][len+1][text\0], modified UTF-8 from
     * system_server's ClipboardService hook (docs/re/clipboard_spec.md 2). */
    uint32_t ml = MIN(ldl_le_p(in + 4), VMSG_IN_SIZE), n = ldl_le_p(in + 8);
    if (n >= 2 && n <= VMSG_CLIP_HOST_MAX + 1 && 12 + n <= ml) {
        uint8_t *t = g_malloc(n);
        memcpy(t, in + 0xc, n);                  /* once: guest memory can change */
        size_t len = strnlen((char *)t, n);      /* stop at the first NUL */
        if (s->clip_to_host && len) bst_vmsg_clip_out(s, t, len);   /* "C <base64>" */
        g_free(t);
    }
    stl_le_p(out + 0, 0);                        /* status: OK (the guest reads out+0) */
}
```

* `VMSG_CLIP_HOST_MAX` = 1 MiB (bounds the line; the in window caps it at 256 KiB today).
  Longer -> not forwarded, status still 0 (the guest only logs it anyway).
* The front-end converts modified UTF-8 (4.4); QEMU passes bytes through untouched.
* Log one line per call without the text (`[bstvmsg] hcal 18 SetClipboardText len=%zu`):
  clipboard contents must never reach `logs/<name>.qemu.log`.
* `clip_to_host` / `clip_to_guest`: QOM bool properties (default from the front-end's argv,
  settable live through the monitor `qom-set`, like `mic`), so the setting works with or
  without a player window. Off = hcall 18 still answered 0, nothing forwarded; `clip` lines
  ignored.

### 4.3 Controls-channel line protocol

| direction | line | meaning |
|---|---|---|
| front-end -> QEMU | `clip <base64>` | host clipboard text, **already encoded for the guest** (modified UTF-8, ≤ 4000 bytes, no NUL); QEMU queues gcall 0x3f9 |
| QEMU -> front-end | `C <base64>` | the guest copied text (raw bytes from hcall 18, modified UTF-8) |

* Letters: uppercase QEMU -> front-end is free for `C`; front-end -> QEMU uses a word, matched
  with `strncmp(l, "clip ", 5)` next to `cap`/`btn`/`lock` (a `case 'c'` in the switch would
  swallow `cap`).
* Base64 (standard alphabet, no line breaks) keeps the channel ASCII and newline-free;
  `InputChannel._on_ready` already decodes lines as ASCII.
* **Input line buffer:** `inbuf[256]` -> 8 KiB (`clip ` + base64 of 4000 bytes = 5341). Add an
  overflow flag: a line that doesn't fit is **dropped whole** at the next `\n` (today it would be
  truncated and run, which for base64 means a corrupt clipboard).
* **Output:** `ost_input_printf` writes 160-byte lines with a non-blocking
  `qemu_chr_fe_write`, ignoring short writes. A `C` line of up to ~1.4 MB will short-write on a
  TCP socket and break the stream. Add an output queue (`GString *outq`): every write
  appends to it and `ost_input_flush` sends what the socket takes; the rest is sent from a
  `qemu_chr_fe_add_watch(G_IO_OUT | G_IO_HUP)` callback. Cap the queue (e.g. 4 MiB): when a `C`
  line would exceed it, drop that `C` line, not the input events. Clear it on
  `CHR_EVENT_CLOSED`. (This also fixes the latent short-write issue for the existing lines.)
* No `C` lines while the channel is closed; the latest guest text is not replayed on reconnect
  (it would overwrite whatever the user copied on the host in the meantime).

### 4.4 Front-end

New module `frontend/openstacks/clipboard.py`, class `ClipboardBridge(channel, instance)`,
created where the controls `InputChannel` lives (it is per player tab):

Host -> guest:
1. Source: `QGuiApplication.clipboard().dataChanged`, mode `Clipboard` only; plain text only
   (`mimeData().hasText()`).
2. Skip when: setting excludes this direction; `clipboard.ownsClipboard()` is true **or** the text
   equals `last_from_guest` (Wayland/some X11 setups report ownership unreliably, so compare
   too); text equals `last_sent` (dedupe); the mime data carries a password-manager flag
   (Windows formats `ExcludeClipboardContentFromMonitorProcessing`, or
   `CanIncludeInClipboardHistory` = 0; Linux `x-kde-passwordManagerHint` = `secret`); empty.
3. **Focus gate:** send only while this instance's player tab / pop-out window is active. A
   change while it isn't marks the bridge dirty; the text is sent when it gains focus (and once
   when the channel connects, which covers boot like HD-Player's 0x1400daf10).
4. Encode: cut to 4000 UTF-16 code units like HD-Player, then to modified UTF-8 (supplementary
   characters as surrogate pairs, each 3 bytes; drop U+0000), then cut to ≤ 4000 bytes on a
   character boundary. Python:
   ```python
   def to_guest(text: str, cap: int = 4000) -> bytes:
       out = bytearray()
       for c in text.replace("\0", "")[:cap]:          # HD-Player: QString.left(4000)
           o = ord(c)
           if o >= 0x10000:                             # surrogate pair, 3 bytes each
               o -= 0x10000
               b = (chr(0xD800 + (o >> 10)) + chr(0xDC00 + (o & 0x3FF))).encode("utf-8", "surrogatepass")
           else:
               b = c.encode("utf-8", "surrogatepass")
           if len(out) + len(b) > cap:                  # cut on a character boundary
               break
           out += b
       return bytes(out)
   ```
   then `channel.send("clip " + base64(cesu)); channel.flush()`.

Guest -> host:
1. `C <base64>` from the channel -> bytes -> decode leniently:
   `b.replace(b"\xc0\x80", b"\0").decode("utf-8", "surrogatepass")`, then join surrogate pairs
   with `.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")` (accepts 4-byte
   UTF-8 and CESU-8; stray halves become U+FFFD).
2. Skip if the setting excludes this direction. Set `last_from_guest = text`, then
   `clipboard.setText(text, QClipboard.Mode.Clipboard)`. Don't set `Selection` (X11 PRIMARY):
   HD-Player does, but it clobbers the user's middle-click selection; Windows has none anyway.
3. The resulting `dataChanged` is skipped by rule 2 above; the guest wouldn't echo it either.

VNC display mode: `vnc.py` already parses ServerCutText / extended clipboard, but our QEMU has
no VNC clipboard source for the guest; use the same bridge there (the controls channel is
independent of the display).

### 4.5 Setting and privacy

* Per-instance `clipboard: str = "both"` in `config.py`: `both | to_android | to_host | off`,
  in the instance settings next to Microphone / Shared folder, applied live (`qom-set` of
  `clip_to_guest` / `clip_to_host`, and the bridge reads it).
* **Default `both`** [D]: BlueStacks shares both ways with no option, and the issue asks for
  copy/paste to work. Unlike the microphone or a shared folder, the user triggers each transfer
  (a copy), and the focus gate (4.4 step 3) means the host clipboard reaches Android only while
  the user is in that instance, so a background app on Pie64/Nougat64 (which can read the
  clipboard freely) doesn't see everything copied on the desktop. Password-manager flags are
  honoured. If the maintainer prefers privacy-first, the only change is the default.
* Never log clipboard text (QEMU or front-end); log lengths only.

### 4.6 Size caps

| path | cap | why |
|---|---|---|
| host -> guest | 4000 bytes of modified UTF-8 (message ≤ 4012) | guest copies 0x1000 bytes (1.2); HD-Player uses 4000 too |
| channel `clip` line | 8 KiB | 4.3 |
| guest -> host | `VMSG_IN_SIZE - 13` = 262131 bytes today; QEMU forwards up to 1 MiB | in window |
| `C` line in the output queue | queue cap 4 MiB | 4.3 |

Guest clips above 262131 bytes crash system_server in `getHostBoundBuffer` (`xdbgBreak`), a
soft reboot of Android. Apps can hand the clipboard up to ~1 MB (binder limit, UTF-16), i.e. up
to ~1.5 MB of modified UTF-8. This is pre-existing (any hcall) and BlueStacks has the same check
with its own window size (not measured). Follow-up, separate change: raise `VMSG_IN_SIZE` to
0x200000 (BAR1 to 32 MiB: 8 slots x (2 MiB + 256 KiB + 4 KiB)) after checking the BAR still fits
the 32-bit hole and the guest's `remap_pfn_range` of the larger window. Recorded in BACKLOG, not
part of this feature.

### 4.7 Fallback

None needed for the four images: every one has both pieces (section 3), and the debloat patch
keeps BstCommandProcessor. If BCP never parks the gcal request (it isn't running), host ->
guest simply stays queued; guest -> host works regardless (it's in system_server). `cmd
clipboard` does not exist on any image (Tiramisu/Rvc `ClipboardService` have no
`onShellCommand`; no `ClipboardShellCommand` in Pie/Nougat), and `service call clipboard`
transaction codes differ per release and need the shell package as caller: not worth it. An
optional "Type clipboard into Android" action could use `adb shell input text` for ASCII, but
that is a different feature.

### 4.8 Checks

* QEMU-level (headless): feed `clip <b64>` lines and check the queued gcal bytes
  (`{0x3f9, 13+len, len+1, text, 0}`, newest-wins, > 4000 refused, overflowing line dropped);
  feed a fake hcall 18 message and check the `C` line and `out+0 == 0`; short-write path of the
  output queue with a slow reader.
* Front-end unit: modified UTF-8 encode/decode round trips (ASCII, CJK, emoji, NUL, 4-byte and
  CESU input), the 4000-byte cut on a character boundary, loop rules.
* Live, Pie64 and Tiramisu64 (and Rvc64/Nougat64 if quick): copy on Windows -> paste in Chrome /
  a text field; copy in Android -> paste in Notepad; emoji and CJK both ways; no ping-pong
  (watch `logcat -s ClipboardService BstCommandProcessor-CommandHandler` and the qemu log
  counts); 5000-character host text arrives cut at 4000; the "Share clipboard" setting off in
  each direction; Tiramisu's access toast is expected once per app.

---

## 5. Open questions

1. ART's exact `GetStringUTFChars` output for supplementary characters (4-byte vs CESU-8) and
   whether Tiramisu's CheckJNI accepts 4-byte input in `NewStringUTF`. The plan avoids depending
   on either (strict CESU-8 out, lenient decode in). [I]
2. Whether the Pie64 hook is byte-identical to Rvc64's (compact dex not decompiled; strings
   match). [I]
3. HD-Player's hcal in-window size for system_server's connection (would tell whether BlueStacks
   also crashes above some clip size).
4. Whether Tiramisu's SystemUI shows the Android 13 clipboard overlay ("Copied" chip) when BCP
   sets a host clip. Not traced; cosmetic.
5. What 0x140342dd0 (the keymapping module) does with the host text. Not needed for this
   feature.
6. Rvc64/Nougat64 `ClipboardService` dereferences `clip` before the null check on
   `clearPrimaryClip` paths (BlueStacks bug, not ours); worth a glance if a "clear clipboard"
   crash is ever reported.

---

## 6. As built (NOTES 10ae)

Differences from the plan in 4 and what the live runs (Tiramisu64, Pie64) showed:

* **Direction switches are not QOM properties.** The front-end sends `clipmode <bits>` over the
  controls channel (1 = host -> guest, 2 = guest -> host). QEMU starts at 0 on every connect and
  resets to 0 on disconnect, so no text moves without a front-end that has said what it wants.
* **Guest -> host is capped by the guest at 16351 UTF-16 units.** Whatever the clip size (tested
  100000 ASCII chars, 30000 CJK, 20000 emoji), `libhostcall_jni` sends at most 16351 units
  (49053 bytes of modified UTF-8); the cut can leave a lone high surrogate, which the front-end
  drops. So the `getHostBoundBuffer` crash in 2.2 cannot be triggered with the clipboard on these
  images (Tiramisu64 and Pie64 measured).
* hcall 18 replies u32 0 at out+0 and, like hcalls 22/44, at out+bufLen and +4.
* Emoji travel as CESU-8 pairs and arrive intact in Java (`getText`); CRLF text from Windows
  arrives as LF (Qt converts) and returns as CRLF.
* Test helpers: the guest's `app_process` is killed when it calls `ActivityThread.systemMain()`,
  and a *root* caller of `IClipboard.setPrimaryClip` makes the service clear the clip. Calling
  `IClipboard` through `ServiceManager` as the shell user works (get / set, any label).
* **Android -> host is stricter than BlueStacks (decision).** HD-Player applies every guest
  text at once, whatever the user is doing. Here any background Android app could overwrite or
  flood the host clipboard, so a `C` text is applied only while the instance is in front or was
  in the last 2 s, only the newest one is kept, and the host clipboard is written at most every
  200 ms. Host -> Android is in front-only as in 4.4.
* **4.4 as built, host -> Android:** text is pushed on a host clipboard change while the
  instance is in front, and on connect / focus-in **only if the host clipboard changed after
  OpenStacks started** (and after this instance last synced). Text that was already on the
  clipboard before the app started is never pushed (BlueStacks pushes it at boot).
* **Output queue (4.3):** control lines and the clipboard are separate: at most one unsent
  `C` line is kept (the newest replaces it), it enters the write queue only when the queue is
  empty, control lines queue behind it and are never dropped because of clipboard data (their
  own cap is 1 MiB). All callers hold the BQL; there is no mutex.
* Only `clip` carries 0x3f9: the generic `g <opcode>` line refuses it. A gcal queue overflow
  never drops a queued 0x3f9. The `processRequest` log line is skipped for method 18 (its
  payload words are the first bytes of the copied text) and the hcall 18 line is limited to one
  per second.
* Also treated as a password-manager flag: Windows `Clipboard Viewer Ignore`.
* Known, pre-existing: the controls socket (127.0.0.1) has no authentication, so any local
  process can inject input or clipboard text (BACKLOG).
