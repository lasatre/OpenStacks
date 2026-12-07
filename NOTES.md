# OpenStacks dev notes (post Claude migration)

The old canon, not included in this repository, (`../grbridge/NOTES.md` §1–69, `../qemu_bst/REPORT.md`, `../FINDINGS.md`)
stays as the historical record. **Its numbering is off by 10 for the late phases**
(NOTES §69 = Phase 59). Treat its conclusions as hypotheses: §1 below refutes several.

Workspace: `dev/` (git; layout reorganised in Phase 74, see §10l and README.md).
`qemu/hw/misc` is the ONLY canonical device source (older entries say `src/hw/misc`).
Build: `qemu\build.cmd`. Boot: `python boot.py <run> [--vnc 1] [--env K=V]`.
Assets: `python tools\prepare_assets.py`. Grade: `python tools\grade.py <run> --write`.
Monitor: `tools\mon.py` (port 4456).

## Current best configuration (Phase 74: everything from the user's BlueStacks install)

    python boot.py <name> --vnc 1

boot.py defaults are the working path: assets/Pie64 (kernel.bin + pristine initramfs.bin
cut from fastboot.vdi, Root.vhd, Data_template.vhdx = BlueStacks' blank Data_orig.vhdx),
CPU qemu64+SSE4, host props from bluestacks.conf, PGA_SLOTSHIFT=1, GR_PURE=1, GR_HPP=0.
(Before Phase 74: --root Root.vhd with ../qemu_test images, initramfs_full_p49bak.bin.)

-> sys.boot_completed=1 (~3 min), adb works (refs\HD-Adb.exe connect 127.0.0.1:25556),
focus = com.uncube.launcher3/HomeActivity; 24 GL clients (surfaceflinger, systemui,
launcher, Play Store, GMS, settings, system_server). Screenshot:
dev/shots/phase65_bluestacks_home.png. History of how we got here: §5–§10.

## 0. Environment (2026-11-17, F:\Projects\BluestacksReversing)

- MSYS2 ucrt64 installed (winget + pacman list from REPORT §2). `dev\build.cmd` -> Build OK.
- BlueStacks 5.21.550.1031 installed; `libOpenglRender.dll` sha256 == `refs/` copy
  (af2c643c...), so the `GR_DLL_PATH` hardcode is correct on this machine.
- WSL `Debian` has e2fsprogs 1.47.2 (debugfs/e2fsck/mke2fs/losetup), runs as root.
  No qemu-img there yet (`apt install qemu-utils` if VHD<->raw is needed).
- `qemu_bst/build.cmd` TRAP (now neutralised): it copies `qemu-patch/hw/misc/*` over
  the tree, and `qemu-patch/gr_render.c` was the STALE Nov-11 copy (2878 lines, no
  Phase 57–59 code). The tree copy (3136 lines) is what the p59 exe was built from.
  Fixed by copying the tree version over it (stale kept as `gr_render.c.stale_20261111`).
- `dev\boot.py` uses `snapshot=on` on both drives by default, so image files never drift.
  The 51 old `qemu_test\boot_bst_*.cmd` still point at the old C:\Users path (unused).
- Backups: `qemu_test\Data_fresh.qcow2.bak_p59` (the disk 59B ran on),
  `qemu_test\Data.qcow2.bak_20261112` (user-extracted).

## 1. Corrections to the old canon (evidence: archived `grbridge/shots/*_out.log`)

1. **Phase 59B ran on `Root_p54.vhd` + `Data_fresh.qcow2`** (boot_bst_p54fresh.cmd;
   serialP54F.log == phase59_bootB_serial.log byte-for-byte), not Root_dpyfix.
2. **sfIdx=4 census across every archived boot**: present in phases 43–51 and 52A (64),
   **0 in 52B and every boot after**. The regression predates the phase-57 echo drop,
   Cave C, and the fresh-Data test, so the Phase-60 "echo pacing" premise (HANDOFF §4) is
   refuted as the root cause.
3. **The "raw 0x2714 record" of 52A is not a cid=1 post.** The first 16 bytes of every
   reconnect hello (cid>=2, n=276) carry the guest goldfish-encoder record that was queued
   when the previous connection died: `{op, totalSize, args}`. The lead op tracks walk
   depth: phase 51 = 0x2711, 52A = 0x2714, 53..59 = 0x2715.
4. **From phase 53 on, the 0x2715 lead has bufSize 0x17DD0290 in every boot** (53, 56,
   57, 58A/B, 59B, and the dev setup repro), even across builds and images. Factorisation
   with the true ret=11 gives count = 0x007F4563. Those bytes appear in no served
   reply we logged. Best reading: the guest never sends numConfigs on the p52+ images; the NOPed
   value gates (state-4) let it go on with an uninitialised count.
5. **The 262144 "storm" follows the IMAGE, not the environment.** Same exe + same Data:
   Root_p54 -> wantLen=262144 x3051 in 20 s; Root_p50 -> 0 (p60A). REPORT §52's
   "environment-class / Data drift" attribution is refuted. The p52+ image edits (FIX G:
   NOP 0x18123 + all value gates NOPed + alloca mask) are the prime suspect.
6. **Phase 59b's "real small-index records are exactly 8 B" is false.** 52A's own log:
   `guestwrite cid=2 n=16 first=0x4: 04 00 .. -> exeFrame sfIdx=4`. On Root_p50 the 59b
   rule drops the guest `{4}` n=16 record on every reconnect (p60A).
7. **Phase 59 #1 (raw-0x2714 pair arm) is reachable and harmful** once `{4}` passes: our
   sfIdx=4 translation writes 0x2714 at RBASE, rcTryParse arms the pair at reply+0, and
   the exe's own prefill lands at reply+8 (wpos=16). p48ret's wpos==8 gate never matches,
   so there's no 0x2715 commit (p60B).

## 2. Phase 60 — image vs code (2 graded boots + 1 setup)

| run | image | knobs | sfIdx | lead | 262144 | 0x2715 commit |
|---|---|---|---|---|---|---|
| setup1_p59repro | p54 | default | {3:1} | 0x2715 (0x17DD0290) | 3051 | 0 |
| p60A_imgp50 | p50 | default | {1:10,3:1} | 0x2711 | 0 | 0 |
| p60B_imgp50_echo1 | p50 | ECHO_MODE=1 | {1:10,3:1,4:5} | 0x2711 | 0 | 0 |

setup1 reproduces 59B exactly (the move broke nothing). p60A: image swap kills the storm,
but 59b drops `{4}`. p60B: `{4}` passes, `{34,11}` is served, but the pair is double-staged
(§1.7).

Code: `GR_ECHO_MODE` (2 default = phase-59; 1 = 59b small-index drop off; 0 = no drops).

## 3. Phase 61 — pair arm off (1 graded boot so far)

| run | image | knobs | sfIdx | 0x2715 commit | req=1632 | bootanim |
|---|---|---|---|---|---|---|
| p61A_p50_echo1_noarm | p50 | ECHO_MODE=1, PAIRARM=0 | {1:11,3:1,4:6} | 6/6 | 0 | 0 |

Code: `GR_PAIRARM` (1 default = phase-59 arm; 0 = off). Per attempt (cid=3):
`exePrefill 0x2714 -> reply+0`, seq19 out=`22`(34), `exePrefill 0x2715 len=1636`,
seq20 ret=`0b` (rctl2715fb pos 4/8), seq21 `0b` (fb pos 8/8), then **disconnect**. Same
shape as 52A (which REPORT §52 attributes to the alloca bomb at 0x18201 on that image).

## 4. Next

1. **Freeze at the death point.** Boot the §0 config, `mon.py freeze <dir> --stay` right
   after the first `exePrefill 0x2715`, scan the 3 windows for the logd ring / tombstone
   (`Fatal signal`, `libEGL_emulation`, `eglDisplay`, `initialize+0x`). Question: does
   Root_p50's libEGL (markers image, alloca mask NOT applied) crash in config prep
   (alloca bomb) or bail on a gate?
2. If it's the alloca bomb: build ONE new image = Root_p50 + ONLY the alloca mask bound
   (0x181e2 imm 0x7fffffff0 -> 0x7ff0), with none of the gate NOPs that seem to cause the
   storm (§1.5). WSL Debian recipe in old NOTES §48/§54/§55. Leave the gates original.
3. Check whether the third 4-byte read (seq21) is part of the BST numConfigs ABI or a
   misread, by comparing with 52A seq16..18 (`0b`, guestwrite `{0xb}` n=12, `0b`, `01`).
4. Untested pieces still in the code: phase-57 reply-echo drop (ECHO_MODE=0 would test
   it), phase-59 #2–#4 reserves.

## 5. Phase 61 freeze — the death is a surfaceflinger NULL-string crash (p61B_freeze)

Freeze 3 s after the 3rd `exePrefill 0x2715` (dev/tools/freeze_on.py; dumps in
runs/p61B_freeze/freeze, ~5 GB, untracked). 4 tombstones, all identical:
`SIGSEGV fault addr 0x0` in surfaceflinger: `#00 libc strlen+17 <- #01 libutils
String8::setTo+24 <- (#02 GLExtensions::initWithEGLStrings 0xa6618 <- #03
RenderEngine::create 0xa94dd, subagent static decode) <- #04 SurfaceFlinger::init+894`.

Static decode (subagent; libs dumped from Root_p50 into dev/guestlibs/ via
tools/dump_guestlibs.sh; image libEGL_emulation.so == qemu_test/dpyfix/libEGL_emulation.p50.so):
- stock libEGL.so egl_display_t::initialize ALWAYS returns 1; if the driver's
  eglInitialize fails it only logs a warning (level 5), and the cached EGL_VERSION/EXTENSIONS
  stay NULL. RenderEngine::create -> initWithEGLStrings(NULL, ..) -> strlen(NULL).
  => **the driver's eglDisplay::initialize (0x18060) returns false.**
- The driver's queryString never returns NULL once the init flag ([s_display+0x28]) is set.
- Image p50 bytes: 0x18123 `jne 0x1832a` INTACT (rcGetEGLVersion must be 1);
  0x181b6/0x181c1/0x18220 = phase-47 marker stores (mov byte [0x53018],0xd1/d2/d3 + NOPs);
  0x181e0 alloca mask movabs 0x7fffffff0 unpatched.
- The host trace shows the guest past 0x18123 (it reaches rcGetNumConfigs), so the false
  return is later; follow-up decode pending.
- Usage: libs under /android/system/... inside the image (BlueStacks layout); the VHDs
  are DYNAMIC (type 3, 8 GiB virtual), so convert with qemu-img (now in WSL Debian).

## 6. The "small-index records" are host residue, not guest data (Phase 62)

1. Follow-up decode (subagent): eglDisplay::initialize has NO false-return path after
   rcGetNumConfigs (0x181ad) on the p50 image (all later gates are marker stores; 0x18354
   is unreachable). rcGetNumConfigs_enc (lib_renderControl_enc 0x94a0) = write
   {0x2714,0xc,4} + exactly two 4-byte readbacks (numAttribs, then ret = numConfigs);
   rcGetConfigs_enc (0x95c0) = write {0x2715,0x10,bs,bs} + readback(buf, bs) + readback(ret,4).
   Our 34/11 match numAttribs=34, numConfigs=11 (bs = 34*12*4 = 1632). The observed THIRD
   4-byte read matches neither encoder function.
2. p61A serve/write interleave: the first dword of EVERY small guestwrite equals the reply
   served immediately before it (03->03, ANDR->ANDR, GL E->GL E, 01->01, 04->04). The
   "[idx][arg] index records" that phases 12-59 translated into sfIdx frames are
   our own read reply left at win[0..4).
3. p62A (GR_WINDUMP=1, dev build knob): for every write after the hello, the nonzero extent
   of win[0..0x10000) is [0..8], exactly the residue of our last reply plus our own
   post-relocation zero-fill. The guest's 8/8/16-byte writes add NO bytes to the client
   region. On a fresh connection the real goldfish record ({0x2711,16,4,4} =
   rcGetEGLVersion) IS at win[0..16), overlaying the hello (doorbell len=276).
   => The guest's stream protocol is still unknown: the records go somewhere other than
   win[0..0x10000), or the small doorbells carry no payload. HstStream decode
   (libOpenglSystemCommon, OpenCode DeepSeek V4.1 Flash) is in flight.
4. Consequence: everything keyed on sfIdx (exeFrame translation, pair machinery, the 0x2715
   commit) is driven by our own reply bytes. Its "success" in p61 is coincidental pacing,
   not protocol fidelity.

## 7. ROOT CAUSE: device slot mapping off by one (Phase 63)

1. HstStream decode (OpenCode Go DeepSeek V4.1 Flash; raw notes dev/re_scratch/hststream_notes.md),
   libOpenglSystemCommon: vtable _ZTV9HstStream 0x2a348. alloc (+0x50 -> hstAlloc 0x192d0)
   returns window+wcur (wcur += len; heap buffer if len > windowSize). flush (hstFlush
   0x18fb0) = WRITE ioctl 0x40087004 with len = wcur and data at window+0, then wcur = 0.
   readback (+0x60 -> hstRecvCopy 0x19270 -> hstRecv 0x18b70) flushes first, then
   READ ioctl 0x40087003 with want = the full length; the guest copies `want` bytes from
   window+0. commitBuffer/readFully are no-ops. The first WRITE after connect is the
   0x100-B handshake plus the first record (276 = 0x100 + 20). The ioctl arg is 8 B but
   only dword 0 is set; dword 1 = stack canary low half (ignore).
   Records are plain goldfish {u32 op, u32 len, payload}: there is NO index-record layer.
2. p62B (recscan: scan every slot window on each WRITE for goldfish records): guest
   channel c's records are in OUR slot c+1. Channel 1: {0x2713,20,0x1F03,0x400} at
   slot2+0x100 (after the handshake), then {0x2710,8} and {0x2711,16,4,4} at slot2+0.
   Slot 0 = control page (mailboxes at cid*0x10, served-cid at +0x870), so the windows
   start at BAR1 + (c+1)*0x40000. bst_pgaipc.c pga_window used c*0x40000.
   => **Since Phase 1 the guest never received one reply byte we served** (it read
   back its own records), and the host never saw a real record after the first one.
   Phases 12–62's sfIdx/echo/pair/commit machinery was built on that artifact.
3. Fix (knob PGA_SLOTSHIFT=1, bst_pgaipc.c): p63A shows the real op stream above and no
   storm, with the guest reaching rcChooseConfig. The served replies are still
   synthesised by the legacy shims (e.g. the 0x2710 reply), so they are meaningless.
   Big slots (cid >= 0x7f, BAR2) are untested for the same shift.

## 8. Next (redesign, not tweaks)

With the transport correct, the render lane should be a faithful pipe:
guest WRITE bytes (slot c+1, [0..len)) -> libOpenglRender's own decoder (the HstSocketHost
vtable recv path, exe semantics) -> its hstAlloc/hstSend reply bytes -> slot c+1 [0..want)
on READ. Plan:
1. Make PGA_SLOTSHIFT=1 the default.
2. Add GR_PURE=1: bypass every synthetic stage (sfIdx translation, rcInit step machine,
   prefill builders, pair/commit/fallback reserves, echo drops, synOp, string-class clamps)
   so OP_WRITE only appends the guest's bytes to the exe record lane, and OP_READ only serves
   what the exe staged (blocking up to a bound for the exe's reply). Keep the knob-off path
   intact for A/B.
3. Boot GR_PURE=1 and grade: rc op census, eglChooseConfig/eglCreateContext progress,
   bootanim, screen_pga.bmp.
4. Re-test on Root.vhd (pristine, no libEGL patches) once the pure lane works: most image
   patches compensated for garbage replies and should become unnecessary.

## 9. Phase 64: GR_PURE, a faithful HstSocketHost lane (first Android UI)

Code: gr_render.c "Phase-64 GR_PURE" block (pure_* / pvt_*), installed as a separate
vtable (g_vt_pure) when GR_PURE=1; OP_WRITE/OP_READ branch early into pure_write/pure_read.
All legacy shims stay intact for GR_PURE=0.

1. Contract (decoded, not guessed):
   - Guest (libOpenglSystemCommon HstStream, §7.1): WRITE(len) = records at window[0..len);
     READ(want) copies `want` bytes from window+0; ret = bytes served.
   - HD-Player hstPeekTimed 0x1402abde0: flush first (0x1402aabc0), then return data if
     avail >= needed; else ack the current request (0x1402aa750) and wait (0x1402acc90):
     0 = new request, 0x6e = ETIMEDOUT, 0x68 = disconnect. Flush: replies larger than the
     window go out in window-sized chunks (one guest READ each); small ones get ret = sendWpos.
     vt+0x38 = destroy (frees the 0x228 sock).
   - DLL RenderThread::main (libOpenglRender 0x18012b64c..849, Sonnet subagent decode):
     createFinish(+0x50); loop { +0x40 (release prev packet); peek(+0x08, 8, &out)
     (NO timeout argument: r9 is stale); recv(+0x00, size) = full packet incl. header;
     decoders }. ANY non-zero peek/recv return ends the thread and leads to destroy.
     Decoders alloc replies via +0x30 and flush via +0x28 or the next peek.
2. Implementation: guest bytes are read in place from the guest window. The WRITE is acked
   when the DLL consumes its last byte (tail copied out first) or before a flush. Replies are
   staged in a private 8 MiB buffer and delivered by pure_flush (called from peek and +0x28)
   on the guest READ, chunked by window size. createFinish consumes the 0x100 handshake
   (parses "%s (pid %d, tid %d) %d %d %d"; HPP only if the 3rd int != 0; sf sends "0 0 0").
3. Boots (Root_p50, Data_fresh, PGA_SLOTSHIFT=1, GR_HPP=0):
   - p64A/B: peek returned -1/0x6e on "no data" -> DLL destroy right after the first reply.
   - p64D (flush-in-peek, blocking peek): the full real renderControl conversation:
     GLString, RendererVersion=1, EGLVersion {1,4}, NumConfigs (34 attribs, 10 configs),
     GetConfigs 1500 B, EGL vendor/ext strings, ChooseConfig, CreateContext=1,
     CreateWindowSurface=2, CreateColorBuffer=3, MakeCurrent, ... 854 writes / 681 replies.
     Stalled at rcReadColorBuffer (0x2727, 5.76 MB reply > 256 KiB window: no chunking).
   - p64E (chunked flush): 7 channels: surfaceflinger x2 (cid0 = the rcFBPost lane),
     com.android.settings x2, com.android.systemui x2, system_server. Then a stall.
   - p64F (+ the render window moved to a UI thread with a message loop; it used to be made
     on the worker, which never pumps messages): screen_pga.bmp = real composited frame,
     the status-bar clock "9:10" (5,758,200 of 5,760,000 bytes nonzero).
4. Open: all channels stop after roughly 20-60 s with WRITEs unconsumed (the DLL render
   threads are blocked inside the DLL, not in our callbacks; no "waiting >3 s" flush logs).
   Last ops: cid0 rcFBPost (0x2722), cid1 rcSetWindowColorBuffer-class 0x271f, GLES
   traffic on the app channels. Suspects: a DLL-internal lock held across the post
   callback / readPixels lane (readpix_engine calls FB getPixels every ~10 s; post_install
   starts PgaStartReadPixels), a sync/fence wait (rcCreateSyncKHR family + SyncThread),
   or the DLL expecting HD-Player's display/subwindow callbacks. Next: per-thread stack
   snapshot of the QEMU process during the stall (e.g. procdump / WinDbg `~*k`) to see
   where the DLL threads wait.
5. Colour: the dump looks dark red; check the channel order in bmp_write/the PNG converter
   (the BMP is written as-is from the DLL's buffer, so it may be RGBA vs BGRA).

## 10. Phase 65: the "stall" was two bugs (now fixed). Android boots fully.

1. gdb thread dump (dev/tools/stall_stacks.py): DLL render threads idle in our pure_take,
   no host deadlock. The pstall watchdog showed every channel drained, acked and answered:
   the guest itself had stopped.
2. Bug 1 (guest kernel panic at about 23 s, in every p64 run; `mon info status` =
   "paused (shutdown)" because of -no-reboot): Oops in bstpgaipc_read_write <-
   bstpgaipc_fops_compat_ioctl, comm=ncube.launcher3 (a 32-bit app). The write went to
   ctl_page - 0xc = the mailbox of cid -1 (open() sets cid = -1; the probe maps one page,
   ioremap_nocache(BAR1, 0x1000)). Cause: the Phase-50/51 .ko patch (ko sha 78600deb in
   initramfs_full.bin) put a code cave in compat_ioctl, assuming it was dead in an
   "x64-only guest". It is not: 32-bit apps use it. The pristine compat_ioctl (ko 495ad40d)
   re-encodes _IOW size 4 -> 8 for cmds 3/4 and forwards everything to fops_ioctl.
   Fix: boot qemu_test/initramfs_full_p49bak.bin (pristine .ko; the only other delta vs
   initramfs_full.bin is the phase-55 blank-Data formatter in bstsetup.env). boot.py
   gained --initrd.
3. Bug 2 (lost completions): with the pristine .ko there was no panic, but system_server
   was killed by the Android Watchdog. Its android.ui thread held the AMS and WM locks while
   blocked in BpSurfaceComposer::captureScreen, and SurfaceFlinger was the only native
   process debuggerd could not dump (stuck in the .ko). Cause: bst_pgaipc pga_complete wrote
   the single served-cid register (BAR1+0x870) even while the previous completion's IRQ was
   unacked, so the earlier cid was lost and its waiter slept forever. HD-Player's
   hstRaiseInterruptAcked (0x1402aa750) waits for the ack first. Fix: a completion FIFO;
   the next cid is delivered on the BAR0+8 ack (queue depth reached 2 in p65G).
4. Side findings: the DLL's real GL extension string has no native_sync and no
   host_composition (Vulkan features + GLES 3.2), so GR_NO_NATIVESYNC was a dead end (knob
   kept, harmless). mon.py now resolves dump paths to absolute (QEMU's cwd is the run
   dir). HD-Adb (v36) kills a newer adb server (v41) on the host when it starts. The QEMU
   process also hosts RivaTuner's Vulkan layer and both NVIDIA and AMD ICDs (dual GPU):
   keep in mind if GPU issues appear.
5. Result p65G_cq: boot_completed=1, the BlueStacks home screen renders.

## 10b. Phase 66: pristine Root.vhd boots too; colour fix

- p66A_rootpristine: --root Root.vhd (pristine, no libEGL patches) + the Phase-65 defaults
  gives boot_completed=1, launcher HomeActivity focused, 23 GL clients, no panic. The p50
  image patches are no longer needed.
- Colour: the DLL frame buffer is RGBA, but bmp_write dumped it as BMP (BGRA), so captures
  looked dark red. The real BlueStacks background is dark blue. bmp_write now converts;
  dev/tools/shot.py makes PNGs (--rgba for older captures). Screens:
  dev/shots/phase66_home_pristine_root.png (correct colours).

## 10c. Phase 66: interaction over ADB works; BlueStacks adbd allow-list

- BlueStacks' adbd only allows certain FIRST words in `adb shell` commands (getprop,
  dumpsys, ... are allowed; echo/id/uptime/am/toybox get an immediate CLSE = "error: closed").
  Workaround: start every command with an allowed word, e.g.
  `adb -s 127.0.0.1:25556 shell "getprop ro.serialno >/dev/null; am start -a android.settings.SETTINGS"`.
  (Not fd exhaustion: the raw CNXN/OPEN probe shows CLSE on the first OPEN of a fresh connection.)
- Use one adb only: the system adb (C:\Path\platform-tools, v41) and refs/HD-Adb.exe (v36)
  kill each other's server.
- Settings opened via am start renders correctly (dev/shots/phase66_settings.png).

## 10d. Phase 67: live display over VNC; front-end updated

- bst_pgaipc (gr=on) registers a QEMU graphic console (qemu_graphic_console_create) and a
  30 Hz main-loop timer copies each new renderer frame (gr_render_frame(): RGBA + seq,
  bumped by the DLL's pixel post and the getPixels fallback) into the console surface
  (x8r8g8b8). Build now has VNC (configure without --disable-vnc).
- QEMU picks the first console for VNC: run with `-vga none -parallel none` (the default
  parallel port is a vc text console that would come first; `-vnc ...,display=<id>` fails
  in QEMU 11 on that text console's missing 'device' property). boot.py --vnc N does this.
- dev/tools/vnc_shot.py (raw RFB client) grabs a frame: phase67_vnc_home.png = 1600x900,
  correct colours.
- openstacks front-end (outside git, original in the user's 7z): adb.shell() prefixes the
  adbd allow-list word; qemu_engine GR_ENV = Phase-65 knobs, default initrd =
  initramfs_full_p49bak.bin, `-vga none -parallel none` with gr=on; instances.conf points
  at F:\Projects\BluestacksReversing (dev build, pristine initrd; instance Pie64 uses its own
  qemu_test\Data_ost1.qcow2, a copy of the known-good Data); selftest 16/16 with PySide6
  6.12 in openstacks\.venv.

## 10e. Phase 68: touch input through "BlueStacks Virtual Touch"

Decode (Sonnet subagent; scratch dev/re_scratch/{vmsg,inp}.dis):
- bstvmsg host->guest push: guest hard ISR (.text+0x460) reads cid = shm+0x1c (<0 = none),
  writes BAR0+0x28 (clear); the threaded handler calls cb(cid, shm+host_off) and then writes
  BAR0+0x38 = cid (ack). One message in flight (a second IRQ before the ack corrupts the list).
- bstinput inpOnReceive: u32 type at +0: 0 keyboard (u8 set-1 scancode at +4 into serio
  "bstkbd"; 0xFF = sysrq escape), 1 IME (s32 len at +4, bytes at +8 -> /dev/bst_ime),
  2 touch, 3 gamepad, 4 control ({4,0} = /system/bin/bstshutdown).
- Touch = 132 B: type 2 + 16 x {u32 x, u32 y} (MT protocol A, ABS_MT_POSITION_X/Y 0..32767,
  0x7fffffff = no contact); each message is a full snapshot; all-none = lift.
Implementation (bst_vmsg.c): push queue (serialised by the 0x38 ack, touch moves coalesced),
BAR0+0x28 deasserts INTx and resets shm+0x1c to 0xFFFFFFFF; a QEMU abs+btn input handler
maps the left button + absolute position (QEMU abs range 0..0x7fff = the device's range) to
touch frames. It is re-activated at machine-init-done so it is first in QEMU's handler list
(unbound: binding to a console hides it from the absolute-mode check).
Fix: shm+0x1c was initialised to 0 = "cid 0 pending" on every shared-IRQ ISR run, causing
the spurious "atkbd serio2: Unknown key pressed (code 0x0 on bstkbd)" lines (now 0).
Note: QEMU's VNC server switches a client to absolute mode only on SetEncodings (real viewers
send it; dev/tools/vnc_tap.py now does).
Result p68D: a VNC click on App Center opens com.bluestacks.gamecenter/AppCenterActivity
(dev/shots/phase68_after_tap.png).

- Keyboard: VNC keys -> QEMU PS/2 keyboard -> guest "AT Translated Set 2 keyboard" -> Android
  (InputDispatcher RecentQueue shows the KeyEvents; dev/tools/vnc_type.py). getevent prints
  nothing from adb shell here (no access), so use `dumpsys input` to verify input.
- Networking works: App Center's Store loads its online catalogue (phase68_typed.png).

## 10f. Front-end launch verified (openstacks.qemu_engine, no GUI)

Starting instance Pie64 through QemuEngine.start boots to the home screen; a VNC frame on
5901 = dev/shots/phase68_frontend_boot.png. Front-end fixes (outside git): qemu_bios_dir in
instances.conf pointed at the old machine; `-vnc 127.0.0.1::PORT` was never valid (the old
build had no VNC), it is now `127.0.0.1:(PORT-5900)`; Root.vhd is attached with snapshot=on
so the pristine image is never modified (user data lives on Data_ost1.qcow2).

## 10g. Phase 69: audio playback (bstaudio)

(Capture is implemented in 10aa; this section is the protocol decode.)

Decode (Sonnet subagent; dev/re_scratch/{dis,ro,reladata}.txt). It corrects the old stub:
events at BAR1+0x000 (7 = playback period, 13 = capture), command mailbox at BAR1+0x400
{op, -, len, payload @+0x0c} + doorbell BAR0+0x00 (nothing read back), IRQ ack BAR0+0x08,
counters (free-running PERIOD counts) capture +0x800 / playback +0xc00, rings capture +0x1000 /
playback +0x21000 (<= 0x20000 each), BAR1 = 0x80000. Ops: 1/8 init, 3/0xa config {rate,bits,
channels,buffer_bytes,period_bytes,bytes_per_sec,frame_bytes}, 4/0xb start, 5/0xc stop,
6 data-available {count, offset}. One period per event (the guest advances one period per
pointer call); serialise on the ack; reset the counter on config.
Implementation (bst_audio.c rewrite; stub kept as re_scratch/bst_audio.c.stub_pre_p69):
the QEMU audio voice (audio_be_open_out) pull callback consumes the playback ring period by
period and posts type-7 events; without an audiodev (and for capture = silence) a real-time
period timer paces. After config the event type stays parked, so spurious shared-IRQ ISR
runs see delta 0 (the pre-config "bstaudio_isr Unknown cmd = 0" noise remains: the IRQ line
is shared with virtio-net).
boot.py --audio dsound (default, host speakers) | wav (runs/<run>/audio.wav) | none.
Verified p69A (wav): a UI click recorded twice (peak 1474 at 0.0 s and 2.7 s); AudioFlinger
standby/resume works (op 5 / op 4). adbd blocks `adb push` (sync protocol fault), and the
shell user cannot open /dev/snd, so test via Android sounds (tap a clickable view).
Front-end: qemu_engine adds -audiodev dsound,id=snd0 + bstaudio audiodev=snd0.

- Front-end VNC client (openstacks/vnc.py, outside git) had both input messages wrong:
  send_pointer packed type 4 with a 5-field format (struct.error on every mouse event) and
  send_keysym packed type 5 with a u16 key. Fixed to RFB PointerEvent (5,mask,x,y) and
  KeyEvent (4,down,pad,u32 keysym). Verified: the RfbClient receives 1600x900 frames and
  its click opens App Center (dev/shots/phase69_fe_click.png).

## 10h. Phase 70: full ADB (gate property served by bstvmsg)

- Gate: BlueStacks adbd `bst_allow_adb_cmd(char*)` @0x4162f0, called from handle_packet on
  every A_OPEN with the text after the first ':' (`shell:ls` -> `ls`, `sync:` literal); also
  re-checked per sync request path in file_sync_service (that was the push "protocol fault").
  Core `_bst_allow_adb_cmd` @0x415df0: allow all if `atoi(bst.enable_adb_access) > 0` or
  /data/downloads/.tmp/.adbconnect exists; otherwise prefix-match against comma tokens on the
  first line of /data/downloads/.adbcmd (`*` = all; fgets keeps the newline, so the last
  token never matches); a missing file denies everything.
- Source of the property: host props -> initramfs `bstconf` (bstvmsg GetProps, method 1) ->
  /.bstconf.prop -> /data/.bstconf.prop -> init. Real host value comes from bluestacks.conf
  `bst.enable_adb_access="1"`. bst_vmsg.c now serves it by default and gained
  `props=k=v;k=v` and `propsfile=<path>` device properties (appended; one k=v per line).
  The per-request log line is capped (method 0 polls made the qemu log 46 MB).
- Result p70_adb: unrestricted shell (id/echo/uptime), 5 MB push+pull byte-identical,
  40/40 shells and 10/10 disconnect/connect cycles clean. The old "offline" flapping was the
  gate closing adb's own service opens plus HD-Adb (v36) vs platform-tools (v41) killing each
  other's server; the front-end now prefers the PATH / platform-tools adb, HD-Adb last.
- Install: `adb install` works (ExternalStorageProvider reinstall: Success 0.5 s). BlueStacks
  PackageManagerService.installPackageLI -> isGoogleAppUpdateUnsafe refuses
  com.android.chrome / com.android.vending / com.google.android.gms ("has not been validated
  for this platform", INSTALL_FAILED_INVALID_APK) until a `com.google` account exists; with a
  test account added (as uid 10004 via addAccountExplicitly) Chrome install-multiple succeeded.
  System APKs from /system are odexed ("code is missing") so they are no install test.
- Also found: bst.version / bst.oem / bst.country are empty in our guest, so every rule in
  /data/downloads/.config.db (BstFilterAppsService: GL/ABI/hotfix tweaks) is rejected by a
  NumberFormatException. Real HD-Player supplies these; worth serving later.

## 10i. Phase 71: HD-Player host props (bst.oem/version/abi_list/...)

- Reference: the real /data/.bstconf.prop read (read-only, 7-Zip) from
  C:\ProgramData\BlueStacks_nxt\Engine\Pie64\Data.vhdx: 119 keys. HD-Player sends a fixed
  whitelist: global bst.* keys + bst.instance.<name>.* (prefix dropped) + bst.oem (oem cfg,
  "nxt") + bst.version (HKLM\SOFTWARE\BlueStacks_nxt Version, 5.21.550.1031) +
  bst.instance; bstsetconf.sh then appends serialno/imei/macs. Secrets in bluestacks.conf
  (refresh_token, nowgg_*) are not in the whitelist.
- dev/tools/bstprops.py rebuilds that set from bluestacks.conf at launch (reproduces the
  real file except two moved window coordinates); boot.py writes runs/<run>/bst.props and
  passes bstvmsg propsfile= (default --props host; --prop k=v overrides; --props min =
  built-ins). Overrides per boot: android_id, fb_width/height, dpi, cpus, ram,
  status.adb_port. The front-end has a copy (openstacks/bstprops.py) and writes
  logs/<inst>.bst.props from the instance settings.
- Built-in fallback list gained oem/version/country/locale/abi_list/instance.
- Result p71_props + front-end Pie64: props visible via getprop, 1600x900@240, home renders
  (Play Store icon now on the home screen). BstFilterAppsService loads .config.db:
  per-package Gl_renderer answers (bstfilterapps txn 20, e.g. com.infoldgames.infinitynikki
  -> Mali-G72, wildcard -> Adreno (TM) 650). The boot "loadConfigDb ... Permission denied"
  is a race inside BlueStacks: com.bluestacks.home writes the file via su (root umask),
  the FileObserver fires on CLOSE_WRITE before the chown/chmod, and the queued ATTRIB events
  reload it successfully. Rules gated on prodversion_gte 5.22.x stay off (installed 5.21).
- boot.py's monitor moved to 4456 (the front-end's Pie64 uses 4446; a just-killed dev boot
  made the front-end launch fail with "address in use").

## 10j. Phase 72: bstvmsg buffers 4K -> 256K (Rvc64_2 boot loop)

- Rvc64_2 (the user's original data disk, ~20 third-party apps) looped: system_server
  SIGTRAP in libhostcall_jni.so VmsgGuestClient::getHostBoundBuffer -> xdbgBreak, called from
  hcallSyncInstalledAppsRpc. getHostBoundBuffer(n) asserts n <= client+4 (the slot's in
  size, shm header +0x10). The installed-apps sync (method 6) is 6784 bytes; our in window
  was 4K. Now in = out = 0x40000, BAR1 8 MiB (8 slots x 0x81000). Boot stable, no crashes.
- Unity games (all arm64, ARM translation): the app's GL client attaches as a BIG slot
  (cid=127, BAR2) with handshake "... 0 0 1" (HPP requested); gr_render answers
  hpp=REQUESTED(unsupported), the client disconnects and the app aborts with
  "FORTIFY: pthread_mutex_lock called on a destroyed mutex". Needs the HPP / big-slot path.

## 10k. Phase 73: Unity / third-party apps run (HPP big slots + guest CPU features)

Two independent blockers, both fixed:
1. HPP transport (spec: dev/re_scratch/hpp_spec.md, from guest libOpenglSystemCommon,
   bstpgaipc.ko and HD-Player disassembly). Every third-party app (uid >= 10000, not
   com.bluestacks/com.google/com.android/...) asks the .ko for a BIG slot (cid 0x7f..0x86,
   BAR2 + (cid-0x7f)*4 MiB) and, after the 0x100 handshake ("... 0 0 1"), switches itself to
   a shared-memory ring: W[0] lock 0x55/0xaa, W[1] guest state, W[2] host state, W[3] reply
   ready, head +4, tail +8, slotLen[1022] at +0xc, 4 KiB slots from +0x2000; replies are
   written contiguously from +0x2000 (chunked, W[2]=3 = more follows). The host must
   memset the header and set W[0]=0x55 BEFORE acking the handshake WRITE, otherwise the
   guest's first lock reads 0 -> "Unexpected condition" -> exit(1) ("pthread_mutex_lock
   called on a destroyed mutex"). Kick = ioctl 0x7006 -> doorbell cmd 6: wake the render
   thread only, no IRQ (a spurious IRQ breaks the state machine). Host IRQ only when W[1] is
   2 (ring space / sync waiter, raised when the ring is found empty) or 3 (reply waiter).
   gr_render.c: hpp_init/hpp_take/hpp_flush/gr_render_kick under the unchanged pure vtable
   (the DLL is unaware); bst_pgaipc.c handles cmd 6 inline. Op census logged at close.
2. Guest CPU: QEMU's default qemu64 has no SSSE3/SSE4/POPCNT; libhoudini (ARM translation)
   then aborts translated apps via its deliberate crash at 0xdead0000 (libhoudini 0x2f1ab7).
   `-cpu host` and EPYC-Milan (AVX/XSAVE) make the initramfs `sh` jump to 0 and panic under
   WHPX, so the default is now `qemu64,+ssse3,+sse4.1,+sse4.2,+popcnt` (boot.py --cpu,
   front-end QEMU_CPU / env OST_CPU). AVX under WHPX is an open item (games may want it).
- Result (Rvc64_2, user's data disk): com.mindolin.nicedice (2D Unity) and
  com.Kayac.ShurikenCut (3D Unity) run, several HPP channels each, no crashes
  (dev/shots/phase73_unity_*.png). Portrait games are shown unrotated (display rotation
  is not applied to the console yet).
- Also seen: every bstpgaipc IRQ makes the guest bstaudio ISR print "Unknown cmd = 0" on
  the shared line (serial printk per interrupt): costly, fix with the perf work.

## 10l. Phase 74: production layout (self-contained repo, assets from the BlueStacks install)

- Layout: qemu/hw/misc (devices), qemu/apply_to_tree.py + qemu/build.cmd (fetches QEMU 11.1.0
  into deps/, also disables the meson symlink-install postconf that needs Developer Mode,
  copies the ucrt64 runtime DLLs next to the exe), frontend/ (moved from ../openstacks, now
  ../openstacks_pre_repo), tools/, docs/re (specs; raw dumps in docs/re/raw), docs/shots,
  boot.py. Gitignored: build/ deps/ assets/ instances/ work/ (RE binaries + guestlibs).
- tools/prepare_assets.py: kernel.bin = fastboot.vdi LBA1.. (bzImage, (1+setup_sects)*512 +
  syssize*16 = 7068448 B), initramfs.bin = the gzip right after it, size MBR+0x1fa
  (1350013 B, complete stream). Both byte-identical to the files we used. Root.vhd copied from
  Engine/Pie64 (our ../qemu_test copy differed: early non-snapshot boots wrote to it),
  Data_template.vhdx = Engine/Pie64/Data_orig.vhdx (BlueStacks' blank /data), manifest.json.
- p74_pristine_initrd + p74_fresh_assets: the PRISTINE BlueStacks initramfs boots to the
  home screen (initramfs_full_p49bak.bin, with its appended override cpio, is obsolete), and a
  first boot from the blank template reaches the home screen in ~20 s.
- Front-end: data_disk "" = instances/<name>/Data.vhdx created from the template; disk format
  by extension (vhdx/qcow2/vhd); adb discovery has one source (config.DEFAULT_ADB_CANDIDATES,
  HD-Adb last). The user's two instances keep their qemu_test data disks (absolute paths).
- Full from-scratch QEMU build verified (1699 steps) and the exe runs without MSYS2 on PATH.

## 10m. Phase 75: performance - native GPU display, no worker pad, quiet console

Measured with tools/fps.py (SurfaceFlinger flip counter, root via bstk/su), Rvc64_2 data:
| config | home screen | ShurikenCut (3D Unity) |
|---|---|---|
| Phase-50 2 ms worker pad (GR_WORKER_PAD=2) | 1.1 fps | 55.8 fps |
| Phase 75 (no pad, condvar waits, timeBeginPeriod 1) | 60.0 fps | 59.9 fps (vsync cap) |
1. Native display: the DLL presents into a child window ("BlueStacksApp") it creates inside
   the HWND passed to PgaServerInit - exactly HD-Player's path, GPU only. We used to keep that
   window hidden and pull 30 fps of RGBA back (PgaStartReadPixels) into the QEMU console ->
   VNC -> Python. Now gr_render makes it a borderless popup (class gr_renderHostWnd, title
   "OpenStacks display"; GR_SHOW=1 = normal top-level window), resizes the DLL child to the
   client area (the DLL scales), subclasses the child for input: mouse -> abs pointer + left
   button (bstvmsg touch handler), keys -> PS/2 scancode (qnum, 0x80|sc for E0 keys), both via
   aio_bh_schedule_oneshot on the main loop. GR_READBACK=0 skips the pixel readback (the VNC
   console then stays blank); default 1 so boot.py/VNC tools keep working.
   Front-end: openstacks/native.py finds the window by QEMU pid + class, embeds it with
   QWindow.fromWinId + createWindowContainer (letterboxed), and SetParent(NULL)s it back
   before the container dies (child windows die with their parent). Instance key
   display=native|vnc (default native -> GR_READBACK=0).
2. The Phase-50 2 ms Sleep after every gr_worker op (all channels serialised on one worker;
   2 ms = up to 15.6 ms at the default timer resolution) is gone (GR_WORKER_PAD=<ms> restores
   it); the Phase-65 completion FIFO made it unnecessary. pure_take/pure_flush wait on the sock
   condvar (pure_write/pure_read wake it) instead of Sleep(1) polls; timeBeginPeriod(1).
3. Log volume: per-op gr_render/bstpgaipc lines only with GR_VERBOSE=1 (a boot's log went from
   tens of MB to ~60 KB).
4. bstaudio shares IRQ 10 with bstpgaipc (IRQ 11: virtio-net, bstvmsg, vboxguest); its ISR
   printk(KERN_ERR "Unknown cmd = 0") for any event other than 7/13 (bstaudio.ko 0xab0), i.e.
   on every graphics IRQ (2046 lines per boot) through the trapping serial console. The kernel
   cmdline now has loglevel=3 (boot.py --console-verbose to keep everything on serial.log).
- Verified: front-end player embeds the native window (home renders, click opens the Store),
  closing the player leaves QEMU running; PostMessage'd keys arrive as KeyEvents.

## 10n. Phase 76: Unity game 13 -> 60 fps (uncached BAR2), gcal spin, clocks, IRQ split

Game: com.dino.runnergames.adventure.evolution (user's Pie64 data). Measured with tools/fps.py.
| step | fps | notes |
|---|---|---|
| Phase 75 baseline | 12.6 | BstCommandProcessor 169% + logd 54% CPU in the guest |
| gcal parked | 13.2 | spin gone; UnityMain still 100% |
| hRx compaction fix | 13.1 | |
| TSC clocksource | 13.2 | clocks were not the bottleneck |
| BAR2 64-bit prefetchable | **59.9** | UnityMain 100% -> 31% |
1. Root cause (simpleperf on UnityMain): 77% memcpy + 15% _hppFlushDataInBuf = the guest
   copying ~120 MB/s of GL data (glBufferSubData) into the HPP big-slot window. BAR2 lived at
   0xfa000000, inside the 32-bit PCI hole that SeaBIOS' MTRR (reg00 3G-4G) marks uncachable,
   so the guest's mmap was UC- -> every store uncached. bst_pgaipc BAR2 is now 64-bit
   prefetchable: the firmware puts it above 4 GiB (0xc020000000), default MTRR type WB.
   BAR1 (small slots: surfaceflinger/systemui) is still 32-bit in the hole (UC) because the
   .ko reads resource index 2 for BAR2; low traffic, fine for now.
2. gcal: BstCommandProcessor's host->guest call channel ('gcal', sid 0x6c616367) sends
   method 0 = "wait for the next host call"; bstvmsg answered at once -> guest spin
   ("gcallDecode: invalid opcode: 0" flood). bstvmsg.ko vmsgIoctlProcessRequest sleeps while
   the poll word is 1 (woken by vmsgIsr for that cid), so the device now parks it (poll=1).
3. hpp_take compacted (memmove) the receive buffer on every message (O(n^2)); now it resets
   when fully consumed and compacts only before growing (HD-Player semantics).
4. Clock: the BlueStacks kernel had no usable TSC clocksource (hpet only: every
   clock_gettime = MMIO exit). Real BlueStacks sets VBoxInternal/GIM/Provider=KVM (kvm-clock).
   We use QEMU's existing WHPX VMware mode instead: -accel whpx,hyperv=off + -cpu
   ...,+invtsc,vmware-cpuid-freq=on -> "Hypervisor detected: VMware", "TSC freq read from
   hypervisor", clocksource tsc. Defaults in boot.py and the front-end.
5. IRQs: bstaudio pinned to slot 0x0c (IRQ 11), bstpgaipc to 0x05 (IRQ 10): graphics IRQs no
   longer run the bstaudio ISR (which printk()s on every foreign IRQ).
- boot.py gained --smp (default 4), --mem, --accel, --append.

## 10o. Phase 77 (part): custom resolutions, nav buttons, host-call payload log

- The renderer framebuffer was hard-coded 1600x900 (gr_render GR_W/GR_H), so a 720x1280
  instance rendered a landscape Android squashed into a portrait frame. GR_W/GR_H now come
  from env GR_FB_W/GR_FB_H (front-end: instance resolution; boot.py --res). Verified:
  PgaServerInit(720x1280), `wm size` 720x1280 @160 dpi, portrait home layout.
- Player side bar: Back / Home / Recents = PS/2 keys via the QEMU monitor `sendkey`
  (ac_back -> KEY_BACK 158, ac_home -> KEY_HOMEPAGE 172, audionext -> KEY_NEXTSONG 163 =
  APP_SWITCH in Generic.kl). Verified Settings -> Back -> launcher, Recents, Home.
- bstvmsg logs a printable payload for rejected hcal methods: 10 = activity displayed
  (package, activity, JSON), 22 = per-app config, 62 / 7 = package-scoped (unknown).

- Rotation (spec docs/re/rotation_spec.md): the guest reports Surface.ROTATION_0..3 with hcal
  method 7 ([7][0xc][rot]; the generic bufLen slot is the rotation; reply u32 0 at out+0).
  bstvmsg -> gr_render_set_orientation(o): grApiInit table +0x40 = void(float, float, int)
  (DLL maps 0..3 to zRot 0/90/180/270, queued to its render thread); touch is inverted on the
  host like HD-Player EXE 0x1402ec260 (r1: x'=1-y, y'=x; r2: 1-x, 1-y; r3: y, 1-x); the host
  window title becomes "OpenStacks display r<o>", which the front-end NativeDisplay polls to
  letterbox at the rotated aspect (GR_SHOW windows resize themselves). Verified: the Dinosaur
  game launches -> hcal 7 rotation=1 -> upright portrait in the player. Rotate button toggles
  user_rotation 0 <-> 1 (accelerometer off).
- Player: Pop Out (side bar / Ctrl+Shift+P) moves just the Android screen into its own bare
  window sized to the screen's aspect (it follows rotation); the Screen tab shows a "bring it
  back" placeholder, closing the window docks the screen again. The native display releases the
  renderer window before each move and re-embeds after. (A first version moved the whole tab
  into a second player window; that is not what was wanted and was reverted.)
- Front-end refuses to start an instance whose ports are busy (another QEMU), and reports
  QEMU's own error if it exits within 1.5 s.

- REGRESSION fixed: hcal 24 = hcallIsAppLaunchAllowedRpc (launcher asks before starting an
  app; [24][msglen][strlen+1][pkg][u8]); the guest reads the FIRST BYTE of the out window,
  non-zero = allowed. We never answered it; byte 0 held "b" (from the GetProps text), so it
  "worked" by accident until the hcal 7 handler wrote 0 at out+0 -> every launcher launch was
  refused after the first rotation. Now answered explicitly (out+0 = 1). Lesson: hcal replies
  share one out window; unhandled calls read stale bytes. (Method ids = the order of the
  hcall*Rpc functions in libhostcall_jni: 1 GetProps ... 22 SetAppConfigDbParams,
  23 GoogleAccountListUpdated, 24 IsAppLaunchAllowed, ...)

## 10p. Phase 78: AVX in the guest (QEMU WHPX CPUID 0xD bug)

- Trigger: com.game.merge.anything SIGILL (ILL_ILLOPN) in houdini's translation cache at
  `c4 e1 f9 6e` = VEX vmovq: libhoudini emits AVX for some code, our CPU model had none.
- Earlier AVX attempts (-cpu host, EPYC-Milan) crashed the initramfs `sh` (jump to 0). Cause:
  the kernel warned in init_xstate_size - CPUID(0xD,0).EBX said 576 B while XCR0 = x87|SSE|AVX
  needs 832, so XSAVE buffers were too small and AVX state saves corrupted memory. Upstream
  WHPX (target/i386/whpx/whpx-all.c) takes the hypervisor's dynamic EBX for sub-leaves 1 and
  2 and leaves sub-leaf 0 at QEMU's model (stale XCR0). qemu/apply_to_tree.py now patches it
  to sub-leaves 0 and 1 (2 is the fixed AVX offset).
- Default -cpu (boot.py, front-end): qemu64 + ssse3/sse4.1/sse4.2/popcnt/invtsc/
  vmware-cpuid-freq + xsave/avx/avx2/fma/f16c/bmi1/bmi2/movbe. Verified on the user's Rvc64_2
  data: boots ("context size is 832 bytes"), Merge Anything runs (60 fps, no crash), Dinosaur
  59.8 fps, ShurikenCut 59.9 fps.
- The "Dinosaur crashes" report on Rvc64_2 was the low memory killer (2 GB instance, the game
  needs ~1.6 GB): Rvc64_2 is now 4096 MB in the user's instances.conf.

## 10q. Phase 79: images from BlueStacks' CDN, instances per image, Android 11 boots

- Spec: docs/re/image_download_spec.md. No metadata API: one self-extracting 7z per image at
  `https://cdn3.bluestacks.com/downloads/windows/nxt/<client version>/<per-build key>/Android/
  <Image>/<Image>.exe` (5.21.550.1031 key 5a99b4c3b70826e26cecb85b296b66c5; 301 -> ak-build mirror,
  Range ok, md5 in x-amz-meta-md5). Contents: Root.vhd, fastboot.vdi, Data.vhdx (blank template),
  Android.bstk.in, oem_<Image>.cfg. 5.21.550 offers Nougat32/64, Pie64, Rvc64.
- frontend/openstacks/images.py: download (resumable .part, md5) -> extract (7-Zip reads the
  archive behind the ELF SFX stub; note the 7z magic ALSO occurs inside the stub at 390,248, so
  never slice at the first match) -> apply_patches (patches/all + patches/<Image>/*.py, recorded
  in the manifest) -> build_assets (assets/<Image>/). tools/prepare_assets.py --list/--download.
- Downloaded Pie64: kernel/initramfs/Data template byte-identical to the install-derived ones;
  Root.vhd is BlueStacks' original 2024-09 image (the installed one was updated in place). Boots
  to home in ~30 s (p79_dl_pie64).
- Instances have an `image` key (assets/<image>/, bstandroid=<image lower>, bst.instance=<image>);
  the manager's New dialog picks the Android version and downloads it with a progress dialog.
- Rvc64 (Android 11) created through that flow boots to the BlueStacks home screen on the first
  try (ro.build.version.release=11, docs/shots/phase79_android11_rvc64.png).

- Client build 5.22.290.1031 (user-supplied HD-MultiInstanceManager.exe): key
  b3b8c6d5d7f2ef642075595e7aa5754c = the only 32-hex string in the exe (5.21's key is too);
  HEAD-verified Nougat32/64, Pie64, Rvc64, Tiramisu64 (Android 13, 815,153,759 B). Images come
  from the default build (5.21.550, matches the installed renderer DLL) unless only a newer
  build has them (Tiramisu64) or --build is given; cache names carry the build.
- Tiramisu64 (Android 13) downloaded + instance created: boots to the BlueStacks home screen
  (ro.build.version.release=13, docs/shots/phase79_android13_tiramisu64.png).

- Android 13 touch (Phase 80): Tiramisu64 ships a 5.15 kernel whose bstinput.ko dispatches
  inpOnReceive types 0 kbd, 1 IME, 3 gamepad, 4 control, **5 multi-touch** (inpMtTouchDispatch);
  type 2 (our 4.19-era 16-slot frame) is "unknown", so clicks did nothing. Type 5 =
  [u32 5][u32 count] + count x {u32 slot, u32 state, u32 x, u32 y}: ABS_MT_SLOT=slot; state 2 ->
  TRACKING_ID -1 (up), else TRACKING_ID=slot + POSITION_X/Y (0..32767, 16 slots); then
  BTN_TOUCH(active>0) + SYN. bstvmsg property touch-mt=on selects it; the launchers set it when
  the image's bzImage kernel_version (header 0x20E) is >= 5 (images.kernel_version). Verified:
  click on Store -> com.bluestacks.gamecenter AppCenterActivity. Pie64/Rvc64 are 4.19 (type 2).
- boot.py --images now resolves relative paths (QEMU runs in the run dir).

## 10r. Phase 81: image patching - debloat + Lawnchair

- `patches/_lib.py`: pure-Python gzip'd cpio (newc) ramdisk editor (`Ramdisk.load/read/write/
  save`, round trip verified) + `fetch(url, dest, sha256)` (pinned-hash download cache in
  deps/lawnchair).
- `patches/all/10_debloat_lawnchair.py`: adds /boot/ost/ost_boot.sh + /boot/ost/launcher.apk to
  the boot ramdisk and sources the script from stage2.sh just before `log_echo "Starting
  Android"`. Every boot it deletes the stripped packages from /data/downloads,
  /data/priv-downloads and any /data/app updates, then places Lawnchair in
  /data/downloads/<pkg>/ (BlueStacks' PMS installs from there). Root.vhd untouched; existing
  /data gets cleaned on the next boot too.
- Stripped: uncube launcher3, bsxlauncher, gamecenter, home, nowgg, piggy, quest, filemanager,
  gg.now accounts/ads/billing, now.gg + bluestacks billing, admob config. Kept: GMS/Play,
  Chrome, location provider, config.db, system-image BlueStacks services.
- Lawnchair per image: Pie64 = 12.1.0 alpha 4 (14 and 15 crash on Android 9 with
  Resources$NotFoundException); Rvc64/Tiramisu64 = 15.0.0 beta 3; Nougat = 1.2.0.1884
  (ch.deletescape.lawnchair). Override: env OST_LAWNCHAIR=modern|14|12|legacy.
- images.py: `cut_boot_files` runs before the patches (they see kernel.bin/initramfs.bin);
  `initramfs.orig.bin` keeps the pristine ramdisk; `repatch(image)` /
  `prepare_assets.py --repatch IMAGE|all` re-applies patches without a download (kill QEMU
  first: a running VM holds initramfs.bin open).
- Verified: Pie64, Rvc64, Tiramisu64 boot straight to Lawnchair, no crashes, stripped dirs gone.
- Nougat64 (Android 7.1.2, kernel 4.9.95) now boots too:
  - The kernel cmdline is compiled in and overrides ours (`-append` is ignored; only
    earlyprintk reaches serial).
  - No ata_piix. BlueStacks puts Root/Data on AHCI, but QEMU's ich9-ahci under WHPX hands the
    guest garbage on DMA reads (sector 0 came back without 55aa). With the VMware CPUID leaf
    (hyperv=off) it also soft-locks in the AHCI error handler (LAPIC timer storm).
  - Fix (`patches/all/05_nougat_ide.py`): the ramdisk binds the built-in ata_generic to the
    PIIX3 IDE controller via `new_id "8086 7010 ffffffff ffffffff 0 0 2"` (driver_data 2 =
    ATA_GEN_FORCE_DMA). Without it the controller runs in PIO mode, which is so slow under
    WHPX that the first-boot copy of the prebundled data stalls for minutes. With it the disks
    run at UDMA/100. Disks stay on IDE (`images.disk_args`, shared by boot.py and the
    front-end).
  - Lawnchair 1.2 is portrait-only at 1600x900/240dpi (below the 720dp tablet cutoff;
    pref_enableScreenRotation doesn't change it). The guest reports rotation 1 via hcal 7, so
    the player shows it as a portrait screen. ADB is "offline" until boot completes, then fine.
- Nougat32 (x86, kernel 4.9.31, non-PAE): same IDE patch, plus bstpgaipc `bar2-64=off`.
  A non-PAE kernel can't assign the 64-bit BAR2 above 4G ("BAR 2 not assigned", then a flood
  of "Unexpected cid -1" and no display). The launchers add the option when the bzImage
  xloadflags lack XLF_KERNEL_64 (`images.pgaipc_opts`). BAR2 is then UC in the PCI hole, so
  the HPP big-slot path is slower there. Boots to Lawnchair 1.2.

## 10s. Phase 82: file transfer (replaces BlueStacks' file manager)

- Player rail "Files" button (Ctrl+Shift+F) opens `frontend/openstacks/files.py`: a guest
  file browser over adb (listing via toybox `stat -L -c '%F|%s|%Y|%n'`). You can drag files in
  from Explorer and drag entries out (they're pulled to a temp folder first). Double-clicking
  a file downloads it to ~/Downloads and opens it. There are upload/download/new
  folder/delete buttons, Ctrl+V pastes files copied in Explorer, and a quick-places menu.
  adb work runs in order on one worker thread.
- Dropping files anywhere on the player window installs APKs (several dropped together are
  installed as base + splits) and copies everything else to /sdcard/Download, followed by a
  MediaStore scan broadcast.
- adb.py: push / pull / listdir / mkdir / remove / media_scan. Verified on Pie64: a nested
  folder with spaces round-trips byte-identical.
- Not done: a true shared folder (the image ships vboxsf.ko and our vmmdev already answers
  SHFL_FN_QUERY_FEATURES; a full VBoxSharedFolders HGCM service would allow a live mount).

## 10t. Phase 83: one-click Magisk root (Kitsune, "system mode" from the ramdisk)

- Kitsune's own system-mode install (app res/raw/manager.sh `direct_install_system`) copies
  magisk32/64, magiskpolicy, magiskinit and stub.apk to /system/etc/init/magisk and adds an
  .rc: `magiskpolicy --live --magisk`, `magiskNN --auto-selinux --setup-sbin <dir> /sbin`,
  then `/sbin/magisk --post-fs-data / --service / --boot-complete / --zygote-restart`. Our
  Root.vhd is a shared snapshot, so `patches/all/20_magisk.py` does the same from stage2 on
  every boot, but only when the instance's /data has `/data/adb/.ost_magisk`. It copies
  /data/adb/magisk/* to rootfs /ost_magisk, writes /init.ost_magisk.rc and imports it once:
  - Android <= 9 runs rootfs /init.rc, so the import goes there.
  - Android 10+ runs /system/etc/init/hw/init.rc, so the import goes into the first rootfs
    file that one imports (/init.environ.rc).
- SELinux is disabled on Pie/Rvc/Tiramisu, so the hook writes `exec -` with no seclabel;
  Nougat has SELinux and gets u:r:su:s0. The hook also binds a copy of /system/xbin without
  BlueStacks' su over /system/xbin, because otherwise Magisk reports "Abnormal State";
  xbin/bstk/su stays for BlueStacks' own use.
- Host (`frontend/openstacks/magisk.py`, player rail "Root" button):
  - Install: pushes the guest-ABI binaries plus scripts into /data/adb/magisk (via
    BlueStacks' su) and installs the app. It also writes /data/adb/service.d/ost_adb_root.sh,
    which re-grants uid 2000 every boot. Magisk's db read fails early in boot here
    ("sqlite3_exec: disk I/O error"); the shell's first su then times out and the manager
    stores DENY forever.
  - Then it sets instance `magisk=true`, which makes the props say `bst.enable_root_access=0`
    so BlueStacks' su gives nobody silent root, restarts, and checks `magisk -v` plus adb
    `su`. The same button removes Magisk (flag, bin dir, db, modules, app, then a restart).
- Android 13's BlueStacks su (40 KB, a signed whitelist in /data/downloads/.swl) asks the
  host "isDeveloperMode" with hcal 68 (no payload). We never answered it (stale 0), so su
  silently refused. bst_vmsg now answers 1/0 from the instance's bst.enable_root_access.
- APK: the original Kitsune repo has no releases any more, so it is downloaded from the
  AndnixSH mirror (github.com/AndnixSH/KitsuneMagisk, tag "backup",
  Kitsune.Magisk.release.v27.2-kitsune-4.apk). It is pinned by SHA-256 818cfa02... (GitHub's
  asset digest, identical to the build tested here) and cached in dev/deps/magisk/.
- Verified on all five images (Nougat32 uses magisk32; Pie64, Rvc64 and Tiramisu64 through
  the player code): Magisk v27.2-kitsune-4 runs, the app shows no warnings, adb `su` is root,
  and an app's su request gets Magisk's Superuser prompt. Removal on Rvc64 brought BlueStacks'
  su back and removed the app.
- boot.py `--persist` now copies the data template into the run dir (it used to write
  assets/<Image>/Data_template.vhdx in place); `--reuse` reboots the same run.

## 10u. Wallpaper

- BlueStacks' wallpaper is the framework default (`/data/system/users/0` only holds
  wallpaper_info.xml), so `patches/all/15_wallpaper.py` writes Android's per-user files
  (`wallpaper_orig`, `wallpaper`, info xml) from stage2 when no wallpaper is set, or when the
  current one is a previous OpenStacks one (md5 in `.ost_wallpaper`). A wallpaper the user
  picked is never overwritten. Nougat gets SELinux labels via toybox chcon before init, which
  works.
- Sizing differs by version:
  - **Android 7/9:** Launcher3 (Lawnchair) requests 2M x M (M = longer side; 3200x1600 at
    1600x900), and ImageWallpaper draws the stored `wallpaper` file 1:1 once it's larger than
    the screen. Android's boot-time crop generation produced a 2x1 px JPEG here. So 2:1
    images per M (1280/1600/1920) are shipped and the closest is chosen from BST_FB_*; that
    works in both orientations.
  - **Android 10+:** scales the wallpaper to the screen, so a 16:9 and a 9:16 image are
    shipped and picked by orientation.
- Images: `brand/openstacks_wallpaper.py --android` (the brand wallpaper generator; dithered
  PNG). JPEG brought the gradient banding back, so the files stay PNG and the boot script
  deletes them from the RAM-resident ramdisk once used.

## 10v. Drag & drop onto the native screen; proportional pop-out

- The Android screen is QEMU's window embedded into the player, so Qt's drop handling never
  saw drags over it. `WS_EX_ACCEPTFILES` alone was not enough: OLE ignored it across the
  embedding.
- gr_render.c now registers an OLE `IDropTarget` (ole32/shell32 loaded at runtime) on its
  host window, on the UI thread that owns it and pumps its messages. It accepts `CF_HDROP`
  with the copy effect and sends the paths to the embedding front-end window as
  `WM_COPYDATA` (dwData 'OSTD', UTF-16, '\n'-separated, wParam = host HWND).
  `PlayerWindow`/`ScreenWindow.nativeEvent` route them to `PlayerPane.drop_files`: APKs are
  installed, everything else goes to Download. Confirmed with a real Explorer drag.
- The popped-out screen keeps the guest's aspect while it's resized (`WM_SIZING`, edge-aware,
  capped at the monitor's work area, height-driven when capped). Maximized, it letterboxes in
  the window colour.

## 10w. Game compatibility: GPU buffer read-back (GLMBRH), RAM, broken mods

User-reported problem games (2026-11-25):
- **io.heseri.car (Ride Evolution / Car Evolve, Unity 6000.3, GLES 3.1): no ground, the car
  falls out of the map.** EnvKit.GPUTerrainMeshSystem builds the terrain mesh + MeshCollider
  with a compute shader and reads the SSBO back (glMapBufferRange READ); PhysX logged
  "cleaning the mesh failed". Host trace (temporary gfxstream instrumentation) showed the
  compute output was correct on the host but the guest never asked for it: BlueStacks'
  libGLESv2_enc `GL2Encoder::s_glMapBufferRange` calls `CheckMapBufferRangeHostNeed()` =
  `BstFilterAppsManager::isGlMapBufferRangeHost(pkg)` (libbinder -> the "bstfilterapps"
  service, com.bluestacks.server.BstFilterAppsService, rule key `GLMBRH` in
  /data/downloads/.config.db; ~40 packages set it). When false the map returns the guest's
  shadow copy (zeros) without a host call. The encoder's own dirty tracking
  (`postDispatchCompute` -> `setBufferHostMapDirty`, `shouldSkipHostMapBuffer`) exists but this
  path does not use it. Same in BlueStacks' own GL mode (the user's workaround there was
  Vulkan). Fix: `patches/all/25_gl_map_host.py` installs /data/downloads/.config_user.db with a
  `"pkgname": "*"` rule GLMBRH=true (the service re-reads it live; `*` matches every package;
  logcat "check GLMBRH with pkg[...] with res[1]"). Verified on Pie64, Rvc64 (gfxstream) and
  Tiramisu64 (BlueStacks DLL): ground + road render, the car drives. Write maps without
  INVALIDATE now also fetch the old contents (upstream goldfish behaviour); a handful of NFS
  packages are hard-coded in the encoder to skip that (byte 0xf95).
- Images re-patch themselves: `images.patch_fingerprint` (patch scripts + helpers + assets)
  is stored in the manifest; `QemuEngine.start` -> `images.ensure_patched` re-runs the ramdisk
  patches when it differs (fails soft when another QEMU still maps initramfs.bin).
- **com.NewFolderGames.IAmMonkey (2.26 GB APK, minSdk 30): "VM freezes while loading" on
  Android 11** = memory: the game holds ~3.3 GB RSS at the menu (two fully touched 1 GB
  anonymous regions) and peaks ~3.9 GB; in a 4 GB instance lmkd kills everything else while
  the guest thrashes for a minute, then kills the game. With 8 GB it loads and plays
  (MemAvailable ~4.4 GB). On Pie64 it "won't install": INSTALL_FAILED_OLDER_SDK (needs Android
  11); adb's streamed install hides that message (`adb install --no-streaming` shows it).
- **com.higame.draw.car ("PreModdedRescueCar signed.apk") crashes after ~10 s**: Kotlin
  reflection in the InMobi ads SDK throws "Built-in class kotlin.Any is not found"; the
  re-signed APK has no `kotlin/*.kotlin_builtins` resources (the mod tooling dropped them).
  An APK problem, not ours; BlueStacks probably never reached that InMobi path.

## 10x. Phase 84: HPP app patching - Brawl Stars etc. run (the "app hotfix" system)

- Some games (com.supercell.brawlstars, com.axlebolt.standoff2, ...) self-kill at startup
  with a deliberate SIGILL / fault addr 0xdead0000 (the game's own integrity check) unless
  BlueStacks hooks them. Full RE in docs/re/hotfix_hpp_spec.md (2026-11-28; note the GL
  "HPP transport", docs/re/hpp_spec.md, is an unrelated feature that shares the name).
- The mechanism: BlueStacks patches the ART apex in every image (libnativebridge.so /
  libnativeloader.so): at app-process init they call libbinder's `bstIsHotFixApp(pkg)` /
  `bstIsHotFixAppByUid(uid)` (binder txn 84 to the `bstfilterapps` service, rules from
  /data/downloads/.config.db + .config_user.db, key `"hotfix": "true"`, 225 packages) and
  dlopen `/data/downloads/.hpp/libhpp64.so` into the app. That lib hooks libart/libhoudini/
  dlopen, spoofs /proc files, and drops a per-app AArch64 `code_cache/libarmhk.so` plus
  `.hptc_kache_cell.<pkg>` before the game's protected lib loads - the integrity check
  passes. No wrap.* property, no LD_PRELOAD, not a zygote preload (verified live).
- The download (which we previously lacked) is `com.bluestacks.home`'s AppHotFix:
  `GET cloud.bluestacks.com/app_player/get_patch_so_file?oem=nxt&player_version=...&android_image=...`
  -> `{"so_version","so_file_cdn_url"}` -> plain zip (77 KB) -> /data/downloads/.hpp/ with
  chown system:system + chmod 755; hourly + on boot/package install; no auth needed
  (verified; Rvc64@5.21.550 -> v2.0.185, byte-identical to what real BlueStacks runs).
- Implementation: `patches/all/30_hpp_hotfix.py` (+ patches/assets/hpp_hotfix_rules.json,
  the 225 hotfix rules from BlueStacks' own .config.db) - fetches the per-image lib at
  patch time (deps/hpp/<Image>/<version>.zip, env OST_HPP_PIN / OST_HPP_OFFLINE /
  OST_HPP_PLAYER_VERSION), ships it in the boot ramdisk, installs it every boot to
  /data/downloads/.hpp/ (stage2 hook, like 25), merges the hotfix rules into
  /data/downloads/.config_user.db (same file 25 writes, `*` wildcard kept last).
  No new guest services: the loader/rule service are stock image components.
- Verified live on the front-end Android11 instance (Rvc64 image, user's game data):
  lib installed exactly like BlueStacks' own, hook loaded into the game, libarmhk.so +
  kache written at launch, Brawl Stars runs and plays (user-confirmed), no 0xdead0000.
  The instance's own Data.vhdx is persistent, so progress carried over.

## 10y. Aim-mode camera spin (Pan re-centre) and raw mouse input

- Symptom: in aim mode, big mouse moves (mostly vertical) spun the camera in games that steer
  it from the touch position (Fall Buddies).
- Host side (fixed earlier): while the pointer is locked, gr_render.c takes relative deltas
  from RAWINPUT (WM_INPUT) instead of `GetCursorPos - centre`, which clamped at the window edge.
- Cause of the spin: when Pan's finger leaves the view it re-centres (lift, re-press at the
  start point). The engine sent `u <id>` and `t <id>` before one `s`, and QEMU keeps one down
  flag per slot, so the guest saw the finger jump back without lifting: a fast reverse swipe.
- HD-Player flushes the touch frame after every lift and press (Pan move 0x140310450, start
  0x1403117a0, stop 0x140311dc0 -> flush 0x1402ec550; docs/re/kmm_controls.md 3.2). The
  engine now ends a frame after each `touch_down` / `touch_up` too. Pan Tweaks 0x80
  (anti-stuck, in Fall Buddies' keymap) is implemented as well. Confirmed in Fall Buddies.

## 10z. BlueStacks GLES opcodes 2478-2523 (Minecraft black screen, #26)

BlueStacks' guest `libGLESv2_enc.so` matches our gfxstream opcode numbering up to 2476, then
diverges: 2477 glCopyImageSubDataEXT, 2478 glGetUCTList, 2479/2480 glCompressedTex(Sub)Image2DCache,
2488 glGetProgramStateInfoCustom, 2490-2495 *BaseVertex draws, 2497 glBlendBarrier, 2498-2501
object labels, 2503-2509 indexed enable/blend, 2510-2523 GLES 3.2 calls. The encoders for these are
hand-written (no checksum; stream vtable +0x50 alloc, +0x60 readback, +0x70 flush). An opcode the
decoder switch does not know hits `default: return`, which stops that stream for good: the guest
thread then sits in `bstpgaipc_wait_host` (D state) on its next reply. Minecraft 1.26 sends
glObjectLabel (2498) at startup, so its render thread hung on a black screen.
gfxstream-patches/0011 consumes the whole range: indexed enable/blend forwarded to the *iEXT
entry points, I-variant tex/sampler parameters to the integer ones, replies of the exact size the
guest reads for the getters (label getters and glGetUCTList answered with zeros), the rest dropped
and logged once ("gles2: BlueStacks opcode N ... consumed"). Dropped draws (BaseVertex,
Compressed*Cache) would show as missing geometry/textures; not seen yet.

## 10aa. Microphone (bstaudio capture, #15 step 1)

Capture used to deliver silence (10g). It now records from the host microphone through QEMU's
audio layer, off by default.

**Device (`bst_audio.c`).** Op 0xa (capture config) only stores rate/bits/channels/ring/period.
Op 0xb (start) opens an input voice (`audio_be_open_in`, same `audsettings` as the config) when
the `mic` property is on and an audiodev exists; op 0xc (stop) and a new 0xa close it. The
backend's read callback copies into the capture ring (+0x1000) at `n*period + in_period`
(wrapping, like the playback side) and on each full period runs the same `period_done` as
playback: counter +0x800, event 13, next event only after the BAR0+0x08 ack. Playback and
capture share one event/ack queue, so they cannot break each other. QEMU's mixeng sits between
the backend and the voice and resamples/converts, so the guest's 48000 Hz / 2 ch / S16 request
works whatever the host device runs at. Fallbacks, each logged: no audiodev, `mic` off or an
open failure start the old real-time silence timer. Period 4096 B at 192000 B/s is 21.3 ms,
the ring 16384 B is 4 periods; every test below recorded the expected byte count in real time
(no gaps).

**QOM properties** on `/machine/peripheral/bstaudio0`: `mic` (bool, default off; `-device
bstaudio,...,mic=on|off`, and settable at run time with `qom-set`: it opens/closes the host
input even in the middle of a recording, the guest keeps getting periods, silent while off) and
`capture-active` (read-only: the guest is recording and the host input is open). The player
polls it with `qom-get` over the monitor port every 1.5 s while the instance runs (whatever the
setting says, so a device that disagrees with it is noticed). Log lines: `microphone enabled|disabled`, `capture start (mic on|off)`,
`capture: host input OPENED <rate> Hz ...`, `capture: host input CLOSED`, `capture stop`,
`capture: silence (microphone disabled|no audiodev)`.

**Audiodev.** Windows keeps `-audiodev dsound,id=snd0`; the input side is on by default (this
build has `none dbus dsound wav`, no wasapi). Linux keeps `pa` (PipeWire through
pipewire-pulse); QEMU's paaudio connects the record stream (uncorked, no
PA_STREAM_START_CORKED) inside `audio_be_open_in`, which bstaudio only calls at capture start,
so the host's "recording" indicator follows the guest's recording. The Linux path is built
(argv differs only by `mic=`) but **not live-tested**. The backend is probed at every launch
(`probe_audio_driver`, a PulseAudio server can come and go) and remembered per instance
(`audio_driver_for`). `start()` also writes the driver to `<name>.audiodrv` next to the pidfile, so
a front-end that adopts a running instance (or another process) reads how it was really started
instead of probing now; an instance from before that record existed falls back to a probe. With no
server the audiodev is `none`: the front-end then treats the setting as off for that instance
(`mic_effective`: argv `mic=off`, no qom-set to on, no mismatch re-send, no red dot, the rail
button shows the off icon and a click only says there is no sound server); selftest checks it,
including a relaunch once the server is back.

**dsound without a recording device.** dsound's `realize()` created DirectSoundCapture
unconditionally and failed the whole audiodev on error, so a PC with no recording device (or
microphone access denied for desktop apps) could not start any instance, even with the setting
off. `qemu/apply_to_tree.py` now patches `audio/dsoundaudio.c` (`bst-patch: capture optional`):
a capture failure only logs a warning and leaves `dsound_capture` NULL; `dsound_init_in` already
returns -1 for that, `audio_be_open_in` fails, and bstaudio logs `host input open FAILED,
silence` and delivers silence. Playback is unaffected. Verified: the patched build runs and
records normally with a microphone. **Not verified:** the failure path itself (there is no way
here to remove the recording device or revoke access without changing host settings); it is
reasoned from `dsoundaudio.c`.

**Watchdog.** While the input is open the capture timer ticks once per period and the read
callback counts the bytes it delivers. A tick with no bytes (and the guest not backlogged)
counts as idle; after 5 idle ticks (25 before the first data after an open, dsound starts
slowly) the input is STALLED: every tick completes the current period with zeros, paced from
an epoch at the period rate (the first fill is on the stall tick, no gap), so the guest's
recording keeps moving in real time instead of blocking in ALSA. The stall ends (`delivering
again`) only once a whole period's worth of bytes has come from the callback within two ticks, and
a tick with less than a quarter period counts as idle for stall entry, so a trickle is neither
data nor recovery; real data and zeros are not interleaved after that. While stalled the input
is reopened every 5 s without ending the stall; if the reopen (or the very first open) fails, the
silence path keeps trying while the mic is on and the capture runs, 5 s, 10 s ... backing off to
60 s apart. Each attempt makes QEMU's audio core log a "Could not create a backend for voice
'bstaudio-cap'" line (the qemu log is never rotated, hence the backoff); bstaudio itself logs the
failure once per episode. Whether a retry can succeed depends on the backend: PulseAudio opens a
new stream each time, so a replugged source can come back mid-recording (not verified here); on
dsound, if QEMU started with no recording device or microphone access denied, the capture object
(created once at backend start) does not exist, so retries cannot succeed until QEMU is
restarted (not verified either; reasoned from `dsoundaudio.c`). A capture bumps
`capture-sessions` once however many reopens it needs; STALLED is logged once per episode. The
read callback stops pulling when `buffer/period - 1` periods are waiting for the guest (the
rest stays in QEMU's buffer, no wrap-around over unread periods). Test hook: `qom-set
.../bstaudio0 x-mic-drop on|off` makes the read callback ignore the input. Evidence
(`r5_dead.*`, `r5_dead_log.txt`): a 14 s `AudioRecord` with the input dropped for 7 s returned
13.2 s of audio (the shortfall is recorder start-up, the same as in plain recordings), exactly
0.0 RMS while dropped and clean real signal as soon as it was restored; the log has STALLED
once, one retry (REOPENED), then `delivering again`.

**Reset.** A device reset stops both streams, closes the input and clears the counters
(`capture-active` false).

**Short captures.** `capture-sessions` (read-only uint32) counts captures that opened the host input (retries within a capture are not counted); the player shows
the red dot for at least 2 s after the counter moves, so a capture shorter than the 1.5 s poll
is still visible (a 1 s `AudioRecord` shows ~3 s of dot; Android opens the input twice).

**Front-end.** Instance field `microphone` (bool, default false), a "Microphone" checkbox in the
instance settings, a rail button in the player (slashed mic = off, mic = on, mic with a red dot =
the device reports a capture; a click toggles the setting) and a `● mic` suffix on the tab.
Applying the setting goes through `QemuEngine.set_microphone`: one serialized worker per
instance (the monitor takes one client), latest request wins (the worker unregisters itself
under the lock when it has nothing left, so a request is never lost), retried while the monitor
is not up yet, verified by reading `mic` back. The manager's settings dialog calls it for a running
instance whether or not a player window is open, and validates a copy of the instance first
(a rejected dialog changes nothing). The player pane polls `mic`, `capture-active` and
`capture-sessions` over one monitor connection every 1.5 s whenever the instance runs (not only
when the setting is on), re-sends the setting if the device disagrees (ignoring a poll that started before the latest
set request), re-sends it when the QEMU pid changes (and restarts the `capture-sessions`
baseline, only increases show the dot), drives the dot from the device alone, and stops its timer in `shutdown()`.
`selftest` checks the argv for mic on/off and the qom-get parser (`hmp_value`).

**Evidence** (dev box, host mic about a foot from the speakers, `work/evidence/mic/`; recorder:
`tools/mic_probe`, real `AudioRecord`):
- Android 13: a host 1 kHz tone was recorded as dominant 1000 Hz, RMS about 6700 against a 0.4
  RMS silent baseline. Windows TTS "What is the weather like in Paris today": speech RMS about
  1400 vs the same baseline. Google app voice search (existing sign-in, mic button in the
  search bar) recognised "What is the weather like in Paris today?".
- Android 9: tone dominant 1000 Hz (RMS about 1500-2000 on the tone), speech RMS about 100-130
  on the words. Its capture gain is lower than Android 13's (guest mixer).
- Setting off: recording while sound played gave exactly 0.0 RMS (digital silence, not the
  noise floor) and the log has no `OPENED`; `qom-set mic on` in the middle of a recording turned
  silence into the noise floor and the log shows OPENED at that point.
- Indicator: tab `Android13 ● mic` and the red-dot icon while recording, gone afterwards.

**Gotchas.** `AudioRecord` from `app_process` on Android 9 segfaults in `native_setup` (null op
package name) unless an Application context is faked (`REC_CTX=1`), and its shell uid lacks
RECORD_AUDIO (use `su`). Android 13's `VOICE_COMMAND`/`WEB_SEARCH` intents go to Google's
hands-free activity, which refuses without a headset; use the mic button in the Google app's
search bar. Keep test sounds quiet and low-pitched; speech is better than a 1 kHz tone.

**Not done.** Linux `pa` capture untested; Gemini voice input untested (no Gemini app on
the images; Google app voice search is what was tested); no host input device choice, no input
volume property; Windows' own microphone privacy setting for desktop apps still applies (a
denied app gets silence from dsound or, with the patch, a failed open and silence from us).

## 10ab. Shared folder (vboxsf / VBoxSharedFolders) and Import/Export (#15 step 3)

Spec: `docs/re/storage_spec.md` (guest side, wire formats, decisions; "[built]" marks what was
implemented and where it differs from the plan).

**What the image does.** Every image loads VirtualBox 6.1.36's `vboxsf.ko`; vold sets
`bst.config.mountsf=1`, init runs `/system/bin/mountsf`, which mounts each name listed in
`bst.shared_folders` at `/mnt/windows/<name>` with `mountvsf` (uid system, gid sdcard_rw,
0777) and drops a `.nomedia`. Until now vmmdev answered the service with stubs, so every
mount failed (`vboxsf: could not stat root of share: -2`).

**Device.** `vmmdev.c` reports host version 6.1.36r152435 with features 0xF (page lists,
embedded buffers, contiguous page lists, no-bounce lists) and serves HGCM through one buffer
accessor: the request is snapshotted into host memory and parsed from there; embedded data,
page-list descriptors and page counts are bounds-checked against the request; buffers are
capped at 16 MiB; only guest RAM is ever read or written (`address_space_translate` + RAM
check per page). Guest properties moved onto the accessor in the same change: with feature
bit 0 the boot-time ENUM arrives as page lists (`parm[0] pagelist cb=34`) and is answered as
before. Clients live in a table (64), are freed on disconnect and on device reset.
`vmmdev_shfl.c.inc` is the service, `vmmdev_shfl_host.c.inc` the host file layer (plain C,
Windows and POSIX). Shares are device properties `sfN-name/sfN-path/sfN-ro` (4 slots, the
front-end uses slot 0). Functions: QUERY_FEATURES (1 = WRITE_UPDATES_OFFSET, last function 24),
SET_UTF8, SET_SYMLINKS, MAP/UNMAP (UNMAP of the last mapping closes that root's host handles,
so a removable drive is not kept busy), CREATE (lookup, open, create, mkdir, VBox's
result-code semantics), CLOSE, READ, WRITE (append writes at EOF, new offset returned), LIST,
INFORMATION (get file / volume, set times, set size), REMOVE, RENAME (replace or not), FLUSH,
SET_FILE_SIZE; SYMLINK answers WRITE_PROTECT (guest: EPERM), READLINK NOT_SUPPORTED, the rest
NOT_IMPLEMENTED. QOM `vmmdev0.shfl-stats` reports calls, errors, bytes and the slowest
READ/WRITE.

**Confinement.** Guest paths are validated (UTF-8, no NUL, no `..`, <= 4095 bytes, components
<= 255, on Windows also no `\ : * ? " < > |`, control characters, trailing dot/space, device
names). Windows: the parent is opened by path, its `GetFinalPathNameByHandleW` must be under
the root's final path, and that handle is kept open without FILE_SHARE_DELETE (nobody can
rename or replace it meanwhile); every operation is then relative to it (`NtCreateFile` with
`RootDirectory` and the bare name, `FILE_OPEN_REPARSE_POINT`; rename via
`NtSetInformationFile` with a `RootDirectory`-relative name; delete through the opened handle)
and the final path of every opened object is checked again (see "Review fixes"). Linux: the
parent is walked with
`O_PATH|O_NOFOLLOW` (any symlink in the path refused), the last component via `*at()` with
NOFOLLOW; FIFOs/devices are never opened. Host links are listed as symlinks but can't be
followed. Read-only shares refuse every modifying call (VERR_WRITE_PROTECT: EROFS).

**No BQL stall.** Calls complete synchronously in the port write (phase 1), but the I/O port
is `memory_region_enable_lockless_io` with a device mutex: WHPX/KVM handle port exits without
the BQL, so a slow host operation blocks only the issuing vCPU. Found with the USB stick, whose
4 KiB writes sometimes take 1.4 s: with the BQL held, QEMU's main loop (display, audio, network,
monitor) froze up to 1422 ms during a 1 GiB copy; lockless, monitor round trips stayed <= 2 ms
during the same copy.

**Front-end.** Instance keys `shared_folder` (default "" = off) and `shared_folder_ro`. The
engine attaches the folder only if it exists at launch (else a warning "not found (drive
unplugged?)"), doubles commas for QEMU, and overrides `bst.shared_folders` to `BstSharedFolder`
or empty, so mountsf no longer tries Documents/Pictures/InputMapper. Settings dialog row
"Shared folder" (Browse, Off, Read-only, the Android path); takes effect at the next start.
`transfer.py` moves files through the share with adb as the fallback: Import (new rail button,
Ctrl+Shift+I, and files dropped on the player) copies files (never hard links, see below) into
`<share>/Bst-<ms>-<rand>/<n>/`, the guest copies each item to Pictures/OpenStacks,
Movies/OpenStacks, Music or Download under a free name ("x (1).jpg", as Android does), then a
batched media scan with percent-encoded `file://` URIs; the staging folder is checked from the
guest first (a share changed while running, or missing, falls back to adb), removed
afterwards (read-only copies included), and staging folders older than an hour are swept.
Export (Files window "Download...") copies each item in the guest into its own slot of the
share and moves it on the host into a name reserved atomically (`O_EXCL` create / `mkdir`),
so nothing is overwritten (`name (2).ext`, folders `v1.2 (2)`); a read-only share, and any
single item that fails through the share, goes over adb into a temporary folder and through
the same placement. Items are handled one by one (no re-run of finished items), the summary
lists failures. The Files window's upload works the same way and lists "Shared folder" in Go
to.

**Review fixes (second commit).** Two independent reviews of the first commit:
- *Windows junction-swap race (fixed).* The parent was checked, its handle closed, and the
  target reopened by path string, so another actor (a second instance on the same folder, a
  host program) renaming a checked directory away and putting a junction in its place between
  the two steps could make a read/write land outside the share (the reviewers' PoC did). Now
  everything is relative to the held, verified parent handle (above). `shfl_host_test.c`
  repeats their deterministic swap (`race3`: the swap is refused, the open finds only the real
  directory) and runs a live flipper thread against open/create/remove/rename (`SHFL_RACE_SECONDS`,
  5 s by default); their `race2` PoC ran 824 037 iterations with 0 escapes
  (`review_race2_after.txt`). Linux was already handle-relative (`*at()` from walked fds).
- *Limits.* 1024 open handles per client and 1536 in all, at most 8 shared-folder clients;
  Windows directory batches are 8 KiB and freed when a listing ends, Linux releases the `DIR`
  then (`F_DUPFD_CLOEXEC` for its fd).
- *Request bounds.* Each request type has a minimum size before any field is touched (the
  HGCM completion writes +0x18..+0x1f, disconnect reads +0x20, ACK writes +0x18). LinAddr
  (guest-virtual) parameters are refused instead of read through `cpu_memory_rw_debug`, which
  could reach MMIO; with host features 0xF vboxguest sends page lists for kernel and user buffers
  alike (the boot-time guest-property call and the raw-HGCM probe both still work, and no
  "LinAddr ... refused" line appears). Zero-size page-list/embedded parameters are accepted
  with any offset (VBox's guest library sends offset 0). Guest strings in log lines (property
  names, share names, paths) are escaped (`\xNN` for control characters and backslashes), so a
  guest cannot forge a `[bstvmsg] notification` line for notify.py.
- *Windows remove on FAT* puts the read-only attribute back if the delete still fails.
- *Imports were hard links* into a share the guest can write (0777): a guest app could change
  the user's original. Now always a copy; live check: the guest overwrote the staged copy, the
  original's sha256 stayed the same (`review_transfer.txt`).
- *Export*: equal basenames from different folders overwrote each other in the staging folder;
  an empty basename (`/`) moved the staging folder itself; a failure part-way re-ran everything
  over adb; "never overwrite" was check-then-move and `adb pull -a` replaced host files. All
  per item now, reserved names, `/` refused.
- *Engine*: the share is decided once (`share_to_attach`), so `bst.shared_folders` can no longer
  name a share the device did not get (e.g. a QEMU without `sf0-path`); a failed `-device
  vbox-vmmdev,help` is not cached; a bare `D:` or a relative path is refused (the dialog says
  so) and paths are normalised.
- *Known (phase 2):* a host operation that hangs (a dead network share, a stuck USB device)
  blocks the issuing vCPU; QEMU's `pause_all_vcpus` (reset, `stop`, `quit`, snapshots) waits for
  it. Only an asynchronous HGCM completion would avoid that (BACKLOG).
- Evidence: `review_race2_after.txt`, `review_live_roundtrip.txt`, `review_probe.txt`,
  `review_transfer.txt` (read-only source imported with no `Bst-*` left, `a#b%c.jpg` in
  MediaStore on Android 9 and 13, same-name imports kept as `(1)`, duplicate basenames both
  exported, an existing host `dup.txt` kept on the share and adb paths, `/` refused),
  `review_selftest.txt`, `review_c_test_*.txt`.

**Second review (third commit).** The device code was found sound; fixed:
- *Export trusted guest file names* on the host: `posixpath.basename()` of a guest path was
  joined onto host folders, and Windows honours `\`, `..`, drive letters and UNC there, so a
  guest file named `..\..\..\..\Documents` made Export move the user's Documents folder
  into Downloads (reviewers' PoC with a fake adb; a root guest can also print the share route's
  completion marker itself, and a UNC name made Windows contact a remote server). Now
  `transfer.host_name_ok()` refuses such names before any host path is built (no separators,
  `.`/`..`, control characters; on Windows hosts also `: * ? " < > |`, trailing dot/space,
  device names, as `shfl_win_name_ok` does the other way), and an item is only placed when the
  resolved source is a direct, non-link entry of its own staging slot or temporary folder.
  The Files window's drag-out applies the same check. selftest `export refuses hostile guest
  names` runs the PoC on the adb route and on the share route with a hostile marker:
  Documents intact, nothing exported, nothing left in the share; the reviewers' own
  `poc_export2.py` now prints "name not usable on this computer" (`review2_poc_export.txt`).
- *Sweep could delete user folders*: it matched any `Bst-<digits>`, so a user's `Bst-2024`
  (or BlueStacks' own `Bst-<ms>`) older than an hour was removed. Now only
  `Bst-<13 digits>-<8 hex>` folders containing our `.openstacks-staging` marker, judged by the
  marker's mtime, which every step refreshes (a folder another front-end is still using is
  kept).
- *Cleanup chmod*: the retry added full permissions to the parent, possibly the share root,
  and followed links; now it only adds the owner's write bit, inside the tree, never through
  a link.
- *Device*: a new file/folder's retained handle no longer has DELETE (it blocked host
  renames and operations inside a held folder; the rare undo opens its own handle); CREATE
  checks the handle limit before creating or truncating anything; the root-prefix comparison
  is exact (both sides come from `GetFinalPathNameByHandleW`; a case-insensitive match could
  accept a sibling in a case-sensitive directory).
- `shfl_host_test` on the exFAT stick (`D:\shfl_test`): 70 passed, 4 skipped (links and races
  need reparse points, which exFAT lacks), so the FAT/exFAT delete/rename fallbacks pass
  (`review2_c_test_windows_exfat_D.txt`).

**gcall 0x3f5/0x3f6.** BlueStacks' Import/Export goes to `com.bluestacks.filemanager` (Media
Manager), which is not in our images (Android 13 has only BstCommandProcessor and
bluestacks.settings), so these gcalls would reach nothing. Not implemented; the front-end does
the guest step over adb instead.

**USB (step 3.3, record only).** No image kernel has USB core, a host controller driver or
usb-storage (Nougat 4.9.95, Pie/Rvc 4.19.195, Tiramisu 5.15.119; no `/sys/bus/usb` on Android
13); the modules are `modversions`-checked, so building usbcore/xhci/usb-storage needs
BlueStacks' exact kernel config. USB passthrough is not viable; vold's fstab would auto-mount
`usb*` and `sr*` devices if they existed (an emulated CD-ROM on Pie/Rvc/Tiramisu is untested).
Table in the spec, section 6.

**Evidence** (`work/evidence/storage/`):
- Mounts: `a13_mount.txt` (Android 13, share = `D:\`, the exFAT USB stick: `BstSharedFolder
  -> 1`, `g_fHostFeatures=0xf g_fSfFeatures=0x1 g_uSfLastFunction=24`), `pie_mount.txt`
  (Android 9, NTFS folder), `nougat.txt` (Android 7.1.2: mounts; SELinux is *Permissive* on our
  boot, files are `unlabeled`, shell and root read/write, no AVC denials).
- Round trips with sha256: `a13_functional.txt`, `pie_functional.txt` (unicode names incl.
  CJK/emoji/Greek, trees, both directions, rename/delete/mkdir from both sides, append,
  truncate, `touch -d`, statfs).
- 1 GiB: Android 13 / USB stick: guest reads 4 KiB-per-call (toybox) at ~390 MB/s warm, `dd`
  8 MiB calls 4.2 GB/s warm and 109 MB/s cold (slowest READ 79 ms); guest writes 11 MB/s with
  4 KiB calls, 40 MB/s with `dd bs=8M` (the stick's limit) (`a13_big_*.txt`). Android 9 / SSD:
  guest to host 1 GiB in 3.0 s, host to guest `cp` into /sdcard 18.3 s (sdcardfs), `dd` 4.9 GB/s
  warm (`pie_big.txt`). All checksums match.
- Read-only: `pie_readonly.txt` (12 write paths all EROFS/EPERM, host files unchanged).
- Escapes: `pie_probe.txt` - `qemu/tests/shfl_probe.c`, a static guest program sending raw
  HGCM requests through `/dev/vboxguest` as root: `..` in every position, drive letters,
  backslashes, UNC, ADS, device names, bad UTF-8, embedded NUL, malformed SHFLSTRINGs all
  VERR_INVALID_NAME/INVALID_PARAMETER; lookup/open/opendir/create/rename/remove through a
  junction and a file symlink pointing outside all VERR_ACCESS_DENIED (the links themselves
  stat as symlinks); `/Windows/win.ini`, `/etc/passwd` resolve inside the share (not found);
  bogus handles, unmapped roots, a stale handle, huge offsets rejected; nothing outside
  changed. `pie_escape.txt`: the same through the guest VFS (`..` above the mount is resolved
  by the guest itself and stays in the guest's own tree).
- Host layer unit test: `qemu/tests/shfl_host_test.c`, 85 checks on Windows (incl. a 200 000
  path fuzz, junction and file-symlink escapes, read-only shares) and 83 on Linux (WSL, ASan +
  UBSan, symlinks, FIFO); also run by `selftest` when gcc is around.
- Import/Export: `import_export.txt`, `pie_import.txt` (MediaStore rows under bucket
  OpenStacks, `content query`), `pie_picker.png` / `a13_picker.png` (Android's file picker
  shows the imports), `gui_player_after_drop.png` (the real player with the new rail button;
  a file dropped on it was imported through the share, Activity log lines in the text).
- Regression: `regression_android13.txt`, `regression_pie64.txt` (guest props still served,
  boot completes, only `bst.shared_folders` differs in `/data/.bstconf.prop`, bstaudio
  realized and AudioFlinger output up; no sound was played), `before_*` files from the
  pre-change boot.
- `ui_settings_shared_folder.png` (settings dialog).
- Linux host: `linux_host_live.txt` - a throwaway Pie64 instance (fresh data disk) booted in
  the OpenStacksDev WSL distro with KVM and the Linux QEMU build, share on ext4 with symlinks
  pointing outside, one inside and a FIFO: mounts, unicode round trip, rename/append/truncate/
  `touch -d`, 1 GiB both ways with matching sha256, symlinks listed but refused (EPROTO), the
  FIFO refused without hanging (EPERM), `ln -s` EPERM, nothing outside changed. The first run
  (normal build) crashed in the gfxstream renderer thread during the first boot (`free()` in
  Mesa llvmpipe, `linux_nonasan_crash_bt.txt`, no vmmdev frame); the same workload on the ASan
  build of the same sources ran clean (no AddressSanitizer errors). The raw-HGCM probe was not
  run there (that instance had no su).

**Not verified.** Names of entries *inside* an exported guest folder are only checked on the
share route (the device refuses them); on the adb fallback the child names come from
`adb pull`'s own handling, untested against hostile names (e.g. a child named `..\x` on a
Windows host). Removing a drive while mounted (removing its letter needs admin here; host layer:
a missing root gives PATH_NOT_FOUND, the guest ENOENT). Android 11 (same module and protocol as
Pie, not booted). Apps other than the system file picker reading `/mnt/windows` directly.

**Gotchas.** mountsf mounts `BstSharedFolder` read/write even for a read-only share (it only
retries `ro` when the rw mount fails): writes fail with EROFS per call. vboxsf's readlink turns
any failure into EPROTO, so `ls` prints "Protocol error" for host links. toybox `cp`/`sha256sum`
move 4 KiB per HGCM call (no guest page cache for regular reads); `dd bs=8M` gives 8 MiB calls.
Pie's toybox `dd` wants `bs=8388608`, not `8M`. A guest program needs `cbOut = 28` for the
HGCM_CONNECT ioctl and `cbOut == cbIn` for calls.

## 10ac. Gamepad as a real Android controller (#15 step 2)

Spec: `docs/re/gamepad_spec.md` (guest module, wire format, HD-Player's logic, what was built,
live checks).

**How BlueStacks does it.** The guest kernel module `bstinput` creates an input device per
slot (`BlueStacks Virtual Gamepad[N]`, slots 0..3, 12 buttons, two sticks, two triggers, a
hat; no uinput, no EV_FF) when it receives bstinput message type 3 on the `inp` service (the
touch channel): `{u32 3, kind, code, s32 value, slot}` with kind 0 key, 1 axis, 2 create or
destroy. Every event gets its own SYN. HD-Player routes a pad exclusively either to its
controls engine or to Android, per `bst.enable_native_gamepad` (0/1/2; auto uses the
per-app `enableNativeGamePad` flag the guest reports through hcall 22). gcall 0x401 is only a
broadcast for BlueStacks' console-mode app, which no image has, so it is not sent.

**Guest-side traps handled on the host.** A slot above 3 is out of bounds in three of the four
modules; a second create for a live slot leaks an input device (Android then sees two pads).
`bst_vmsg.c` therefore tracks wanted and live slots: it never double-creates, ignores slots
outside 0..3, clamps axis values to the declared ranges, drops events for slots that do not
exist, destroys everything when the front-end disconnects, and re-creates the wanted slots 1 s
after `inp` attaches (bstinput has to register its callback first; queued type-3 messages from
before are purged). Axis updates coalesce per (slot, code) like touch moves and are limited to
48 of the 64 queue entries so releases are never the thing that is dropped.

**hcall 22 (SetAppConfigDbParams)** used to be rejected with the shared reject path, which
wrote its -1 where the caller does not read it and left a stale word at the start of the reply
window (the bug class in BACKLOG "Unanswered host calls"). It is parsed (package, flag; the
message length bounds every read) and answered with u32 0 at +0 and +P like hcall 44;
(package, flag) changes go to the front-end as `N <0|1> <package>`, and are re-sent when the
front-end connects. hcalls 24, 7, 44, 68 and the props reply are untouched. The guest evaluates
config.db's rules (`oems`, `prodversion_gte`) itself: with `bst.oem=nxt` Roblox's rule
(`nxt_mac2`) does not match and it reports 0.

**Front-end.** `controls/padnative.py` (pure, selftest-covered): SDL GameController state ->
evdev lines, stable slot per pad (lowest free of 4, a fifth pad ignored), release before
destroy, only changed values per 16 ms tick, and the routing decision. Mapping notes: SDL's
stick Y is already down-positive like Android's, so (unlike HD-Player, which gets XInput's
up-positive Y) nothing is negated; triggers go out analog (ABS_BRAKE/ABS_GAS 0..255) plus the
digital BTN_TL2/TR2 from 30/255 (HD-Player binarises them); no host deadzone; Guide has no
target. Routing (`Engine.update_route`): per-instance `gamepad=auto|controls|android`
(Manager > Settings > Gamepad, and the game-controls menu). Auto goes to Android when the
foreground app is flagged (hcall 22) or the loaded scheme has no gamepad binding (`Gamepad*`
key or `GamepadStick`) or game controls are off, otherwise to the controls; the second rule is
ours (BlueStacks only has the flag) so controller games missing from config.db still work.
The two ways never overlap: switching releases the controls' pad keys and sticks, or zeroes
and destroys the devices. Native routing ignores window focus (HD-Player's poll thread does
too). The player shows it in the game-controls button's tooltip and in the activity log.
`Gamepads` got hot-plug callbacks and a 4 Hz scan (was every ~4 s, and only while the controls
were polling).

**Test hook.** SDL state is per process, so for the checks the front-end can open a scriptable
SDL virtual joystick (`OST_VIRTUAL_PAD=<port>`, `controls/vpad_test.py`, driver
`tools/gamepad_vpad.py`; SDL 2.30's default virtual mapping makes it an Xbox-style
GameController; trigger axes rest at -32768, not 0). `tools/gamepad_tester` builds a tiny
test app (controllers, held keys, axes, last events). Evidence: `work/evidence/gamepad/`.

**Verified** (Android13 Tiramisu64 and Pie64): `getevent -lp` lists the device with the
expected keys/axes, `getevent -lt` the scripted buttons, hat, sticks (down = +32767) and
triggers with the right codes and values; `dumpsys input` says `KEYBOARD | GAMEPAD |
JOYSTICK`; the test app shows the pad with all axes and held buttons; the device disappears on
unplug, on routing to game controls and when the app closes (dmesg created = destroyed);
replugging creates it once. Slots 0/1/3 together (`...Gamepad`, `...Gamepad1`, `...Gamepad3`),
triple create = one device, slots 4/7/-1 and undeclared axes ignored, out-of-range values
clamped. Mode switching on Android13 with a game that has a stick-bound scheme: Auto = controls
(touch events only, no type-3), Android = pad only (no touch), `N 1`/`N 0` switch Auto. A QEMU
restart with the pad plugged in creates the slot 1 s after `inp` attaches.

**Not verified.** A physical controller (only SDL's virtual one). A game for which the guest
sends `nativeGamepad=1` (none installed; that case was driven with an injected `N` line).
Rumble (no EV_FF on the device; HD-Player's vibration is host-side), Guide button. A bstinput
reload without restarting QEMU. Nougat64 and Rvc64 (same tables, not booted). Linux (the same
code; built on the Windows box only).

**Review round (second commit).** (1) One pad owner per process: with several instance tabs
every engine had sent the pad to its own guest; `gamepad.claim` now follows the current tab
(`PlayerWindow._on_current_tab`), losers release their pad keys and zero then destroy their
slots. Checked with Android13 and Pie64 in one app. (2) QEMU never loses a create/destroy or
a value to a full queue: it keeps the requested and the queued value per (slot, key/axis) and
retries the difference whenever a pop makes room; `gp_live` changes only when a message is
queued. Forced with the VM paused (`stop` on the monitor, 100+ messages, front-end
disconnect and reconnect, `cont`): one device, nothing stuck, dmesg one create per connection.
(3) Hat updates are never merged. (4) hcall 22 is copied once from the shared window before it
is validated; the package is limited to 150 bytes so the `N` line fits. (5) The settle timer
uses the VM clock. (6) A detach in native mode lets an unslotted (fifth) pad take the slot.
(8) Third round: values for a slot that is wanted but not yet created (the settle delay) are
kept, and a slot going unwanted zeroes its values, so a release in that window is not replayed
and the next pad on the slot starts at rest (checked: a pad destroyed with A and X held, a new
one on the same slot shows nothing held; an inp re-attach with a held button is reasoned from
this, not triggered). The flush in push_kick runs after the channel is marked busy, and
flush retries no longer count as drops. **Pre-existing fix:** in `bst_vmsg_process_request`
the reply-window guards `buf_len + 8 <= out_size` (hcalls 22, 44 and the generic reject) used a
guest-controlled u32 that wraps for values >= 0xfffffff8, which let `out + buf_len` write about
4 GiB past the window; they are now `buf_len <= out_size - 8`. No other `x + k <= size` guard
with a guest operand exists in the file (the payload dump and hcall 22 bounds use capped or
host-side values). (7) The test hook's `setting` command no longer writes instances.conf.

**Gotchas.** Android 13's framework renames the device for apps: `InputDevice.getName()` is
`Synaptics-<id>` (the literal `Synaptics` is in `framework.jar`, classes3.dex), while the kernel,
InputReader and `dumpsys input` keep the real name, and VID/PID are 0, so apps that match pads
by name or VID/PID see an unknown generic pad (as on BlueStacks). Android 13's Generic.kl maps
the triggers to LTRIGGER/RTRIGGER (InputReader adds BRAKE/GAS); Pie maps GAS/BRAKE only. A guest `reboot` leaves
QEMU paused (`-no-reboot -no-shutdown`), so "reboot" means restarting the instance.
`/data/downloads/.config_user.db` is not writable from adb root. Heredocs in this shell
choke on unbalanced quotes; write files with an editor tool.

## 10ad. Camera (bstcamera, #15 step 4)

Spec: `docs/re/camera_spec.md` (guest driver and HALs per image, the PCI device, HD-Player's
side, what was built, live checks).

**How BlueStacks does it.** Not a bstvmsg service: its own PCI device 1002:B574. The guest's
`bstcamera.ko` (loaded on every image, until now with no device to bind) turns it into a V4L2
`/dev/video0` (YUYV only, two buffers, 64x48..1280x720). BAR0 registers (CTRL bit0 IRQ enable,
bit1 streaming, read back right after STREAMON; STATUS; WIDTH/HEIGHT; QUEUE slot; MAXW;
MIRROR), BAR1 `ready[2]`, BAR2 two YUYV frame slots the HAL mmaps. Android 9/13 use a camera3
HAL (NXP FslCameraHAL with a BstCamera sensor), Android 7/11 the android-x86 HAL1; all list a
back and a front camera on the same node. HD-Player captures stills with QImageCapture every
33 ms and refuses sizes the webcam lacks.

**Device (`qemu/hw/misc/bst_camera.c`, helpers in `bst_camera_conv.h`).** The register model
above, BAR0 0x100 (the Tiramisu64 driver also reads a size table at 0x40..0x58, implemented),
BAR2 4 MiB 64-bit prefetchable (out of the uncachable hole, as in 10n), INTx only (no MSI
capability; the driver falls back). Everything the guest writes is checked: STREAMON latches a
validated size (w 64..1280 even, h 48..720, both slots inside BAR2), QUEUE takes slot 0/1 only
while streaming and only once each, frames complete in queue order. Frames arrive from the
front-end as BGRA in a shared mapping and are converted to YUYV with HD-Player's BT.601 formula
(mirrored when the HAL set MIRROR: back camera) straight into the oldest queued slot; 1.6 ms
per 720p frame. QOM: `camera` (runtime, default off), read-only `streaming`, `stream-sessions`,
`host-frames`, `black-frames`.

**Off means black, not refused.** The first version refused STREAMON with the camera off (as
BlueStacks does without a webcam). Live, that wedges the camera3 HAL: its thread exits with
`/dev/video0` still open, the app waits forever on a grey placeholder, and every later open fails
(`Only one IO user allowed`, `Illegal argument to HAL module`) until the provider restarts. Now
STREAMON is accepted whatever the setting and the guest gets black frames (10 fps) while the
camera is off, the front-end is away, the camera is opening (500 ms) or has stalled (3 s after
frames, so a camera at a few fps in dim light never flickers black). With the setting off the
front-end is never asked to open the host camera (and refuses to on its own, see the review
fixes below); QEMU sends it `blocked` so the player says why
the picture is black.

**Channel.** Lines on a chardev socket (QEMU server, monitor port + 3000): `hello 1`,
`start <w> <h>`, `stop`, `a <k>`, `blocked` one way; `f <k> <w> <h>`, `e <text>` the other.
Frames go through a mapping with two 1280x720 BGRA halves (a half is reused only after its
`a <k>`): on Windows a pagefile-backed named mapping (no disk writes), on Linux a file in
`/dev/shm` that QEMU creates (O_EXCL, O_NOFOLLOW, 0600, removed at exit) and the front-end
checks (owner, type, size). Both sides derive the name from the instance; nothing takes a path
from the socket. Frames over the socket itself would be 110 MB/s of 4 KiB chardev reads.

**Front-end (`openstacks/camera.py`).** A `CameraBridge` per player tab opens the host camera
(Qt Multimedia: QCamera + QMediaCaptureSession + QVideoSink; Media Foundation on Windows,
FFmpeg/V4L2 on Linux) only between `start` and `stop`, picks the smallest format covering the
size at >= 29 fps, centre-crops to the guest's aspect, scales to exactly the requested size
(any size works) and writes BGRA (3.8 ms per 720p frame on the GUI thread). Settings:
`camera` (bool, default off) and `camera_device` (description, "" = system default; a missing
chosen camera gives black and a message, never another camera). Settings dialog: Off / System
default / each camera. Applied live through the microphone's qom-set worker, now generic: one
worker per (instance, property), one monitor lock per instance. Player: a camera rail button
(slashed / on / red dot), `● cam` on the tab, polled with the microphone every 1.5 s, at least
2 s per session. The device is attached to every instance whose QEMU has it (not part of the
`devices` list; existing configs list theirs explicitly), whatever the setting: no restart to
toggle, a camera list that never changes under Android, as on BlueStacks.

**Evidence** (`work/evidence/camera/`, C920 webcam, Windows camera access for desktop apps on,
no prompt):
- Android 13 and Pie64: `/dev/video0`, `bstcamera: Using IRQ 11`, `dumpsys media.camera` 2
  devices; the Camera app shows the webcam, photos 1280x720 pulled (`a13_back_photo.jpg`,
  `a13_front_photo.jpg`, `pie_*_photo.jpg`). Back camera mirrored (VFLIP 1), front not (the
  app mirrors its own preview). About 15 fps: the C920's own rate in this light (same in a bare
  Qt program); the guest got 2985 of the 2996 frames sent.
- Indicator: `player_tab_streaming.png` (`Android13 ● cam`), `player_rail_streaming.png`
  (red dot), both idle again after the app closed (`*_idle.png`).
- Off: black preview, `stream on ... (camera off: black frames)` and no `host camera requested`
  in the qemu log, the `blocked` message and no `opened` in the activity log (`*_off_black.png`,
  `*_qemu_camera.log`); on/off mid-stream switches between the webcam and black.
- `tools/cam_probe` (CamStress, camera API 1): both cameras x 3 sizes x 2 rounds, 12/12 opens
  with pictures on Android 13 and Pie64; Android 7 (HAL1, plus 320x180) 8/8 at the webcam rate;
  Android 11: Camera app preview works (CamStress is refused there by camera policy for its
  root `android` identity). No panic in any dmesg or serial log.
- Packaged Windows build: `--smoke` passes and lists the C920; the packaged app streamed into
  Pie64's Camera app. Windows package +2.3 MB.
- `qemu/tests/camera_qtest.py` (QEMU `-accel qtest`, the script is driver and front-end):
  registers, protocol, YUYV bytes vs the Python reference, black frames, stall, hostile slots,
  sizes and lines; 39/39 on Windows, 40/40 on the Linux build (WSL, incl. `/dev/shm` cleanup).
  selftest runs it when the configured QEMU has bstcamera, plus the C converter test.

**Linux.** Built and qtest-covered, not live-tested with a webcam (none in WSL). The Linux
FFmpeg plugin links Qt6Quick/Qt6Qml, which the spec used to drop: the frozen app then had no
backend at all ("No QtMultimedia backends found"); they are kept on Linux now (+41 MB
unpacked, +16.6 MB gzipped), and the build machine's libpulse family is not bundled.

**Review fixes (after 99f7db5).**
- *Guest-ejectable devices (pre-existing, all of them).* `-machine pc` exposes PIIX4 ACPI PCI
  hotplug, and a PCI device class is hot-pluggable by default, so guest root writing `1 << slot`
  to port 0xae08 ejected and freed any OpenStacks device with its timers, BHs and threads still
  live (bstcamera's black-frame timer then ran on freed memory: QEMU 0xC0000005 in the
  reviewer's run). Every device in `qemu/hw/misc` (bstvmsg, bstpgaipc, bstaudio, hvmem,
  vbox-vmmdev, bstcamera) now sets `dc->hotpluggable = false`; the eject is ignored (also
  `device_del`). bstcamera has a real `exit` too (timers, chardev, watch, mapping, exit
  notifier, /dev/shm file). Evidence `eject_before.txt` (99f7db5 build: every device's config
  space reads ffffffff after the eject) / `eject_after.txt`, `eject_after_linux.txt` (ids stay;
  the stock `pci-testdev` control is still ejected), `eject_poc_camera.txt`.
- *A lost `stop` left the webcam on.* `cam_send` dropped lines when the socket was full and stop
  was sent once (reviewer's PoC: 20000 STREAMON/OFF toggles ended on `start 320 240`). The wanted
  state is now sent coalesced (20 ms: a toggle burst sends only the end state), again when the
  socket becomes writable (G_IO_OUT watch), every 2 s while connected, and at once when a frame
  arrives that is not wanted; the front-end ignores a repeated `start` of the same size and
  reuses a half whose `a <k>` was lost after 1 s. PoC now: 115 lines instead of 7115, ends on
  `stop` (`stoploss_poc.txt`).
- *Log/front-end flood.* bstcamera's log lines are rate-limited (40 per 10 s, then a
  "suppressed" count), `blocked` goes out at most every 5 s, front-end `e` text is printed with
  control characters replaced. The PoC run leaves 40 `[bstcamera]` lines (was 6.1 MB of log).
- *Frame mapping (Windows).* Created with an owner-only DACL (this user + SYSTEM) and a medium
  mandatory label with no-read-up/no-write-up; an existing mapping of that name is a failure,
  not reused. `lowil_probe.txt`: a low-integrity child of the same user could open the 99f7db5
  mapping, now gets error 5. The front-end opens it with OpenFileMappingW (Python's
  `mmap(tagname=)` would silently create a private one).
- *Migration, stopped VM.* bstcamera is unmigratable (vmsd) and writes no guest memory and
  raises no IRQ while the VM is stopped (qtest: `stop`, frame, nothing; `cont`, delivered).
- *IRQ.* On the live guests slot 0x0d's INTx is IRQ 11 together with bstvmsg and bstpgaipc;
  bstaudio sits on IRQ 10 with virtio-net and vboxguest (`irq_a13.txt`, /sys/bus/pci irq
  files; Pie64 the same). Streaming raised IRQ 11 from 5686 to 13009 in 15 s with no new dmesg
  lines from the bstvmsg/bstpgaipc ISRs; the `bstaudio_isr Unknown cmd = 0` lines in dmesg come
  from IRQ 10 traffic (the old BACKLOG item), not from the camera.
- *Front-end enforces Off too.* A `start` is honoured only after `hello 1` and only while the
  setting is on; switching it off closes the webcam in the front-end at once (click at
  09:22:52.03, "closed" logged 09:22:52, before QEMU's stop), the bridge connects only while the
  instance runs, a reopen releases the old QCamera synchronously (shiboken6.delete), and the
  indicator also shows while the webcam is open locally. "Setting not applied" is not shown for
  Off on a QEMU without the device.
- *Packaging checks.* `--smoke` now proves a backend loads (`QMediaFormat` decodable formats:
  10 on Windows, 11 on frozen Linux; 0 without a backend); `build_linux.sh` fails when the FFmpeg
  plugin has a dependency that is neither bundled nor on the system (`linux_plugin_ldd_check.txt`:
  passes, and fails on a bundle without libQt6Quick).
- selftest: a fake-QEMU test of the bridge (no camera before `hello` or with the setting off,
  stop/disconnect/Off close it, the same `start` does not reopen), the mapping is never
  created by the front-end; the C converter test SKIPs on a compile error. camera_qtest has 47
  checks on Windows (48 on Linux): plus eject, coalescing, resend, VM stopped, error-line flood.

**Second review (Lows).** A failed open (camera not connected, mapping missing) is retried
when the camera list changes (QMediaDevices.videoInputsChanged) or the setting changes, not on
QEMU's 2 s resends, and reported once; a camera error closes the QCamera and the indicator
shows only while the webcam is really open (not for a wanted-but-failed stream). Live: a stream
with the chosen camera "Missing Cam" gave black and one message, picking the C920 in the
settings dialog (UI automation) opened it at once and the preview appeared, no restart
(`l3_*`). The mapping name now carries a per-launch nonce (`...-<16 hex>`), QEMU announces it
in `hello 1 <name>`, the front-end opens only names of its own instance with that shape (stale
Linux files of killed QEMUs are removed at launch). After a partial socket write QEMU starts
the next line with `
`. `--smoke`'s backend check is meaningful for packaged builds (one
backend bundled); Qt has no public "active backend" name.

**Linux CI: libva.** PySide6 6.12.1 (CI installs the newest; 6.12.0 did not) links
libva.so.2/libva-drm.so.2 into Qt6Multimedia itself, so without libva on the machine even
`import PySide6.QtMultimedia` fails. The Ubuntu runner has no libva, PyInstaller could not
resolve it and build_linux.sh's check stopped the build (PR #31's first run). Now CI installs
`libva2 libva-drm2` and PyInstaller bundles both (the AppImage excludelist leaves libva to the
app; the VA drivers stay system-side, used only for hardware decoding). build_linux.sh walks the
whole Qt Multimedia closure (plugin, Qt6Multimedia, the Python module and what they pull from the
bundle) and fails on any library that is neither bundled nor on the AppImage excludelist or
libpulse. Checked in WSL (Ubuntu 22.04 like the runner, no system libva): the check passes with
libva bundled and fails without it, and the frozen app loads the FFmpeg backend (11 decodable
formats). Elsewhere in the bundle (not camera): the Wayland client libs are left as they were;
the bundled libgbm.so.1 (on the excludelist) is removed since the GLX-abort fix below.

**Linux crash: front-end abort, then QEMU SIGBUS (Fedora 45, 0.4.1-dev.36a036e).** The PR #32
AppImage on a Fedora 45 KDE laptop (Ryzen 6900HS, USB2.0 HD UVC webcam): opening the camera
(GrapheneOS Camera, Android11) killed the front-end (SIGABRT) and about 20 s later QEMU
(SIGBUS), twice. From the cores (gdb on the laptop against the extracted AppImage):
- Front-end: main thread, `CameraBridge._on_frame` -> `QVideoFrame::toImage()` ->
  `qImageFromVideoFrame` -> `qEnsureThreadLocalRhi(OpenGL)` ->
  `QRhiGles2InitParams::newFallbackSurface` -> `QOpenGLContext::create()` -> the xcb GLX
  integration -> `qFatal("Could not initialize GLX")` (journal: `qglx_findConfig: Failed to
  finding matching FBConfig`, then that line). Even a CPU (YUYV) frame gets a per-thread QRhi in
  Qt 6.12; the GL branch is taken when the QPA has the OpenGL capability and
  `Qt::AA_ForceRasterWidgets` is off (disassembly of `qEnsureThreadLocalRhi`), and a failing GLX
  context create is fatal, not an error. GLX had no configs because Mesa never loaded: the
  bundle's `_internal/libstdc++.so.6` (Ubuntu 22.04, up to GLIBCXX_3.4.30) shadowed Fedora's,
  and Fedora 45's `libgallium` -> `libSPIRV-Tools.so` needs GLIBCXX_3.4.32
  (`LD_PRELOAD=<bundled libstdc++> python3 -c 'ctypes.CDLL("libGLX_mesa.so.0")'` fails with
  exactly that; libexpat/libzstd from the bundle are harmless). The core has no
  libGLX_mesa/libgallium mapped. QEMU loaded Mesa fine: it sees the system's libraries
  (run_player restores the original LD_LIBRARY_PATH for the QEMU it starts), and
  libost_renderer.so NEEDs the system libstdc++; only libshadertranslator.so uses the bundled
  libc++. The rest of the UI never makes a GL context, so only the camera hit it.
- QEMU: thread `grx_thread` -> `ost_renderer_drop_window` -> ... `EglWindowSurface` dtor,
  SIGBUS BUS_ADRERR with si_addr == pc, inside the r-x mapping of `libost_renderer.so`, whose
  path the core lists as `/OpenStacks/qemu/libost_renderer.so`: the `/tmp/.mount_*` it ran from
  was gone. The AppImage runtime unmounts its squashfs when its child (the front-end) exits;
  QEMU outlives the front-end by design (a restarted front-end adopts it), but under an AppImage
  any code page it has not touched yet then faults in from a dead FUSE mount: here when the
  display window, destroyed by X with its dead embedder, was dropped/recreated (reproduced
  live, below: it needs no restart of the front-end). The camera mapping (`/dev/shm/openstacks-cam-*`, 0x709000 bytes, mapped in both cores)
  was not involved.

Fixes: (1) build_linux.sh removes from `_internal` every library its own "left to the system"
list names that PyInstaller copied anyway (CI, PR #31 run 47393763682: libstdc++, libgbm,
libX11, libX11-xcb, libasound, fontconfig, freetype, harfbuzz, com_err, expat, libgcc_s,
gpg-error, uuid, libz, fribidi; the WSL build lacks libgbm/libasound); the bundled fontconfig was also what printed
`Fontconfig error: ... invalid attribute 'xsi:nil'` on Fedora. (2) camera.py sets
`AA_ForceRasterWidgets` (not on Windows; manager.run_app before the QApplication exists, the
camera open only as a fallback for other entry points), so `toImage()` never makes a
GL context (it falls through to a CPU conversion; the app has no GL widgets); a conversion that
raises is caught, 5 in a row close the camera with a message and QEMU's black frames take over.
(3) The AppImage's AppRun no longer `exec`s the front-end: it runs it, then stays until every
QEMU started from its mount has exited (stderr: "waiting for N running instance(s) started
from this AppImage"; one `find /proc/[0-9]*/exe -maxdepth 0 -lname <qemu>` every 5 s), so the
mount
outlives a front-end crash and the restarted front-end really can adopt the QEMU. Live on the
laptop: without it, a SIGKILLed front-end left QEMU stranded (`/proc/<pid>/exe` =
`/OpenStacks/qemu/qemu-system-x86_64`) and it SIGBUSed by itself 10 s later, in
`libost_renderer.so` while recreating the display window X had destroyed with its embedder (so
QEMU cannot police this itself: any watchdog would run unpaged code from the dead mount, and
PR_SET_PDEATHSIG is tied to the QThread that spawns QEMU). With it, the same kill left QEMU
running, it recreated its window, a relaunched front-end adopted it and the camera streamed
again. Cost of the wait, measured on the laptop (523 processes): the first version (a
`readlink` per /proc entry every 2 s) used 16.6 s CPU per minute (28% of a core); `find
/proc -mindepth 2 -maxdepth 2 -name exe` every 5 s 0.59 s per minute (the waiting AppRun,
from /proc/<pid>/stat); the `/proc/[0-9]*/exe` glob form is 3x cheaper again (8 ms per pass,
about 0.2%). `trap ':' INT HUP TERM` keeps a terminal's Ctrl+C from ending the wait (':' not
'', so the front-end still gets the signals). Ctrl+C does not unmount either: the runtime's
FUSE process puts itself in its own process group (pgid = its pid, AppRun/front-end are in
the AppImage's), so SIGINT to the terminal's foreground group (simulated with `kill -INT --
-<pgid>`, twice) left AppRun, the FUSE process, the mount and QEMU running. Still not covered:
killing the runtime's FUSE process itself (or logging out, which ends the session's
processes); BACKLOG has the on-disk QEMU copy that would cover that. (4) qemu_engine: a QEMU
whose executable's path does not exist in its own root (`/proc/<pid>/root` + the
`/proc/<pid>/exe` link; not "(deleted)"; checked in a thread with a 1 s limit so a hung
FUSE/NFS mount cannot hang the GUI, no answer = not stranded) is stranded (AppImages from
before (3)). `pid()` only leaves it out (the instance shows as stopped, nothing is adopted);
`start()` reaps it explicitly (it still holds the instance's ports) with SIGKILL and a launch
note in the qemu log. No `quit` over the monitor first: a clean shutdown would run teardown
code QEMU never ran from the dead mount, most likely SIGBUS half-way (a core and the desktop's
crash dialog), and end the same way; what QEMU already wrote is in the host page cache.
Stopping an instance now also removes its
`/dev/shm` frame files: on Linux gr_render leaves through `_exit` (`gx_fast_exit`, registered
after QEMU's atexit) so bstcamera's own unlink never ran on a normal quit; they used to stay
until the next launch. (5) SIGBUS hardening of the frame file although it was not the cause: QEMU reserves
it with `posix_fallocate` instead of a sparse ftruncate (Fedora's /dev/shm has `usrquota`; a
hole in a full tmpfs is SIGBUS for the writer), keeps the fd and fstat-checks the size before
each frame (shrunk: "no host frames", black); a sparse file from an adopted pre-fix QEMU gets
its pages reserved by the front-end (`posix_fallocate`, it opens O_RDWR), refused only when
that fails ("cannot reserve the 7 MB frame file (...; is /dev/shm full?)"). qtest: two new Linux checks (allocated; truncated under QEMU -> alive, logged).
Selftest: the bridge test now feeds frames (one written + announced; failing conversions close
the camera with a message), Linux: sparse file refused, allocated accepted, `_stranded` false.

Verified on the laptop (AppImage from WSL, same Android11 instance, GrapheneOS Camera): Qt logs
`ensureRhi: No RHI backend. Using CPU conversion.`, live preview, 29.5 fps at 1.4 ms per frame
(640x480 YUYV), no Fontconfig errors, no cores; the front-end-kill/adopt sequence above. Windows:
Android13 + C920 preview (1280x720 NV12), selftest, camera qtest. Evidence (shows the rooms,
local only): `work/evidence/camera_linux/`. Review round (AppRun wait/trap, explicit reap,
attribute at startup, front-end fallocate): laptop preview again (27.6 fps), front-end SIGKILL
-> AppRun printed the waiting line, QEMU recreated its window and kept running, Ctrl+C as above.
Meanwhile the laptop's owner ran the old 0.4.1-dev.36a036e AppImage: it aborted the same way
(13:23:36, its QEMU SIGBUS 13:23:57), and twice more after adopting the test build's QEMU
and opening the camera, which that QEMU survived each time (the new AppRun kept its mount).

Build fix found on the way: renderer/build_gfxstream.sh checked each gfxstream patch with
`git apply --check` / `--reverse --check`; once 0006+ are applied, 0005 does neither, so a
second build on the same tree stopped ("neither applies nor is applied"). The series is now
recorded by a stamp (`.git/ost-patches`: pinned commit + sha256 of the CR-stripped series); a
different series resets the tree to the pin and applies it all. Checked in WSL: fresh tree
applies 0001-0011, a second run applies nothing and builds.

Rotation report (portrait instance: the picture turns with the display): ours, not the
GrapheneOS app's. Confirmed on the laptop (`user_rotation=1`: the scene shows 90 degrees off).
Camera apps rotate the preview by sensor orientation minus display rotation, assuming the
sensor turned with the device; a webcam doesn't, and our HAL props say orientation 0.
HD-Player compensates on the host (crop-rotate path, 4.x); we don't yet (BACKLOG).

**Gotchas.** Media Foundation gives no error when another program holds the webcam, just no
frames (hence the 6 s "delivers no picture" message). From `app_process`, `Camera.open` needs a
faked Application context like tools/mic_probe (null op package name otherwise). The Camera app
remembers the last facing; its `CAMERA_FACING` intent extra is ignored.

## 10ae. Shared clipboard (#15 step 5)

Text copy/paste between the host and an instance, both ways, on the native display. Spec and
evidence: `docs/re/clipboard_spec.md` (HD-Player 5.21.550 and all four images already carry both
guest pieces, so nothing is added to the images).

**Wire.** Host -> guest is gcall 0x3f9 `{0x3f9, 13+len, len+1, text, NUL}` (the guest copies exactly
0x1000 bytes of the out window, so the message stays under 4096; text cut at 4000 bytes). The guest
sets the clip with label `simpleText`. Guest -> host is hcall 18 from BlueStacks' patched
ClipboardService for every clip whose label isn't `simpleText`; QEMU copies the text once out of the
in window, bounds-checks with non-wrapping arithmetic, replies 0 and forwards it.

**QEMU (`bst_vmsg.c`).** The gcall queue holds byte messages (`gq[32][0x1000]` + lengths); a new 0x3f9
replaces a queued one (only the newest text matters, and a push before the guest's BstCommandProcessor
parks costs nothing). The controls channel got: `clip <base64>` (front-end -> QEMU), `clipmode <bits>`
(1 = to Android, 2 = to host; 0 until the front-end says, and again when it disconnects, so a
front-end that isn't there never gets text), `C <base64>` (QEMU -> front-end). Not a `case 'c'`,
that would swallow `cap`. The input line buffer grew from 256 B to 8 KiB and an overlong line is
dropped whole at its newline (it used to run truncated). Output to the front-end goes through a queue
(mutex, `qemu_chr_fe_add_watch` for the rest): QEMU's non-blocking socket writes used to ignore short
writes, which a 16-50 KB `C` line would hit. Clipboard `C` lines are dropped when 4 MiB are pending;
event lines have 1 MiB more room. QEMU logs lengths only, never text.

**Front-end (`clipboard.py`).** `ClipboardBridge` per player pane (needs the controls channel, so the
native display). `to_guest` cuts at 4000 UTF-16 units and 4000 bytes on a character boundary and
encodes modified UTF-8 (emoji as two 3-byte surrogates, NUL dropped); `from_guest` accepts modified
UTF-8, CESU-8 pairs and plain 4-byte UTF-8, replaces bad bytes, and drops a high surrogate at the very
end (the guest's own cut). Loop prevention: `ownsClipboard()` plus a per-instance `synced` text (what
the guest has: sent or received), because Wayland reports ownership unreliably. Password managers'
flags (Windows `ExcludeClipboardContentFromMonitorProcessing`, `CanIncludeInClipboardHistory` = 0, KDE
`x-kde-passwordManagerHint`, macOS ConcealedType) keep a copy off the guest. **Focus rule:** host text
goes only to the instance whose tab is in front of the active player window (or whose screen window
is active); a copy made meanwhile reaches the others when they come to the front (250 ms poll). Guest
copies reach the host whatever has focus. Setting `clipboard = both | to_android | to_host | off`
(default both, like BlueStacks) in the instance settings, applied live (`clipmode` line).

**Review round (same section).** (1) The generic `processRequest` log line printed payload words
for every method, i.e. the first 8 bytes of each guest copy; it is skipped for hcall 18 and the
hcall 18 line is rate-limited. (2) Android -> host is stricter than BlueStacks: only while the
instance is in front or within 2 s after, newest text only, host written at most every 200 ms
(any background app could otherwise overwrite or flood the host clipboard). (3) At most one
unsent `C` line is kept in QEMU and control lines are never dropped for it (40 guest copies
against a stalled reader coalesced to 12 `C` lines, the stream stayed intact, the newest text
last); no mutex, all callers hold the BQL (asserted). (4) `qemu_focus` is reset on connect and
disconnect (a restarted instance no longer counts as in front). (5) Host text already on the
clipboard before OpenStacks started is not pushed on connect or first focus; a fresh copy is.
(6) The generic `g` line refuses 0x3f9; a gcal queue overflow never drops the clipboard
message; `Clipboard Viewer Ignore` counts as a password-manager flag; `OST_CONTROLS_DEBUG`
output redacts `clip` lines. Raw-channel checks without a front-end (`work/qemuchan.py`: overlong
line, 4001-byte and NUL `clip`, `clipmode` gating, stalled reader) in the evidence folder.

**Verified (Android13 Tiramisu64 and Pie64, evidence `work/evidence/clipboard/`).** Windows
`Set-Clipboard` -> guest, read with a small `app_process` helper through IClipboard (work/clipdex):
ASCII, accents + CJK + emoji, CRLF multi-line, 5000 ASCII chars (4000 arrive), 2000 CJK (1333 chars =
3999 bytes), emoji text (571 whole pairs); guest `setPrimaryClip` (label `usercopy`) -> `Get-Clipboard`:
the same, plus 89100 chars (arrives cut at 16351 UTF-16 units). No echo: a guest copy produced no
host -> Android send and the guest clip kept its label. Two tabs: only the one in front gets host
changes, the other catches up on focus-in. Each setting value honoured in both directions. A copy
with the Windows exclude flag stays on the host.

**Findings.** (1) The guest's libhostcall_jni cuts the text at **16351 UTF-16 units** (49053 bytes
at most) before the hcall, so Android -> host is capped there and the known `getHostBoundBuffer`
crash for clips above 262131 bytes cannot be reached through the clipboard (it stays for other large
hcalls, BACKLOG). The cut can split a surrogate pair (handled). (2) `ActivityThread.systemMain()` in
`app_process` is killed on these images, and a root caller of `setPrimaryClip` makes ClipboardService
clear the clip ("Could not grant permission"); test helpers must call IClipboard as the shell user.
(3) `dumpsys clipboard` prints nothing and `service call clipboard` returns null for non-focused
callers.

**Not verified.** Linux (built from the same code, not run; `ownsClipboard()` is unreliable on Wayland,
which the text comparison covers, and password-manager hints are matched by name only). VNC display
mode has no clipboard. The slow-reader short-write path of the output queue and the overlong-line
drop were reviewed, not driven with a stalled front-end.

## 10af. Backlog batch A (shutdown, thumbnails, export names, controls token, Guide, fd limit, camera worker)

Small BACKLOG items, one commit each on `backlog-a`. Evidence in `work/evidence/backlog-a/`.

### 10af.0 Owner-confirmed peripherals

The owner tested and confirmed, outside the agent runs: physical gamepads on Windows and Linux,
hot-plug included (10ac had only SDL's virtual pad); the Linux build live on Fedora 45 with the
microphone through PipeWire (`-audiodev pa`, 10aa), the clipboard (10ae), the shared folder (10ab),
a gamepad and the camera after the GLX fix (10ad); the clipboard on Android 11 (Rvc64) and Android 7
(Nougat64); removing a USB drive while it is shared (the guest mount disappears cleanly, 10ab);
Stardew Valley's own controller support with the pad routed to Android (which routing setting was
used was not reported; Auto sends the pad to Android when the scheme has no gamepad binding, 10ac). BACKLOG entries reworded accordingly; still
open there: several pads at once, which pad models/connections were covered, a share on Android 11.

### 10af.1 Shutdown: guest sync, then a `quit` that arrives

**Why it took 10 s.** `QemuInstance.stop()` (the path of every stop of an instance this front-end
launched) sent `quit` right after the telnet negotiation, before QEMU's banner and prompt, and
closed the socket; QEMU never ran it, and the stop fell through to `terminate()` after the full
timeout (10.76 s on Android13, 10.39 s on Pie64). `QemuEngine.monitor()` (adopted QEMUs) waited for
the prompt and stopped QEMU in about 0.3 s, and showed the real problem: **`quit` alone loses guest
data.** A file written a second before `quit` was gone after the next boot on both images, with a
journal replay (`recovering journal` on Android13, `recovery complete` on Pie64). The slow path only
kept data because the guest ran ten more seconds and wrote back in the meantime.

**Now** (`QemuEngine.shutdown`): (1) `adb connect` + `adb shell sync` in the guest, 4 s at most in
total (`Adb.sync_guest`; adb missing, guest not booted or hung: skipped); (2) `quit` through one HMP
helper (`hmp_many`, waits for the prompt; `monitor_command` and `monitor_many` both use it); QEMU then
flushes and closes its block devices; (3) kill only if QEMU is still there 5 s after `quit` (was
6-12 s, per caller; callers now use the default). One line goes into the qemu log after the exit,
e.g. `[openstacks] shutdown: guest sync done in 0.07s, QEMU gone 0.31s after quit`. It is written
only after QEMU is gone: QEMU's inherited stdout handle writes at its own offset, so a line the
front-end appends while QEMU runs is overwritten by QEMU's next output. The guest sync uses the
configured adb (`ENGINE.adb_path`, set by the manager).

**Measured** (evidence `work/evidence/backlog-a/shutdown.txt`): Android13 0.74 s in-process / 0.38-0.58 s
adopted, Pie64 0.42 s both ways, 0.19 s for an instance stopped before adbd is up (sync skipped). The
marker file survived every time. The journal replay on the next boot stays (the data filesystem is
never unmounted, since there is no powerdown); it is ext4's normal recovery, no fsck errors.
Selftest `check_shutdown_quit`: a fake monitor that drops input sent before its prompt exits on
`quit` (0.37 s), one that ignores it is killed after the wait; the sync on a dead adb port returns
False within its bound.

### 10af.2 Manager thumbnails

The BACKLOG guess (a QEMU readback the native path skips) was wrong: the manager already used
`adb screencap`, which works with the native display (surfaceflinger composes in the guest), but
fetched **once**, as soon as the instance counted as running, i.e. during boot, and kept that black
frame (or nothing, adbd not up yet) for good. It also built a QPixmap in a worker thread and wrote
the PNG to `/sdcard` and pulled it.

Now (`manager.py`): a fetch per running instance every 5 s (`THUMB_INTERVAL`), at most one in flight,
only while the manager window is visible and not minimized; `adb exec-out screencap` **raw**
(`Adb.screencap_raw`: header w/h/format plus Android 9+'s dataspace word, told apart by size; formats
RGBA/RGBX/BGRA_8888), scaled to 256x144 in the worker as a QImage (`thumb_from_raw`), turned into a
QPixmap on the GUI thread (device pixel ratio 2 in the 128x72 icon box). An all-dark frame (max luma
< 16: boot screen, screen off) or an unknown format keeps the previous thumbnail. A stopped instance
drops its thumbnail and shows the placeholder again. Raw instead of `-p`: the guest spends 0.07 s
CPU instead of 0.44 s on the PNG encode (Pie64 1600x900, `time screencap`), 0.25 s wall per fetch
(5.7 MB over local adb) against 0.53 s.

**Verified:** manager with Pie64 (adopted) and Android13 (native display, player open) showing real
thumbnails; opening Settings in Android13 changed its thumbnail within the interval
(`work/evidence/backlog-a/manager_thumb_*.png`). Selftest `check_manager_thumbs` (channel order per
format, portrait fit, dark and RGB_565 frames refused). Not checked: Android 7's 12-byte header live.

### 10af.3 Export over adb: every name inside a folder is checked

The adb fallback of Export used `adb pull <guest folder> <temp>`: adb itself joins the guest's child
names onto the host path, so a child named `..\..\x` could leave the temp folder on a Windows host
before any check of ours ran. With the platform-tools adb 35.0.2 such a folder is refused whole
(`pull` exits 1, nothing copied: a guest file named `..\..\pwned.txt` in `/data/local/tmp/evil` made
the good files next to it unexportable too); older adbs (BlueStacks' HD-Adb is in the adb candidate
list) were not tried, since running HD-Adb kills the platform-tools adb server.

Now (`transfer.pull_tree`): list the tree with `find -H <path> -type d | -type f | ! -type d ! -type f
-print0` through `adb exec-out sh -c` (NUL-separated; find's own errors go to /dev/null, they used to
glue onto the next path), check every path component with `host_name_ok`, create the folders on the
host, and pull each file with `adb pull <file> <host file>` onto a host file created first with
O_EXCL. adb never gets a guest name to join: if the guest turns that file into a folder between the
listing and the pull, adb refuses ("target ... is not a directory"). Skipped: hostile or non-UTF-8
names (and everything under a skipped folder), links inside the folder (`-H` follows only the
exported path itself, as `adb pull` did), special files, and two guest names that are one host name
(`A`/`a`). Skips are logged (first 20) and counted in the summary. `Adb.exec_out` is new (raw bytes).

**Verified** on Pie64 over adb (no share): a folder with `..\..\pwned.txt`, `a\b.txt`, `CON`,
`bad:dir/inner.txt`, a symlink, a 3 MB random file (md5 equal after export) and `it's $x/z.txt`: the
good entries arrived, 6 skipped, nothing outside the destination. A single file, a top-level symlink
and a missing path behave as before. Selftest `check_export_adb_tree`: a fake adb with a naive pull
(guest names joined onto the host path), hostile children, a link and a file that becomes a folder
during the pull; the old code fails it (`escaped.txt` lands two levels up), the new one passes. Cost:
one `adb pull` per file (about 30 ms each), on the fallback route only. The file browser's two
other `adb pull` sites go through `pull_tree` too: drag-out of folders, and double-click download
(now also name-checked and never overwriting an existing file in Downloads, via `place`). An unreadable folder exports
as an empty folder (find lists only the folder itself), as before.

### 10af.4 Controls and camera channels: per-launch token

Both front-end channels (controls/clipboard on monitor port + 2000, camera on + 3000) were plain
localhost TCP servers: any local process could inject touches, keys and clipboard text, read the
guest's copies (`C` lines), claim camera frames, or just hold the socket (one client at a time). That
includes another user's processes and a web page: a cross-origin `fetch` to `http://127.0.0.1:6449`
delivers its request body as lines.

**Scheme.** Per launch the front-end writes 16 random bytes as hex to `logs/<name>.token`, next to the
pidfile, and QEMU's `bstvmsg` and `bstcamera` get `tokenfile=<path>` (only the path is in argv). On
every connection QEMU reads nothing else and sends nothing (no `F`, `N`, `hello`) until the first line
is exactly `auth <token>` (`qemu/hw/misc/ost_chan_auth.h`: constant-time compare, 32..64 lowercase
hex). A wrong or overlong first line drops the connection at once, no line within 3 s drops it too
(so a silent client cannot hold the single slot). A malformed or unreadable tokenfile fails realize:
QEMU does not start rather than run open. Without `tokenfile` (manual launches, tests) the channels
stay open as before, with a log line saying so; a QEMU build without the property gets a launch
warning from the front-end. The front-end (`InputChannel`, `CameraBridge`) reads the token at each
connect, so a restarted front-end adopting a running QEMU authenticates with the file; the file goes
away with the pidfile on stop (and on a stranded-QEMU reap).

**Why a file, and its protection.** Decision: a file, not argv and not an environment variable. On
Linux argv is world-readable (`/proc/<pid>/cmdline`); the environment is same-user only, but
adoption needs the token on disk anyway, so one mechanism serves both. POSIX: created 0600 with
O_EXCL after removing any old file. Windows: argv and environment are readable by same-user processes
only, but the logs folder inherits whatever ACL the app folder has (an app unpacked to e.g. D:\Games
gives Authenticated Users read), so the file is created by `CreateFileW` with a protected DACL, OWNER
RIGHTS + SYSTEM full access and nothing inherited (`qemu_engine.write_private`), no window with a
wider ACL. Processes of the same user can still read it; they can equally drive adb, read the
instance files or debug QEMU, so that is out of scope.

**Windows QEMU quirk found on the way.** A disconnect QEMU starts itself (`qemu_chr_fe_disconnect`)
left the TCP connection open on Windows: `closesocket()` returned 0 but no FIN went out, the client
saw nothing and QEMU's side stayed in CLOSE_WAIT, one leaked socket per refused client (Linux closed
it properly). A `shutdown()` before the close ends it, so `apply_to_tree.py` now patches
`tcp_chr_free_connection` in `chardev/char-socket.c` with `qio_channel_shutdown(BOTH)` before
`qio_channel_close` (`bst-patch: shutdown before close`). Found with a qtest QEMU, netstat and debug
prints in `qemu_close_wrap` (reverted).

**Verified.** `qemu/tests/chan_auth_qtest.py` (new, run by selftest `check_chan_auth_qtest`) on the
Windows build and the Linux build in OpenStacksDev, 19/19 each: malformed tokenfile refuses to start;
per channel: silent client dropped after 3.0 s with 0 bytes, commands without auth / wrong token /
token minus or plus one character / 4000-byte line: 0 bytes and dropped at once, right token gets
`F 0` / `hello 1` (CRLF accepted), the token never in QEMU's output. Live on Android13 (front-end
closed, raw sockets, `work/evidence/backlog-a/rawauth_android13*.txt`): same results, no `clipboard to
guest` line from the injected `clip`, no CLOSE_WAIT left (netstat). The front-end connected
"(authenticated)" on both channels after a launch and again after being killed and restarted
(adoption). Token file ACL checked with icacls (OWNER RIGHTS, SYSTEM only), 0600 on Linux (WSL).
Selftest `check_channel_token`: private file, new token per launch, strict parsing, argv carries the
path. Not checked: a Linux desktop session live (WSL only), the packaged app.

### 10af.5 Gamepad Guide button -> Android Home

The guest's `BlueStacks Virtual Gamepad` declares no BTN_MODE, so SDL's Guide button (5) had no
target. While the pads go to Android (routing Android, or Auto deciding Android), the engine now
watches each pad's Guide in its 16 ms tick and emits `home` once per press (`padnative.guide_edge`:
the previous tick's state must be "up"; a Guide already held when the pad is first seen, after a
hot-plug or a routing switch, does not fire). `ControlsSession.home_requested` goes to
`PlayerPane.nav_home`, the side bar's path (`sendkey ac_home` on the monitor). Guide is still not
sent to the guest device. In game-controls mode Guide stays unbound: `gamepad.py` has no name for
button 5, so no scheme can bind it and nothing happens. Like the rest of native routing it works
whatever window has focus, for the tab that owns the pads. On Windows the Guide button may also open
the Xbox Game Bar (system setting), which OpenStacks cannot suppress.

**Verified** on Android13 with the SDL virtual pad (`OST_VIRTUAL_PAD`, `tools/gamepad_vpad.py`,
`work/evidence/backlog-a/guide_android13.txt`): Settings in front, Guide press/release -> Lawnchair
in front with routing Android and with Auto (Settings has no gamepad binding); routing Controls ->
Settings stays. Selftest `check_gamepad_guide` (edge table, no key sent for Guide). Not checked: a
physical pad's Guide (the owner's pads; Windows may route it to the Game Bar first), Pie64.

### 10af.6 Shared folder on Linux: open-file limit

The BACKLOG worry (a soft `ulimit -n` of 1024 makes the Linux host layer's opens fail with EMFILE
before the 1536-handle cap) does not happen: QEMU itself raises its soft RLIMIT_NOFILE to the hard
limit at start (`os_setup_limits()` in os-posix.c, called early in qemu_init). Checked in
OpenStacksDev (`work/evidence/backlog-a/nofile_qtest_linux.txt`): started with soft 1024 or 256 and
hard 1048576, `/proc/<pid>/limits` shows 1048576/1048576; with hard 2048, 2048/2048. So no preexec
in qemu_engine (it would duplicate QEMU's own code; decision).

What was left is a low *hard* limit, where QEMU's other users of fds (sockets, gfxstream, eventfds,
disk images) would meet EMFILE at a random point once the guest holds many files. `vbox-vmmdev` now
reads the limit at realize when a share is attached and, below 1536 + 512, caps the shared folder's
handles at limit - 512 (at least 64), logging `[vmmdev] open-file limit 1024: shared folder handles
capped at 512`; the guest gets "too many open files" (VERR_TOO_MANY_OPEN_FILES) from our cap, as it
did at 1536. Windows is unchanged (no such per-process limit).

**Test:** `qemu/tests/nofile_qtest.py` (Linux, run by selftest `check_nofile_qtest`; SKIP on
Windows): soft 256 at launch -> soft = hard in /proc; no cap line with a high hard limit; hard
1024 -> cap 512. Passed on the Linux build in WSL; the Windows build compiles the guarded code out
(shfl host C test still 88/88). Not checked: a guest actually opening 500+ files against the cap
(needs a Linux host instance; the cap check itself is the existing one with a variable bound).

### 10af.7 Camera frames converted in a worker thread

`CameraBridge` converted every camera frame on the GUI thread (`toImage()`, centre crop, smooth
scale, RGB32, memcpy into the shared mapping): about 4 ms per 720p frame with the C920 (10ad), a
problem with several instances streaming. Now each bridge has its own `QThread` with a
`_FrameWorker` (made when a camera first opens, stopped in `stop()` and at `aboutToQuit`). Per frame
the GUI thread only picks a free half, reserves it and queues the frame (`_job`, explicit
QueuedConnection); the worker runs `convert_frame` + `_FrameMap.write` and reports back
(`done`, queued to the GUI thread), which then sends `f <k> <w> <h>` (the write always precedes the
line, as before; QTcpSocket stays on its own thread). One frame in flight: a frame arriving while
the worker is busy is dropped (`busy_drops`), never queued; a conversion stuck for 2 s no longer
blocks new ones (its result is ignored). A generation number drops results for a camera or mapping
that was closed meanwhile, and `_FrameMap` takes a lock in `write`/`close`, so a write never touches
an unmapped view when QEMU restarts mid-frame. `toImage()` runs in the worker too (Qt makes a
per-thread QRhi for it; with AA_ForceRasterWidgets on Linux that stays the CPU path, 10ad). The
close message now reads "... ms per frame in the converter thread, ... ms on the GUI thread".

**Measured (synthetic, Windows):** the C920 was not connected to the box during this session
(Qt and PnP list no camera; the device shows as not present), so the before/after comparison uses
`work/evidence/backlog-a/cambench.py`: 1280x720 NV12 QVideoFrames (the C920's format) offered at
~21 fps to a bridge against a fake QEMU that acknowledges each frame, GUI-thread time of every
bridge handler. Before: 1.11 ms (720p out), 1.39 ms (640x480, crop + smooth scale), 0.80 ms
(320x240) per frame on the GUI thread; after: 0.06-0.07 ms, same frame rate, nothing dropped
(`camera_gui_thread.txt`). Real webcam frames cost more (Media Foundation hands over GPU frames:
3.8-4.7 ms per frame in 10ad), which now lands in the worker. Selftest `check_camera_worker`: write
in the worker thread, `f` line on the GUI thread after it, a burst of 4 frames during a slow
conversion gives 1 converted + 3 dropped, a result for a closed mapping sends nothing; the existing
fake-QEMU bridge check passes with the worker. Not verified: the C920 live on Android13 (re-measure
when it is plugged in), Linux.

### 10af.8 Review round: channel token and open-file cap

- **Fail closed on a failed probe.** `_tokenfile_opt` read a failed or timed-out `-device
  bstvmsg,help` probe (`""`, e.g. a busy disk or an antivirus scan) as "this build has no
  tokenfile" and launched with open channels. Now only a real answer that lists the device's
  properties without `tokenfile` omits it; a failed probe keeps it (a build that truly lacks it
  then refuses to start, visibly). Selftest `check_channel_token` covers the three cases.
- **No control characters before auth.** The first line is compared as a C string, so
  `auth <token>\0junk` passed as the token (bstvmsg; bstcamera the same). Bytes below 0x20 (other
  than CR) and DEL in the first line now drop the connection (`ost_auth_byte_ok`).
  `chan_auth_qtest.py` gained "token then NUL + junk" and "NUL inside the token": 23/23 on the
  Windows and the Linux build.
- **Open-file cap for every share slot.** `shfl_limits_init` ran only when slot 0 had a share; it
  now runs at every realize (it only logs when it lowers the cap). `nofile_qtest.py` passes.

### 10af.9 Review round: shutdown, thumbnails, export over adb

**Shutdown.** (1) The sync had one 4 s bound for everything, so a guest still flushing had its adb
client killed and then got `quit`. Now two bounds (`Adb.sync_guest`): reaching the guest (`adb
connect` + `get-state` = device, 4 s) is skipped fast when adb is missing or the guest is not up; a
reachable guest gets 20 s for the `sync` itself. The qemu log says which case happened (`guest sync
done|unreachable|timeout|failed`). (2) `quit` goes through `_send_quit`: it holds the per-instance
monitor lock that the microphone/camera setters and pollers take (QEMU's monitor serves one client),
and tries up to three times, 1 s apart, before waiting for the exit and killing. (3) The public
`QemuEngine.stop()` had no sync; it is now the internal `_stop_launched()` and every caller (the CLI
`__main__` too) uses `shutdown()`. (4) Closing the manager stops all running instances in parallel
threads (each joined for at most 40 s). Measured on Android13 with a thread calling
`poll_microphone` in a loop (266518 polls, 85 answered) during the shutdown: 0.48 s, `guest sync
done in 0.21s, QEMU gone 0.26s after quit`, the marker written just before survived the next boot.
An unlocked `quit` also got through in that test (QEMU's listener queues the connection until the
poller's short exchange ends), so the lock mainly covers the 5 s setter exchanges. Through the app
(player window closed with Shut down while the webcam streamed): `guest sync done in 0.09s`, marker
survived. Selftest `check_shutdown_quit`: a fake monitor while another thread holds the monitor lock
for 1.5 s still gets `quit` (1.87 s); one that ignores `quit` is killed after the retries (5.9 s); the
sync on a dead adb port returns "unreachable" in 2 s.

**Thumbnails.** `screencap_raw` never connected: after `adb kill-server` the new server did not know
the instances and every fetch failed silently. On a "not found"/"offline"/"no devices" failure it now
runs `adb connect` once and retries (a working device never pays for it). Checked: manager running
with Android13, Android7 and Pie64, `adb kill-server`, then Settings opened in Android13: its
thumbnail showed Settings 15 s later (`manager_thumb_after_killserver.png`). Each fetch's QThread is
deleted when it finishes (it used to stay a child of the window). Raw header sizes measured: Pie64
(Android 9) and Android13 16 bytes (dataspace word present), Android 7 12 bytes; both handled.

**Export over adb.** Per-file pulls cost about 30 ms each: a folder of 500 small files (5 x 100) took
**17.9 s** from Android13. Now the folder is copied as one `tar -c` stream over `adb exec-out`
(`_pull_tree_tar`; tar is in all four images: toybox 0.8.6 on 13, 0.7.6 on 9, toolbox tar on 7.1),
written out here member by member with Python's tarfile in stream mode, never with tar's or adb's
own extraction: every path component through `host_name_ok`, no `.`/`..`/empty components, one top
folder only, only folders and regular files created (O_EXCL, inside the private temp folder), links,
hard links and devices skipped. Same 500 files: **0.3 s**, identical content (`diff -r`). The guest's
`readlink -f` resolves a symlink given as the exported path (Android 7's readlink has no `-f`: the
stream then starts with a symlink and that item falls back to the find route). Without tar the find
route stays, now one adb call (three finds in one `sh`). Unreadable entries are no longer silent:
tar's and find's complaints go to a guest temp file and are counted into the skipped total ("N
unreadable entries (permission denied)"). Rejected top-level names say why (`host_name_problem`: a
reserved device name, a character Windows does not allow, a trailing dot...). The file browser's
drag-out fetch runs in a worker thread (the window keeps painting; the drag still waits for the
files) and its status line shows the skipped count. Checked on Android13 and Android 7, tar route and
forced find route: a folder with `..\..\pwned.txt`, `a\b.txt`, `CON`, `bad:dir/inner.txt`, a
symlink, a `chmod 000` folder, a 300 KB random file and a 120+120-character path: good entries
arrived, 7 skipped (8 on the find route, where adb itself cannot write the over-260-character path),
nothing outside the destination; a 3 MB random file from Android 7 has the same md5 on both sides
(`export_evil_tar.txt`, `export_evil_find.txt`, `export500_*.txt`). New selftest
`check_export_tar_stream`: a crafted tar with `..` members, a backslash name, an absolute path, a
second top folder, symlink/hard link out, a device and a member under a skipped folder creates
nothing outside and passes the good files and the unreadable count.

### 10af.10 Review round: camera worker with the real webcam

**Fixes.** (1) A null picture from `toImage()` (feared for GPU-backed Media Foundation frames off
the GUI thread) was skipped silently. The worker now reports it as "null"; after `NULL_FALLBACK` (10)
in a row the bridge converts on the GUI thread instead and says so once ("converting on the GUI
thread"), and if those are null too it gives the camera up with a message. (2) The stuck-conversion
recovery could not recover: the worker is serial, so after the 2 s timeout every later frame queued
behind the stuck one. Now a conversion running past `WORKER_STUCK_S` gives the camera up (QEMU sends
black, the user gets a message, a device or setting change reopens it) and its thread is orphaned
without waiting (`quit()` requested, kept referenced in `_ORPHANED_THREADS` and unparented, since
destroying a running QThread aborts the process); the next open makes a new thread. The same applies
when `_stop_worker()`'s 3 s wait fails.

**Real webcam (C920 plugged in again), Windows, Android13, Camera app:**

| | GUI thread per frame | converter thread per frame | fps |
|---|---|---|---|
| before (65faf31 camera.py) | 4.4 ms (22.9 fps run), 4.4 ms (14.4 fps run) | - | 22.9 / 14.4 |
| after | 0.06 ms (21.1 fps run), 0.06 ms (14.5 fps run) | 4.5 / 4.4 ms | 21.1 / 14.5 |

(the C920 picks its frame rate from the light, hence the two pairs). No null pictures and no fallback
in any run, the preview shows the picture (screenshot kept in `work/evidence/backlog-a/`), at most 3
frames dropped for "converter busy" per 25 s. A 251 s stream ended by closing the player with Shut
down: camera closed, worker stopped, no QThread abort, `guest sync done`. In-process with the real
camera and a fake QEMU (`camera_real_worker.txt`): 0.050 ms GUI / 4.3 ms converter per frame, no
nulls; one conversion made to hang 3 s -> "could not be converted (stuck for 2 s)", camera closed,
the thread orphaned and finished afterwards, `stop()` returned at once. Selftest
`check_camera_worker` covers the null fallback and the stuck path with fake frames.

### 10af.11 Review round: bounds of the tar stream, worker cut-off, exit

The extractor kept every path inside its folder; what the guest could still do was size and time:
- **Sparse members** passed `isreg()` and `extractfile()` wrote their claimed size (a 2.5 KB
  stream made a 300 MB file). Only REGTYPE/AREGTYPE/CONTTYPE that are not sparse are written now;
  the rest is skipped.
- **Completeness.** A stream cut at a header boundary looked like a finished archive and reported
  success with files missing. The guest's shell now ends the stream with `OST_TAR_END <tar exit
  status> <unreadable count>`; without that line the item fails ("the copy was cut short"); a
  non-zero status is accepted only with unreadable entries counted (tar exits 1 after "Permission
  denied"; checked live on Android13 and Android 7: `1 unreadable entry`).
- **Bounds** (`_TarStream`): bytes up to the free space of the temp folder's volume minus 256 MiB;
  the temp folder now sits on the destination's volume (`.openstacks-export-*` inside it, removed
  after each item, place() is a rename); a watchdog kills the adb process after 60 s without a byte
  or when `cancel` is set (the read then ends); at most 64 KiB read after the archive while looking
  for the end marker; `tf.members` cleared per entry and at most 500000 entries; GNU long-name and
  pax headers above 1 MiB are refused before tarfile reads them (TarInfo subclass); the OST_NO_TAR
  check reads until 10 bytes or EOF. The drag-out fetch can be cancelled (Esc on Windows) and stops
  after 120 s.
- **Per-entry errors** (a case collision is PermissionError on Windows, a path Windows cannot hold
  is EINVAL/ENOENT) skip that entry and delete a partial file; a full disk or a cut stream fails the
  item.

Also: before a stuck camera worker is orphaned, `_job` and its `done` are disconnected, so a
reopened camera never queues frames to it and its late result cannot touch the new worker's count
(the selftest fails without this). Closing the manager joins its parallel shutdowns for
`SHUTDOWN_ALL_WAIT` (47 s, from the sync/quit/exit constants), then kills any QEMU it launched that
is still there. `qemu_device_props` returns "" when the probe exits non-zero (an error text is not
an answer).

**Tests.** New selftest `check_export_tar_bounds` (from the reviewers' PoCs): sparse bomb skipped
(2 bytes written), boundary cut and missing marker fail, junk after the archive fails after < 1 MiB
read, status 1 fails without and succeeds with unreadable entries, an endless stream stops at the
entry cap, a silent one at the watchdog (1 s in the test), the free-space bound, a 2 GB long-name
header refused, a 300-case mutation fuzz with end markers (198 ok, 102 OSError, nothing else, nothing
outside). The PoC scripts with the new marker: traversal, links, case collision, duplicate root,
long paths all contained; truncations and the sparse bomb as above. Live: 500 files from Android13
in 0.3 s, identical; hostile folder on Android13 and Android 7 as in 10af.9.

## 10ag. Backlog batch B (home rotation, camera rotation, window size, wheel, VNC rotation, VNC clipboard)

Display/UX BACKLOG items, one commit each on `backlog-b` (stacked on `backlog-a`). Evidence in
`work/evidence/backlog-b/`.

### 10ag.1 Home screen back to its rotation after a portrait app

**Cause, measured** (spec `docs/re/home_rotation_spec.md` section 3, on Android13 and Pie64). BlueStacks'
WindowManager hook turns the launcher's unspecified orientation into the *locked user rotation*,
so the home screen only snaps back while the rotation mode is locked (case (a) of the spec).
Apps switch it to free: launching CPU-Z on Android13 or the Dinosaur Unity game on Pie64 set
`accelerometer_rotation=1` (`USER_ROTATION_FREE`; which component writes it was not traced). In free
mode BlueStacks' rotation code keeps the last rotation, so after a portrait app (Settings forced
portrait through `/data/downloads/.app.settings` `com.android.settings;small` on Android13, the
portrait Dinosaur game on Pie64) Lawnchair stayed at `mRotation=1` with `mLastOrientation=-1`.
With the mode locked at 0 the same sequence came back landscape by itself (Android13), so case
(c) (a launcher orientation the hook does not normalize) does not apply to Lawnchair.
HD-Player does nothing when the launcher returns; its Rotate button sends gcall 0x3ed.

**Fix** (`openstacks/rotation.py`, `HomeRotation`): the controls session's 1.5 s adb poll now also
emits package + rotation of the same poll (`PackageWatch.polled`) and the guest's HOME package
(`cmd package resolve-activity`, once). When the launcher comes back to the front and the display
is not at the home rotation, the front-end sends `g 1005 <home>` = gcall 0x3ed
SetPreferredOrientation: the guest locks the mode at that rotation and re-evaluates
(`setBstProposedRotation`). Once per launcher activation, within 6 s of it; if the rotation is
still wrong 1.5 s after the send (the lock already held that rotation, so nothing was
re-evaluated), one flip away and back. The Rotate button sends the same gcall instead of two adb
`settings put` (adb stays the fallback when the controls channel is closed); pressed while the
launcher is in front it also sets the home rotation, so a deliberately portrait home screen stays
portrait. The home rotation starts at 0 (the panel's natural orientation, also for 720x1280
instances) and is not saved. Skipped on Nougat images (Lawnchair 1.2 is portrait-only, 10r).
The VNC display runs the same poll and channel without a controls engine (10ag.6).

**Verified** (`work/evidence/backlog-b/rot_*.png`): Android13 CPU-Z (mode free) -> Settings
(portrait) -> Home: landscape 2 s later, mode locked, `g 1005 0` sent once; Rotate on the home
screen -> portrait home, CPU-Z -> Home stays portrait (no send), Rotate again -> landscape. Pie64:
with the fix disabled Dinosaur -> Home stays portrait (free mode, rotation 1); enabled, landscape
within a second. A boot whose Lawnchair came up portrait (the 10o case) was put back too. Selftest
`check_home_rotation`. Not checked: Android 11 (same hook as 13 per the spec), Linux (no
platform code involved).

### 10ag.2 Camera picture upright in portrait

The guest's cameras report sensor orientation 0 (`*_camera_orient` stay 0, `dumpsys media.camera`:
both `Orientation: 0`), so a camera app turns its preview by the display rotation, as it would on a
tablet whose sensor turned with the screen. The host webcam does not turn: in portrait the picture
was a quarter turn off, which the first attempt here (turning *with* the rotation) made a half turn.
`CameraBridge` now reads the pane's display rotation for every frame and `convert_frame` turns the
frame against it (`frame_angle`: rotation 1 -> 270 degrees clockwise) before the centre crop and
scale, so the guest gets what a sensor fixed to the rotated screen would see (a landscape 1280x720
frame becomes 720x1280, then a 4:3 or 16:9 crop of its middle, like HD-Player's crop-rotate). A
rotation while an app streams applies from the next frame.

**Front and back alike.** The BACKLOG expected opposite directions per facing because QEMU mirrors
the back camera after the front-end's transform. It does, but the app's own compensation also runs
the other way for a back camera (Camera API: back `(orientation - degrees)`, front `(orientation +
degrees)` then mirrored), and the two reversals cancel. Measured: front camera with a clockwise turn
was upside down, counter-clockwise upright; the back camera the same. A `mirror` line from QEMU to
tell the facing was written and removed again as unnecessary.

**Verified** with the C920 on Android13, AOSP Camera (`com.android.camera2`), front (camera 1,
`mirror=0`) and back (camera 0, `mirror=1`), landscape and portrait via the Rotate button: the window,
blinds and table are upright and on the same side in all four (screenshots in
`work/evidence/backlog-b/cam_a13_*.png`, kept local: they show the room). Selftest
`check_camera_rotation` (a frame with a marked corner, 640x480 guest at rotation 1). Not verified:
rotations 2 and 3 (the Rotate button toggles 0/1; apps asking for reverse orientations would give
them), other camera apps, Linux (same Python path).

### 10ag.3 Player window: aspect while resizing, size and position per instance

**Aspect by hand.** The player window only fitted the guest's aspect when a tab opened, rotated or
came to the front; dragging an edge grew letterbox strips. `PlayerWindow.nativeEvent` now answers
`WM_SIZING` like the pop-out window does (10v), with the chrome around the Android screen (instance
tabs, the Screen/Console tab bar, side bar, status bar, measured each time, so an attached controls
editor counts too) passed to `_keep_aspect` as extra frame. The side bar's buttons give the window a
minimum height (screen area 582 px at 16:9); a drag that would need less is now height-driven at that
minimum instead of being clipped by Windows (which used to break the aspect). The Console/Diagnostics/
Activity tabs' hint label set a 662 px minimum width, which pillarboxed every portrait screen; it may
now be cut (full text in its tooltip), minimum width 378. Linux has no `WM_SIZING`: 300 ms after a
hand resize the side the user changed least is brought in line (`_snap_aspect`).

**Memory per instance** (`openstacks/winstate.py`, `<conf dir>/windows.json`, gitignored; not
instances.conf, which is rewritten whole on each save): per instance name the frame's top-left corner,
the screen area's height and the maximized flag, saved 600 ms after the last move/resize and on close.
The height, not width x height: a rotation keeps the height (`fit_to_screen`), so a portrait close
restores the same height in landscape. Restored when the instance's tab opens (position too when it is
the window's first tab) and when its tab comes to the front (size only); without an entry the window is
fitted as before. Guard (`winstate.place`): the saved corner's title bar must lie on a current screen's
available area, else the window is centred on the primary screen; the window is capped to 90 % of the
screen it lands on and kept inside it. Coordinates are Qt's device-independent ones, so a scale change
keeps the logical size.

**Verified** (Windows, two monitors 2560x1080 + 1920x1080 at -1920, scale 100 %;
`work/evidence/backlog-b/winsize_*.png`): right-edge, bottom-edge and top-left-corner drags keep
16:9 (area ratios 1.7776-1.7789); shrinking below the minimum stops at 1035x582, still 16:9; Pie64
rotated to portrait fills 338x600 without pillarbox, a bottom-edge drag there keeps 0.562. Moved to the
second monitor, closed, reopened: back at x=-1508 (physical) on that monitor; an entry at
(6000, -3000) with height 2000 came back centred on the primary monitor at 1450x816. Two tabs with
different sizes (Android13 816, Pie64 600) switch sizes with the tab, the position stays. Selftest
`check_window_state`. Not verified: Linux (the snap path), mixed-DPI monitors (none attached),
restoring a maximized window.

### 10ag.4 Mouse wheel on the native display: scroll and Ctrl+wheel zoom

**What the guest offers.** bstinput takes touch frames only (type 2 on the older kernels, type 5
multi-touch on Android 13's); there is no scroll event. The only other pointer device is BlueStacks'
uinput "Bluestacks Mouse Device" (gcall 0x3f8 create, 0x3fd `SendMouseData(action, x, y, wheel)`,
NativeCursor), which would give real `ACTION_SCROLL` events but turns every click into a mouse click
and shows a pointer. BlueStacks itself scrolls with its Scroll control (a swipe at the cursor) and
zooms with MouseZoom (two fingers, Ctrl), kmm_controls.md 3.13/3.14. Decision: the same, as touch
gestures, for every app where the game controls scheme does not use the wheel.

**QEMU.** The wheel already reached the front-end as `W <delta> <vx> <vy>` when it captured
`OST_BTN_WHEEL`, else it was dropped. The line now has a 4th field with `OST_WHEEL_CTRL` (1),
`_SHIFT` (2) and `_HORIZ` (4): Win32 from `GET_KEYSTATE_WPARAM`, plus `WM_MOUSEHWHEEL` (tilt,
+ = right); X11 from the button event's state, plus buttons 6/7 (horizontal). An older front-end
reads the first three fields as before.

**Front-end** (`controls/wheel.py`, `WheelGestures`, run by the controls engine's 16 ms tick): the
engine always captures the wheel now; it goes to the scheme as before when an active control binds
`MouseWheelUp/Down` (Scroll, MouseZoom, SmartScroll, NativeCursor, a key), else to the gestures:
- wheel: one finger (a free engine contact, 1..15) at the cursor moves 12 % of the view per notch at
  350 %/s (wheel down = finger up = content down), further notches extend the same swipe, and the
  finger rests 100 ms before lifting so Android sees no fling: the content stops where the wheel
  did (one notch up then one down came back to the identical frame). Near an edge the swipe starts
  further in. Shift+wheel and a horizontal wheel swipe sideways.
- Ctrl+wheel: two fingers 45 % of the view width apart around the cursor spread (wheel up = zoom in)
  or pinch by 8 % per notch at 120 %/s, never closer than 30 %, and lift 250 ms after the last notch.
  Android's `ScaleGestureDetector` ignores spans below `config_minScalingSpan` (27 mm, about 255 px
  at 240 dpi): the first version (20 % apart, down to 6 %) zoomed in but never out.
Ctrl itself still reaches the guest (no app reacted to it during the tests). Multi-touch mode
(BlueStacks' right-button "multi-touch" tool) is not done: the side bar button stays a stub.

**Verified** on Android13 with real wheel input (SendInput) on the embedded screen
(`work/evidence/backlog-b/wheel_*.png`, `zoom_*.png`): Settings > All apps scrolled 3 notches down,
6 down, 3 up (the list went back to the top); Gallery (`com.android.gallery3d`) on a pushed grid
image: Ctrl+4 notches up zoomed in about 4x, Ctrl+2 and 2 more down zoomed out step by step, Ctrl+3
up in again; Shift+wheel panned the zoomed image sideways; `getevent` shows one tracking id per
swipe, two for a pinch. Selftest `check_wheel_gestures`. The Linux QEMU build compiles (OpenStacksDev,
`build_linux_1.log`); X11 wheel modifiers and buttons 6/7 were not run live. Chrome was not used
(first-run screens); a horizontal tilt wheel was not available (the code path is the Shift one with
the sign reversed, covered by the selftest).

### 10ag.5 VNC display follows the rotation

With `display=vnc` the console is the renderer's readback, which is the unrotated panel: a portrait
app showed sideways in the player and in any VNC viewer, and clicks landed where the panel, not the
picture, had them.

**QEMU.** `pga_con_tick` (bst_pgaipc) turns the frame while copying it into the console surface, by
the guest's rotation (`gr_render_orientation()`, the value hcall 7 / the front-end's `o` line set):
the console is h x w for rotations 1 and 3, each console pixel taken from the panel pixel that
`gr_view_to_panel` maps pointer coordinates to, so picture and input use one map. A rotation alone
(no new frame) redraws too. QEMU's VNC server sends the new size as DesktopSize. Pointer input from a
console UI now arrives in turned coordinates: bstvmsg's touch handler maps an absolute event whose
`src` is a console (VNC passes its console; the native window posts with `NULL` and already sends
panel coordinates) through `gr_view_to_panel`.

**Front-end.** `RfbClient` never handled DesktopSize: it compared the signed encoding with
`0xFFFFFF21` and took the new size from the rectangle's x/y; the first resize dropped the connection
(error "unexpected encoding -223"). Fixed (signed -223, size from w/h; LastRect is -224).
`VncDisplay` derives the rotation from the frame (portrait frame of a landscape panel = 1, or 3 when
an `O` line says so, 10ag.6) and reports changes, so the window fits the new aspect, the Rotate
button toggles from the right state and the camera turns its frames (10ag.2) in VNC mode too. The
adb input bridge (`input tap` takes rotated coordinates) is right now as well.

**Verified** on Android13 switched to `display=vnc` for the test (in memory, never saved): Rotate ->
the player shows the home screen upright in a portrait window, a click on the Play Store icon opened
it; `user_rotation 3` -> upright, the same click opened it; back to landscape at 1600x900. A raw VNC
grab (`work/vncgrab.py`) gives 900x1600 upright (`vnc_a13_*.png`). Selftest `check_vnc_rotation`
(DesktopSize through a socket pair, the display's rotation logic). Linux: the QEMU change is
platform-independent and compiles in OpenStacksDev; not run there.

### 10ag.6 Clipboard (and gcall 0x3ed) in VNC display mode

The clipboard bridge (10ae) rides the controls channel, which only the native display's controls
session opened, so `display=vnc` had no clipboard. **Decision: open the same controls channel in VNC
mode** rather than use VNC's ServerCutText/ClientCutText. The VNC port takes any local client without
a password (QEMU's `-vnc` has no auth here), so a clipboard on it would hand the guest's copies to
every local process; the controls channel needs the per-launch token (10af.4), and the bridge keeps
every 10ae rule unchanged: host text only to the instance in front (VNC: the player window/tab is
active), Android text applied only while in front or 2 s after, newest text only, password-manager
flags honoured, lengths only in the logs. QEMU already listens on the channel whatever the display.

`PlayerPane` in VNC mode now makes an `InputChannel` (token from the instance's tokenfile) and gives it
to `ClipboardBridge`; no game controls engine. The same channel carries the rest that does not need
the native window: QEMU's `O` lines tell the VNC display rotation 1 from 3 (10ag.5), the Rotate
button sends gcall 0x3ed instead of adb, and a `PackageWatch` + `HomeRotation` bring the home screen
back to its rotation (10ag.1) in VNC mode too.

**Verified** on Android13 with `display=vnc` (in memory for the test, never saved;
`work/evidence/backlog-b/vnc_clipboard_android13.txt`; the user's Windows clipboard text was saved
to a file beforehand and put back afterwards, never printed): QEMU logged `game controls connected
(authenticated)` and `clipboard mode 3`; host -> Android while the player was active (ASCII, accents,
CJK, emoji): arrived; copied while the manager window was active: not sent, sent when the player came
back to the front; Android -> host (`usercopy` label, accents + emoji): arrived; a copy with the
Windows exclude flag stayed on the host. The qemu log has `clipboard to guest len=...` / `hcal 18
SetClipboardText len=...` lines only; no test string in any log. Rotate in VNC mode: `rotate: portrait
(gcall 0x3ed)`; home portrait by choice stayed portrait after Settings was turned landscape, landscape
again after a second Rotate. Not verified: Linux (same Python code), Pie64 in VNC mode.

### 10ag.7 Review fixes (wheel, rotation on connect, window, camera, VNC rotation)

- **Wheel** (`controls/wheel.py`): the swipe distance is the raw delta (`delta/120*AMP`), no
  per-event minimum, so a high-resolution wheel or a precision touchpad (many small deltas) scrolls
  what it should (12 events of 10 = 11 % + the 2 % start floor, not 48 %); the 2 % floor applies only
  when a gesture starts. A swipe that reaches the 2/98 % edge while the wheel keeps going rests,
  lifts and the next one starts from the cursor with the leftover (`pending`), instead of stalling until
  the wheel pauses. The engine leaves the wheel alone while the pointer is locked (aiming Pan) or a
  Pan / exclusive touch is active, so shooter schemes without a wheel binding get no stray swipes.
- **Launcher list** (`rotation.py`): the guest's HOME resolution `android` (the ResolverActivity when
  several launchers exist) is not taken as a launcher, which would have rotated over a portrait
  app's chooser dialogs.
- **Rotation on connect** (`bst_vmsg.c`, `ost_input_opened`): QEMU sends `O <rot>` with the first
  `F` line, so a front-end that connects while the guest is at rotation 3 (VNC mode) does not read 1
  from the portrait frame. Verified: guest at rotation 3, a raw authenticated connection received
  `F 0`, `O 3`, `N ...`.
- **Rotate on Nougat** uses gcall 0x3ed like the other images: tested on Android7 in Settings, 0 -> 1
  -> 0 -> 1 -> 0 (dumpsys display rotation after each press), so no adb fallback is needed there.
- **Player window**: `_keep_aspect` sets the top (top-edge drags) or bottom for the minimum-height
  case, and the window's minimum width counts as a minimum height at the guest's aspect (portrait
  is not pillarboxed by it); the geometry saved is the one of the instance that was resized, not the
  tab in front when the timer fires; a maximized entry sets the normal geometry before
  `showMaximized()`; restore retries stop when the pane or window is gone.
- **Camera** `convert_frame` crops in source coordinates, then turns the kept part (selftest: equal
  to turn-then-crop for 0/90/180/270). **VNC console** (`pga_con_tick`): the rotation switch is
  outside the pixel loops, rotations 1 and 3 copy in 32x32 tiles.
- Selftest: clamp inside the screen, fine deltas, edge continuation, crop equivalence; `--smoke`
  imports `rotation`, `winstate`, `controls.wheel`.
- **Live** (Android13, native, real wheel input): Settings > All apps 3 notches down scrolled the
  list as before, 3 up came back to the top; Gallery on a grid image: Ctrl+4 notches up zoomed in,
  Ctrl+4 down back to the fitted size (`work/evidence/backlog-b/fix_*.png`).

### 10ag.8 Review round 2 (wheel edge, input order, window)

- **Wheel edge continuation**: a notch that does not move the clamped target no longer restarts the
  rest timer, so a fast spin (notches under 100 ms apart) lifts at the edge and goes on from the
  cursor; the swipe after it carries the remainder instead of dropping it (`pending`, capped at 300 %).
  40 notches at 50 ms: asked 480 %, moved 480 % in 8 swipes (selftest, before 144 %). The engine
  resets the wheel gestures when the pointer lock, a Pan or an exclusive touch engages.
- **Window**: a tab change saves the pending geometry for the tab that was in front first;
  `_keep_aspect`'s minimum height is capped to the desktop.
- **Input order (QEMU)**: `gr_input_post` used one `aio_bh_schedule_oneshot` per event. In QEMU 11.1
  `util/async.c` bottom halves run newest first (`aio_bh_enqueue` inserts at the list head,
  `aio_bh_poll` takes the whole list and dequeues from the head), so events posted from the UI
  thread between two main-loop polls ran reversed (key up before down, `F 0`/`F 1` and `O` lines
  swapped). Now a mutex-protected FIFO is drained by one BH (scheduled while the queue is not
  empty); the X11 code posts through the same function. No automated test: the producer is the
  Win32/X11 UI thread. Live on Android13 (Settings search field, 45 keys down+up back to back with
  `keybd_event`): the text came out right and in order 4 of 5 times (the first run, right after
  the window was clicked, lost the last 5 characters; 4 runs later, including three of the same
  sentence, were complete), `dumpsys input` showed no keys down after the bursts, and 30 rapid
  clicks left no touch down.

### 10ag.9 Keys lost in a fast burst: the PS/2 queue (pre-existing)

**Cause.** The guest's PS/2 keyboard has a 16 byte output queue (`hw/input/ps2.c`
`PS2_QUEUE_SIZE`); `ps2_queue()` drops silently when it is full. One pass of `gr_input_drain` ran
every queued event under the BQL, so the vCPU could not read port 0x60 meanwhile: a burst of more
than 16 key bytes lost its tail (the first run of 10ag.8: "...a laz"), and a lost key-up left the key
auto-repeating (`g_heldQnum` already thought it released).
**Measured** (HMP `trace-event ps2_put_keycode on` / `ps2_read_data on`, log backend; 117 characters
typed back to back with `keybd_event`, `work/evidence/backlog-b/ps2_trace_before_qemu.log`,
`ps2_getevent_before.txt`, `ps2_before.png`): 351 bytes offered to the queue, 138 read by the guest
and 138 key events in `getevent`; the text stopped after "...we type mo".
**Fix** (`gr_render.c`): a key event waits at the head of the FIFO while the keyboard's queue holds
more than 8 bytes (`object_resolve_path_type("", TYPE_PS2_KBD_DEVICE)`, `queue.count`); the drain
goes on from a 1 ms timer. Everything behind it waits too, so the order of all event kinds is kept.
A pass handles at most the events queued when it began, then continues from a new bottom half.
The image-detection `T` / `I r` lines (they also used one newest-first BH each) go through the same
FIFO (kind 8). Not covered: `gr_release_all_keys` (focus loss) can still send more than 16 bytes at
once when many keys are held.
**Verified** (Android13, Settings search field, a mixed-case 117 character sentence, 450 key bytes
offered, Shift-heavy): three runs, each after a fresh click on the window: 450 put, 300 read (set 2
break = 2 bytes put, 1 translated byte read: 150 key presses x 2), all text typed and in order
(`ps2_after_strip.png`), `dumpsys input`: no key down.

## 10ah. Backlog batch C (host-call privacy and answers, gcal commands, guest-agent import)

Guest-integration BACKLOG items, one commit each on `backlog-c` (stacked on `backlog-b`). Specs
from the static analysis behind this batch are `docs/re/hcalls_spec.md` and
`docs/re/gcal_commands_spec.md`. Evidence in `work/evidence/backlog-c/`.

### 10ah.1 Host-call payloads are no longer logged

`bst_vmsg.c` printed, for every hcall, the first two payload words (`d3=`, `tail=`) and, for the
methods it rejected, a printable dump of the payload. On Android 13 hcall 20
(`OnGoogleLoginCompleted`) and 23 (`GoogleAccountListUpdated`) carry the signed-in Google
account's e-mail, hcall 28 the advertising id, hcall 6 the installed-app list, hcall 10 the app in
front, so `logs/<name>.qemu.log` held them in clear. Now the log has the method id, its name
(`bst_hcall_names`, from `docs/re/hcalls_spec.md`) and the lengths (`msglen`, `bufLen`), nothing
else. `OST_HCALL_DEBUG_PAYLOADS=1` in QEMU's environment (not the front-end's) brings the old
words and dump back for RE work; it is documented in the source as sensitive, and hcall 18
(clipboard) and 28 (ad id) stay out of it. Not changed: the `notification` line of hcall 44, which
the player reads from the log on purpose (`notify.py`) and which holds notification text.
Existing logs were not scrubbed; the ones with account lines are listed in the batch report.

### 10ah.2 Unanswered host calls: default answer, GetTimeInfo, GetDeveloperMode

Spec: `docs/re/hcalls_spec.md` (every method per image, how the guest reads the reply, what
HD-Player answers). The finding behind BACKLOG's list (3, 5, 6, 8, 10, 62): nearly every method
reads one u32 status at out+0, but the generic reject wrote at `out + in[8]`, which for most
methods is the first *argument*, so out+0 stayed whatever the connection's last reply left (how
IsAppLaunchAllowed and Android 13's su broke). Only 5 and 68 could change guest state.

* **Default answer**: u32 0 at out+0 and out+4 for every method without its own handler
  (HD-Player's handlers all return 0, `hcallDecode` 0x1402ddf20), guarded by `out_size >= 8`. The
  poll word is never set to 2 (the guest ioctl would fail and `xdbgBreak()` kills
  system_server). The first call of each id logs `hcal <id> (<name>) answered 0`, nothing more.
* **68** GetDeveloperMode: value at out+0 *and* status 0 at out+4 (the guest wants both).
* **5** GetTimeInfo. Nougat/Pie/Rvc (`[5][0x14][8][tzlen][tzlen]`): UTC msecs at out+0, the host's
  IANA zone at out+8, status at out+8+tzlen; with no zone known (or one that does not fit
  `tzlen`) time 0 and status 1, so the guest keeps its clock and zone instead of deciding by a stale
  word. The request is copied once and bounds-checked without wraparound
  (`tzlen <= out_size - 16`). Tiramisu (`[5][8]`) only wants status 0; the time reaches it as gcall
  0x3fe `{q msecs, s zone}`. The zone comes from the front-end: new controls line
  `zone <IANA id>`, from `QTimeZone.systemTimeZoneId()`, which is already IANA on Windows (no
  mapping table; `tzlocal` not needed). `GuestLink` (new `guestlink.py`) sends it at connect and
  re-reads it every 60 s; QEMU pushes 0x3fe (no-argument form on Nougat/Pie/Rvc, where the guest
  asks back with hcall 5) when the zone changes or when a hcall 5 had to be answered without one.
  The guest applies the zone only while `auto_time_zone` is 1 (the SettingsProvider default on
  all four images). The old wording `tz` for the line does not work: QEMU's `switch` takes `t`
  lines first (touch down).
* **`gmax <n>`**: the highest gcall opcode of the image (0x412, Tiramisu 0x41b), sent by the
  front-end; QEMU's `g` line used a fixed 0x412. `g 1022` (0x3fe) now always goes through the
  per-image time sync.
* **Forwarded**: 26 OpenUrl, 35, 38, 39, 40, 42, 49, 54, 62 (code 10 only), 69, 70, 71 go to the
  front-end as `H <id> <base64 of the message after its header>` (copied once, 4 KiB cap, never
  logged); `GuestLink` decodes them (`decode_h`, `read_strings`: every length checked against what
  is there). The completions are for 10ah.3/10ah.4. **26** is used: it opens a URL in the user's
  default browser only for an http/https URL without credentials or whitespace, after a confirmation
  box that names the instance and the address (Cancel is the default; see 10ah.5 for the rules
  that keep an app from flooding the user, the log or the status bar). 9 (text-edit mode) and 10 (top activity) are not
  forwarded: nothing in the player consumes them (10 would help a launcher; the activity is looked
  up over adb instead).

**Verified** (Android13 and Pie64, `work/evidence/backlog-c/`): the guest's zone was GMT before, with
the host at America/New_York: after boot Pie64 `persist.sys.timezone` = `bst.host_timezone` =
America/New_York and `date` shows EST; Android13 `persist.sys.timezone` America/New_York, `date`
EST (the Tiramisu path through gcall 0x3fe); `su -c id` on Android13 still gives uid 0; boot, adb
and the launcher unchanged; hcall 20 on Android13 is answered 0 and no longer printed. The
confirmation box: `open_url_prompt.png` (a synthetic `H 26` line into a running pane; Cancel
leaves the browser alone). Selftest `check_guestlink_helpers`. Not checked: an end-to-end
hcall 26 from a guest app (it needs an app that sets `openOnHostBrowser`), Android 11 and 7.

### 10ah.3 Host -> guest commands (`gm`): open URL, install without adb, launch/stop, language

Spec: `docs/re/gcal_commands_spec.md`. QEMU gets a typed gcall line, `gm <op> <tok>...` with
`i<u32>`, `q<u64>` and `s<base64>` tokens, which `ost_gcal_typed` turns into the exact message
HD-Player's encoder writes (`{op, total, fields}`, a string as `u32 len+1, bytes, NUL`). It refuses
the whole line on a bad token or number, a NUL inside a string, a message over the guest's 4 KiB
copy, an opcode outside the image's range (`gmax <n>`, sent by the front-end: 0x412, Tiramisu
0x41b) and the three opcodes nobody should send (0x3e8/0x3e9 wipe Play/GMS data, 0x3f9 has its own
line, 0x402 is internal). The log says `gm op=0x.. total=N`, never the strings (URLs, paths). 0x3ed
and 0x3fe join the "latest replaces the queued one" set.

Front-end (`GuestLink` in `guestlink.py`, one per pane; no new rail button, the rail is at its
height limit [10ag.3]):

* **Open a URL in Android**: Ctrl+L or right-click the tab, a URL dropped on the player window
  (a link dragged from a browser). http/https only (the guest would open any scheme, `intent:`
  included); gcall 0x3f4. A drop does not ask, the user just did it.
* **Install an APK without adb**: `PlayerPane.install_apk` with one `.apk`, a share configured
  and mounted and the controls channel open copies it (a real copy) into a staging folder of the
  share (`transfer.stage_apk`, the existing `SharedFolder.stage()`: mount check, sweep of stale
  staging folders, heartbeat) and sends gcall 0x3ef with a fresh attempt id; the guest's answer
  (hcall 38: status, error, package) is matched by that id and shown in the status bar and the
  Activity log; the staging folder is removed in every case. The guest's agent also drops the app
  icon as `<package>.png` in the share root; that exact file is deleted (a plain file written since
  the install started, three tries up to 6 s, the package name comes from the guest and is
  checked). Several files (base + splits), no share, a share the guest has not mounted or a closed
  channel use adb as before; so does a share failure (the reason is logged).
* **Launch / force-stop by package**: Ctrl+Shift+L or the tab menu; the launcher activity comes
  from `cmd package resolve-activity` over adb and is sent fully qualified (the short `.Main`
  form fails with status -1 in the guest); stop is gcall 0x409. Completions (hcall 40, 49) show
  the status. Package names are checked (`PKG_RE`) before anything is sent.
* **Language from the global `locale` setting**: after each boot, `apply_locale` compares it with
  a marker (`logs/<name>.locale`: the language last applied + the creation time of the instance's
  /data disk) and sends gcall 0x3ea when they differ; the guest answers hcall 35. A setting that
  has always been the default (en-US, no marker) is only recorded, so a language the user chose
  inside Android is not undone on every boot; a re-created /data disk is treated as new. The
  tag must be `ll-CC` or `ll-Ssss-CC` (`normalize_locale`; the guest throws without the dash). The
  Settings dialog has no field for `locale` (it is an `instances.conf` key), so this is the only
  way it takes effect.

**Verified** on Android13 and Pie64 (shared folder pointed in memory at a scratch folder, instance
settings untouched; `work/evidence/backlog-c/`): `padtest.apk` installed by the guest through the
share on both ("installed as org.openstacks.padtest (by the guest, ...)", the share root empty
afterwards), the adb fallback used by Android13 while its channel was still connecting, the
page `https://example.com` in Chrome (`open_url_Pie64.png`), launch (status 0 on both) and force-stop
of an app, `de-DE` then back to `en-US` in `persist.sys.locale` on both with hcall 35 status 0.
Selftest `check_guestlink_commands` (the `gm` encoding against the spec's example, locale and
activity parsing, completion blobs). Not checked: Android 11 and 7, the drag-and-drop of a URL
and the tab menu by hand (the code paths they call are the ones above).

### 10ah.4 Import/Export through Android 13's own agent

Android 13's BstCommandProcessor has `agentImportFilesClbk` / `agentExportFilesClbk`
(gcall 0x419 / 0x41a, JSON, `docs/re/storage_spec.md` 5.2); the answer is hcall 70
`[s requestId][s resultJson]`, which `GuestLink` matches by request id (`agent_transfer`;
`agent_blocking` lets the transfer worker threads wait for it, the channel itself is only touched on
the GUI thread). `transfer.py` takes an optional `agent` callable (Tiramisu pane, controls channel
open, share staged; `PlayerPane._agent()`), used by Import (rail, drop), the Files window upload
and download:

* **Import**: the item is staged as before (a real copy in `Bst-<ms>-<hex>/<n>/`). The agent
  *overwrites* (`copyFile` opens the target for writing), so the free guest name ("x (1).jpg") is
  chosen first with the existing adb helper and the agent is told that exact name:
  `{"sharedDir": <staging>, "guestDest": <dir>, "files": [{"src": "<n>/<name>", "dst": <free name>}]}`.
  One item per request (two items with the same name would otherwise both pick the same free
  name). After "success" the file's existence is checked; the media scan is still ours (the agent
  does none). A failure, no answer or a request over 3000 bytes of JSON falls back to the old
  `adb cp` from the share for that item (a half-written file under the reserved name is removed,
  files only), and from there to adb push.
* **Export**: the host creates `<staging>/<n>/`, the agent copies `{"sharedDir": <staging>,
  "hostDest": "", "files": [{"src": <absolute guest path>, "dst": "<n>/<name>"}]}`, the host then
  moves it out with `place()` (O_EXCL names, never overwriting) exactly as before. Names are
  checked with `host_name_ok` *before* anything is sent (a hostile name never reaches the agent);
  an agent failure goes to the adb pull.
* The existing rules hold: copies not links, staging folders removed in every case and swept
  when stale, names validated, every guest answer treated as data (`read_strings`, JSON that is
  not an object counts as no answer). Other images keep the share + adb route unchanged.

**Verified** on Android13 (`work/evidence/backlog-c/`): importing a PNG, a text file and a folder
reports "imported 3 of 3 item(s) via guest agent", the PNG is in MediaStore under
`Pictures/OpenStacks/` and shows in the Gallery album OpenStacks (`import_agent_gallery_Android13.png`);
importing the same PNG again gave `ost_agent_test (1).png` next to the first (nothing overwritten);
exporting the PNG and the folder twice gave `x.png`, `x (2).png`, `folder_a`, `folder_a (2)`
with byte-identical content and an empty share afterwards. The adb route was untouched on Pie64.
Selftest `check_agent_transfer` (fake adb and agent: request contents, fallbacks, hostile names,
size limits, no overwrite). Not checked: a failing agent on a live guest (covered by the fake),
very large files (agent timeout 15 min per item), the Files window's buttons by hand.

### 10ah.5 Review round (links, rate limits, `gm`/`g` allow lists)

Opus review of 10ah.1-4, nothing above Low; all fixed here.

* **Links from Android (hcall 26)** (`guestlink.py`). Judged by `url_check`: http/https only; no
  credentials; no `%` or backslash in the authority and none anywhere in the address; no control,
  format (U+202E, U+200B), space (U+00A0) or unassigned characters anywhere; the host must agree
  between Python's parser and Qt's (so `%65vil`, `a.com\@evil` are refused), be at most 253
  characters with labels of at most 63, and non-ASCII hosts must be IDNA-encodable (shown and opened
  as punycode); a port of 0 is refused. A guest request is also refused when the host is loopback,
  private, link-local, multicast, `localhost`, a local-network name (`.local`, `.lan`,
  `.internal`...), a single-label name or a numeric form that is not a plain IP (`0x7f.1`,
  `2130706433`, `0177.0.0.1`); the user's own links (Ctrl+L, dropping a link) may go to localhost. The
  box shows the site (punycode, port) on its own line and the address below it with only the path
  cut, and has Open / Cancel (default) / "Never for this instance". It is opened with `open()`
  (non-blocking; before, `exec()` inside the socket's read handler stopped the whole controls channel)
  and the result of `QDesktopServices.openUrl` is checked before "opened" is said. New per-instance
  setting **Links from Android: Ask me each time / Never** (`guest_links` in instances.conf, Settings
  dialog); "Never" in the box sets it and saves. While a box is open further requests are dropped.
* **Rate limits.** Of all hcall 26 requests at most one is looked at per 5 s (a refused one counts
  too); a refusal is mentioned in the status bar at most every 30 s; `activity.append` allows 60
  lines per 10 s per instance and then writes one "N more lines were not logged" line.
* **Completion replies over 2 KiB** were dropped, leaving 600/900 s waits. QEMU forwards up to 4 KiB
  and sends `H <id> -` for a longer one; QEMU's refusals and queue drops of a `gm` request send
  `E <op>`. The front-end fails what waits for that op's completion at once (install, launch, stop,
  locale, agent). The gcal queue never drops a request with a completion any more: when full it
  evicts the oldest state/stream call (mouse, accelerometer, rotation, time sync, pointer flags), and
  refuses the new request if only requests are queued.
* **Allow lists.** `gm` takes 0x3ea, 0x3ef, 0x3f3, 0x3f4, 0x409, 0x419, 0x41a (what the front-end
  sends) instead of a deny list; the integer `g`/`a` line takes 0x3ed (rotation, `g 1005`), 0x3f8
  (native mouse, `g 1016`), 0x3fc (accelerometer), 0x3fd (mouse data, `g 1021`), 0x3fe (time sync) and
  0x40a (pointer, `g 1034`), the ones the controls engine and the rotation code send. The grammar moved
  to `qemu/hw/misc/ost_gcal_typed.h` (strict base64, no empty token: trailing and double spaces are
  refused, which also closes a read past the end of the line) and is tested by
  `qemu/tests/gcal_typed_test.c` (43 checks: examples from the spec, allow/range, grammar, exact
  4096-byte limit, number limits), run by the selftest.
* **Smaller**: a read-only share no longer takes the install-through-the-share route (the guest's
  agent writes an icon there); `OST_CONTROLS_DEBUG` prints `gm` lines redacted (op and size);
  `OST_HCALL_DEBUG_PAYLOADS` also excludes 20, 23, 32, 33 (account e-mails); the agent's `status`
  text is shown escaped and cut in the activity log.

**Verified** (selftest `check_guestlink_urls`, `check_guestlink_ratelimit`, `check_gcal_typed_c_test`,
the strengthened no-answer case of `check_agent_transfer`) and live on Android13 and Pie64
(`work/evidence/backlog-c/`): a link from a guest (an IDN address with a long path) opens the box
without stopping the controls channel (the harness kept answering while it was open), host as
`xn--pple-43d.com` on its own line (`open_url_prompt_v2.png`); "Never for this instance" sets
`guest_links=never` (the save was stubbed in the test, `instances.conf` untouched) and the next
request shows nothing; rotation through `g 1005 1` / `g 1005 0` still turns Android13 (mRotation
ROTATION_90, 900x1600, and back) with the allow list in place and disallowed `g` opcodes ignored;
install through the share, launch and agent import (`imported 1 of 1 ... via guest agent`) still
work. Not checked live: the `E <op>` / `H <id> -` paths against a real guest (selftest only), the
Settings dialog by eye.

### 10ah.6 Second review round (trailing dot, request tags, activity buckets)

* **Hosts** (`url_check`): the address check ran on the host *with* its trailing dot, so
  `http://127.0.0.1./`, `10.0.0.1.`, `169.254.169.254.` and `0.0.0.0.` passed. It now judges the bare
  host, refuses a trailing dot on an IP address, and uses "not globally routable" instead of a list of
  ranges (so 100.64/10 CGNAT, documentation, benchmarking and reserved ranges are out too); the IPv4
  inside `::a.b.c.d`, `::ffff:0:a.b.c.d`, NAT64 `64:ff9b::/96` and 6to4 `2002::/16` addresses is
  judged as well. The reviewer's PoC lists and these cases are in `check_guestlink_urls`. **Not
  caught**: a DNS name that resolves to a local address (`localtest.me`, `127.0.0.1.nip.io`) cannot
  be seen without resolving it (and resolving would be racy anyway); the box shows the name, in
  punycode, and the user decides.
* **Requests are matched by tag.** `E <op>` / `H <id> -` used to fail every waiting request of a
  kind, which shifted the in-order answers (launch #3 got #1's reply) and removed the staged APK of
  a sibling install the guest was still using. Now every request with a completion carries a tag
  (`gm <op> x<hex> ...`; the tag is not part of the message, `ost_gcal_typed.h`), QEMU answers a
  refusal or a queue drop with `E <op> <tag>` (not for an opcode that did not parse: `gm 1011x`),
  and the front-end fails exactly that request. `H <id> -` (a reply too long to forward) fails the
  waiter only when it is the only one of its kind; otherwise they are left to their timeouts. A
  timeout or an unreadable answer no longer removes the install staging folder (the guest may still
  read the APK; the stale-staging sweep takes it later); an answer, or a request QEMU never sent
  (`NOT_SENT`), does.
* **Queue**: `bst_vmsg_gcal_queue_clip` returns the queue's result (the "clipboard to guest" line was
  printed even for a refused entry); the dead `== 0x3f9` check is gone. When the queue is full of
  requests a state call (rotation, mouse button, accelerometer) can be refused; eviction now prefers
  motion (accelerometer values, mouse moves) over anything else, and when only button calls are
  queued the oldest goes, which can drop a mouse press or release (as before).
* **Activity log**: a lock around the rate-limit state, the dropped-line count is written when the
  window ends (a timer), and lines caused by the guest (`flash(..., guest=True)`: refused links,
  notifications) have their own bucket so they cannot hide the user's installs, imports and exports.

**Verified**: gcal_typed_test (52), selftest including the reviewer's PoCs (`check_guestlink_urls`,
`check_guestlink_ratelimit` with three launches and one refused, two installs, two agent requests),
and live on Android13: install through the share completed, and three launches sent back to back (an app, Chrome, a package that does not exist) each got their own result in order (0, 0, -1). Not checked live: the `E <op> <tag>` path against a real refusal (selftest only).

## 10ai. Backlog batch D (shared-folder links and read-only mount, rumble, bstaudio IRQ, AppImage QEMU copy)

Four BACKLOG items, one commit each on `backlog-c2` (stacked on `backlog-c`). Evidence in
`work/evidence/backlog-c2/`.

### 10ai.1 Shared folder: links that stay inside the share, and a read-only share mounted `ro`

(The resolution model below, "the final target counts", was replaced after review: see 10ai.5.)

**Links.** Host links (junctions, symlinks) were listed as symlinks (lstat) but READLINK answered
NOT_SUPPORTED, so the guest's `ls` printed "Protocol error" for every one. Now READLINK answers
for a link whose *final* target is inside the share, and nothing else changed: **no other call
ever follows a link.** The guest kernel resolves a symlink itself, one hop at a time (LOOKUP of the
link, READLINK, LOOKUP of what it said), so each hop goes through the same confined, handle-relative
walk as before; a chain, a loop or a link into the outside is judged hop by hop, and the guest's
own ELOOP limit handles loops. The junction-race design of 10ab is untouched: no path string is
reopened, and neither READLINK nor anything else opens a link target for I/O.

The answer is the relative path from the *link's directory* to the final target (`sub`,
`../hello.txt`, `.` for the directory itself, `../..` for the root from two levels down), because
that is what a guest kernel resolves against; "share-relative" would be wrong for a link in a
subdirectory and an absolute guest path would need the mount point. It is built from two
OS path names of opened objects (never from the link's own text), so `..` in a target, an
absolute target that happens to lie in the share, a target in a sibling folder named like the
share (`share2`) and a chain are all judged by where they really end up:
* **Windows** (`shfl_host_readlink`): the verified parent handle (10ab) is used; the link is
  opened relative to it without following (must be a link) and again *with* reparse following
  (`NtCreateFile` without `FILE_OPEN_REPARSE_POINT`, relative to the same handle, access
  `FILE_READ_ATTRIBUTES`); `GetFinalPathNameByHandleW` of the parent and of the followed handle
  must both be under the root's final path (exact component-wise prefix), else ACCESS_DENIED. A
  dangling link is FILE_NOT_FOUND, a loop ACCESS_DENIED. An answer equal to the entry's own name
  means it stopped being a link while we looked (CreateSymbolicLink makes a plain directory
  first) and is refused.
* **Linux**: the parent is walked as before (`O_PATH|O_NOFOLLOW`, any link on the way refused); the
  target is opened `openat(parent, name, O_PATH)` (links followed, no side effects on the target)
  and `/proc/self/fd/N` of the root, the parent and the target are compared. `openat2`
  `RESOLVE_BENEATH` was not used: it refuses every absolute link, including absolute targets that
  lie in the share (what `ln -s $PWD/x link` makes). Needs `/proc`; without it every link stays
  refused. The link's inode is re-checked after the open.
  A kernel quirk found with this: `openat(O_PATH)` of a symlink that is being replaced concurrently
  sometimes resolves to the parent directory or even `/` (a short reproduction: 28 of 546 685
  successful opens, `linux_kernel_symlink_swap_quirk.c/.txt`). That is why the answer is only
  ever trusted after the root-prefix check, and why the test accepts "." (inside) next to the
  real target for the link-flip race.

Answers are NUL-terminated and must fit the guest's buffer (BUFFER_OVERFLOW otherwise);
`shfl_rel_path` is shared by both hosts and unit-tested (prefix components, `ab` vs `a`, exact
fits).

**Read-only mount.** BlueStacks' `mountsf` mounts `BstSharedFolder` rw and retries `ro` only if
that fails; MAP_FOLDER does not carry the mount flags, so the device cannot see which one the
guest wants. Now the first MAP_FOLDER of a read-only share that is not mapped at all answers
`VERR_WRITE_PROTECT` (counted per share over all clients, armed again when the last mapping goes:
UNMAP, disconnect, device reset); the retry succeeds and the guest mounts `ro`. A missing host
folder does not use up the refusal. Side effects: a raw client (the probe) sees one refused MAP on
a share nothing has mapped yet; a second guest mount of an already mapped share is not refused and
can still be rw (writes fail with EROFS as before, the host decides). The retry exists on all four
images (the `mountsf` script is identical, md5 `09bd0834`).

**Tests.**
* `qemu/tests/shfl_host_test.c`: 137 checks on Windows/NTFS, 132 on Linux (ASan + UBSan), up from
  85/83. New: `shfl_rel_path` (12), READLINK for in-share directory/file links (junction, absolute
  and relative symlinks), `..` inside targets, links to the root itself (absolute, from the root
  and `../..` from two levels down), chains of 3 and 50, loops, a link to itself, dangling, outside
  links in every form (junction, directory/file symlink, relative `..`, 10 levels of `..`, a target
  that starts inside and climbs out, a chain ending outside, a sibling folder with the share's name
  as prefix), an outside link that leads back inside (the final target counts), non-links, the
  root, paths through an outside link, small buffers, and that open/opendir of an in-share link are
  still refused. Races: a link flipped inside/outside by a thread while it is read (8 s: about 13 000
  calls on Windows, 1.1 million on Linux, never an answer other than the inside target or a
  refusal, plus the in-share "." quirk above on Linux), and the directory holding the link swapped
  for a link to the outside (34 000 calls, 0 wrong answers). The selftest compiles the test with
  `-pthread` on Linux.
* `qemu/tests/shfl_probe.c` against a live Pie64 (raw HGCM as root, share with in-share and outside
  links): the outside links, the loop, `..` in a target and a link inside an outside link all
  refused; in-share answers `sub`, `hello.txt`, `../hello.txt`, `.`, `sub/inner.txt` (a 3-link
  chain); regular file/directory/root EINVAL; `..` and a drive letter in the request INVALID_NAME; a
  too-small buffer BUFFER_OVERFLOW; bad parameter counts and an unmapped root refused
  (`pie_probe_links.txt`). Through the guest VFS: `cat` through the chain and through `in_dirlink`,
  `ls in_root/in_root/sub`, `readlink -f`, a write through an in-share directory link landing in the
  real folder, outside links still "Protocol error" (`pie_links_live.txt`). With `shared_folder_ro`:
  the log shows the refused first MAP and the retry, `mount` says `ro`, `touch`/`>`/`rm` give
  "Read-only file system", reads and links work (`pie_readonly_mount.txt`).

**Not verified.** A Linux host live (the Windows QEMU was the live one; the Linux layer ran under
the unit test only); the exFAT stick (D: was not plugged in; exFAT has no reparse points, so the
new checks skip there anyway); reparse tags other than symlink/junction (OneDrive placeholders are
not name surrogates and count as files, as before); the other images with a read-only share (the
script is the same; Pie64 was the live image).

### 10ai.2 Gamepad rumble: the guest's Vibrator drives the pad (hcall 30)

**What HD-Player does** (REA on `HD-Player.exe` 5.21.550, `work/HD-Player.exe`): the earlier
notes said vibration was "driven by the controls engine". It is not; there are no vibration points
in a keymap (`kmm_controls.md` has none). The source is the guest's own Vibrator:
* `hcallOnVibrateClbk` (0x1402dc3e0, hcall 30, `[i ms][s package]`): when the player is running and
  both `bst.enable_gamepad_detection` and `bst.enable_gamepad_vibration` are set, it stores the
  duration and a timestamp (0x140442a60). Otherwise it does nothing; it always answers 0.
* A 16 ms loop (0x14043ec60) walks every pad: while `now - timestamp < duration` it sets both XInput
  motors to 0xFFFF (`XInputSetState` goes through the pad objects' vtable), after that to 0.
  So: **full strength, both motors, all pads, for the duration**. The package name is only logged.
* Guest side: `VibratorService.doVibratorOn` (Android 11 and 9: `bstSendVibrationToHost`, "Sending
  vibrate host call, Package : ... duration: ..."; sources in `work/re_backlog/svc_R`) calls it at
  the start of every one-shot or waveform step with that step's duration (`vibrate()`, i.e. from
  `Vibrator.vibrate()` in apps and games, also touch feedback when enabled). `cancel()` does not
  call the host (neither in HD-Player), so a cancelled long vibration runs out.

**What OpenStacks does.** QEMU forwards hcall 30 (`bst_hcall_forwarded`) as an `H 30 <base64>` line
(the package name stays on the token-protected controls channel and is not logged). The player
(`Player._on_vibrate`) parses the duration (`guestlink.vibrate_ms`), checks
`bst.enable_gamepad_vibration` in the props file the guest was started with
(`guestlink.props_flag`, default on; re-read at most every 5 s) and the instance's gamepad setting
not being "off", then `engine.vibrate(ms)` -> `Gamepads.rumble(ms)`: `SDL_GameControllerRumble` on
every open pad, both motors 0xFFFF, capped at 5 s (`RUMBLE_MAX_MS`; a 0 ms call stops it). Only the
tab that owns the pads rumbles (the one in front), as the pads only feed that tab's guest; hot-
plugged pads work like any other input. Not done: intensity (Android amplitude is ignored, as in
HD-Player), per-pad choice, a settings switch (the prop decides; it is always 1 unless the
user's own `bluestacks.conf` says otherwise).

**EV_FF on the guest device (confirmed not possible).** The guest controller is `bstinput`'s evdev
device made by the guest kernel module; its capability set is fixed by that module (no `EV_FF`,
`FF_*` bits, no `ff_effects_max`, nothing handles `EVIOCSFF`/`EVIOCRMFF` upload ioctls), so an
Android app using the input framework's force feedback (`InputDevice.getVibrator()`) finds no
vibrator. Changing it needs a rebuilt `bstinput.ko` for each of the four kernels (`modversions`
checked, BlueStacks' exact config unknown: 10ab, USB paragraph) and, even then, QEMU would need
a back channel for the effect play events. The Vibrator route covers what BlueStacks itself
supports.

**Which images.** Android 11 and Android 9 have the hook in `VibratorService` and were seen
calling the host live (`hcal 30 (OnVibrate) answered 0, forwarded`). Android 13's
`VibratorManagerService` has no BlueStacks code and no vibrator HAL (`cmd vibrator_manager list`:
"No vibrator found", every request `ignored_unsupported`), so Android 13 apps never rumble pads
(the Android 13 framework sources have no hcall 30 caller either, `hcalls_spec.md`). Android 7: not
checked (no shell command to vibrate, the service is odex-only).

**Test.** SDL's virtual joystick is created with `SDL_JoystickAttachVirtualEx` now (SDL 2.0.16+),
whose rumble callback records `(low, high)` per request; the test hook (`vpad_test.py`) adds
`rumbles` / `rumbles clear`. SDL starts a rumble with `(0xFFFF, 0xFFFF)` and sends `(0, 0)` when
the duration is over or it is cancelled. Selftest `check_gamepad_rumble`: payload parser
(malformed, truncated, > 2^31), the props switch, a 150 ms rumble gives `(65535, 65535)` and after
350 ms `(0, 0)`, `rumble(0)` stops at once, 10^9 ms is capped. Live (the real app, `OST_VIRTUAL_PAD`,
Android 11, muted): `cmd vibrator vibrate 700 com.android.shell` ->
`rumbles` = `65535,65535`, 1.2 s later `65535,65535 0,0` (`a11_vibrate_rumble.txt`); Pie64 forwarded
hcall 30 as well (`pie_vibrate.txt`); a vibration from a guest whose tab does not own the pad
produced no rumble. (A `cmd vibrator` call needs a real package as description on Android 11: the
description becomes the op package, and a made-up one is an AppOps error.)

**Not verified.** A physical pad (SDL maps XInput / DualShock / DualSense / Switch Pro rumble
itself; Linux needs the pad's force-feedback evdev node writable, Bluetooth DualSense rumble
depends on SDL's HIDAPI driver): needs the owner's hardware. Rumble from a real game (touch
feedback aside, none was run). The Pie64 tab did not take part in the ownership check (no pane
with controls was found for it in the harness), so Pie's rumble was verified only up to
the forwarded line.

### 10ai.3 bstaudio has an interrupt line to itself (the "Unknown cmd = 0" spam is gone)

**The problem.** bstaudio's guest ISR (`bstaudio.ko`) prints `bstaudio_isr Unknown cmd = 0` for
every interrupt on its line that is not its own (10m/10n): about 920 lines in 2 minutes on Android 13
(`a13_irq_before.txt`; the kernel cmdline's `loglevel=3` only hides them from the console).

**What the earlier fix got wrong.** Phase 76 pinned bstaudio to slot 0x0c and bstpgaipc to slot 5
on the theory "slot 12 -> IRQ 11, slot 5 -> IRQ 10". The guests show otherwise: on Android 13 and
Pie64 bstaudio sat on IRQ 10 with virtio-net and vboxguest, and IRQ 11 held bstvmsg, bstpgaipc and
bstcamera (`/proc/interrupts`, `/sys/bus/pci/devices/*/irq`). The facts:
* QEMU's i440FX wires INTx to PIRQ link `(slot - 1 + pin) & 3` (pin A = 0): `pci_slot_get_pirq`
  has the `- 1`.
* There are only two IRQ numbers for PCI devices on these guests (10 and 11, the ACPI PCI link
  driver's choices; 5 is never taken), so four links share two lines. SeaBIOS had programmed the
  PIIX3 routing registers (config 0x60..0x63) to `0b 0a 0b 0a`, links A, B, C, D = 11, 10, 11, 10;
  the old layout (slots 2, 3, 5, 6, 0x0c, 0x0d) therefore gave IRQ 10 to links B (virtio-net,
  vmmdev) and D (bstaudio), IRQ 11 to C (bstvmsg) and A (bstpgaipc, camera).
* But the kernel's ACPI link driver gives IRQs to the links in use, and which link gets which IRQ
  changes with the device set: a first try (bstaudio alone on D, bstvmsg on C, the rest on A) put
  C and D on the same IRQ 11 (`bstvmsg, bstaudio`). So the only robust thing to control is which
  devices share a *link*: with two links in use there are two IRQs.

**The fix** (`qemu_engine.py`, constants `SLOT_*`): bstaudio keeps slot 0x0c (link D) and no other
INTx device is on link D or any link but A: bstpgaipc 5, bstvmsg 9, camera 0x0d, virtio-net 0x11,
vmmdev 0x15 (slot - 1 = 0 mod 4), hvmem 4 (no INTx). virtio-net is now `-netdev user,...` +
`-device virtio-net-pci,...,addr=0x11` instead of `-nic` (which cannot take `addr`); same MAC and
`hostfwd`. Every device is pinned: an unpinned one takes the first free slot, 2 (link B), which
would be a third link (it was what bstvmsg got once virtio-net moved away). The guest drivers do
not care about their slot. Selftest `check_irq_slots`: every device pinned, no duplicate slot, one
link for all but bstaudio, none for bstaudio.

**Results** (muted instances, `work/evidence/backlog-c2/<image>_irq_after.txt`, run by
`irq_check.sh`):

| image | kernel | bstaudio IRQ | shared with | `Unknown cmd` lines | gateway/8.8.8.8 ping | playback |
|---|---|---|---|---|---|---|
| Android 13 | 5.15.119 | 11 | nothing | 0 (920 before) | 0% loss, 15 ms | 275 writes, IRQ 11: 0 -> 271 |
| Pie64 (9) | 4.19.195 | 11 | nothing | 0 | 0% loss | 134 writes, IRQ 11: 0 -> 129 |
| Android 11 | 4.19.195 | 11 | nothing | 0 | 0% loss | 156 writes, IRQ 11: 0 -> 152 |
| Android 7 | 4.9.95 | 11 | nothing | 0 | 0% loss | 133 writes, IRQ 11: 0 -> 129 |

IRQ 10 carries bstvmsg, bstpgaipc, bstcamera and vboxguest on all four. virtio-net is on
MSI-X (`virtio0-config/input/output`, IRQs 24-26) on all four now; before, Android 13 and Pie
used its INTx on IRQ 10 (reason not looked into: probably the kernel only enables MSI-X for the
device when it is not sharing a link it owns; it works the same).

Playback was checked without any sound: `app_process` runs a 20-line `AudioTrack` probe
(`work/play.dex`, stream music, 44.1 kHz stereo) that writes 3 s of digital silence; AudioFlinger's
`Total writes` / `Frames written` and bstaudio's own IRQ counter move (the new private line
counts exactly its period interrupts). The instances were muted too. Nougat needs a `--min-api 24`
dex (the 28 one aborts the runtime). No sound was played on the host.

**Not verified.** The 32-bit Nougat image (Nougat32, `bar2-64=off`), which was not booted (Android 7
here is the 64-bit one); gfxstream-heavy games for the interrupt load on IRQ 10 (it carries the
graphics interrupts together with vboxguest and the camera, all well-behaved sharers as in the
camera tests of 10ad); user configs with their own device lists (the slots are pinned per device
name, a custom order changes nothing); instances started by an older front-end keep their old slots
until restarted.

### 10ai.4 AppImage: QEMU runs from a copy outside the mount

**The gap.** 10ad's AppRun wait kept the AppImage mounted while a QEMU from it ran, which covers a
front-end crash, closing the app and a terminal's Ctrl+C, but not the runtime's own FUSE process
being killed or the session's processes being ended at logout: the mount goes, and QEMU dies with
SIGBUS on the first code page it had not touched.

**What it does now** (`frontend/openstacks/qemucopy.py`; Linux, packaged build only): the first time
the front-end needs QEMU's path (`GlobalSettings.resolved_qemu_path()`, so the engine, the checks
and the selftests all get it), the bundled `qemu/` folder (executable, `lib/`, `pc-bios/`, the open
renderer: 44 MB) is copied to `~/.cache/OpenStacks/qemu-<version>-<build id>/`
(`$XDG_CACHE_HOME`; `OPENSTACKS_CACHE`, or `OPENSTACKS_HOME/cache` when that is set, move it;
`OPENSTACKS_NO_QEMU_COPY=1` turns the whole thing off) and QEMU is started from there. Details:
* **Build id and manifest.** `packaging/assemble.py` writes `qemu/MANIFEST` (sha256, size, exec bit,
  path of the 115 files); the build id is the first 12 hex digits of its hash, so two builds with the
  same `__version__` (local and CI builds) never share a folder.
* **Atomic.** Copied into `.qemu-<name>.tmp-<pid>-<random>` next to the final folder, every source
  file hashed while it is read (a bundle that does not match its manifest is refused, nothing is
  left behind), the finished copy verified again, `.complete` written, then `rename()`d. Two
  front-ends racing both end with the same folder (the loser discards its copy).
* **Integrity.** An existing copy is verified (file list, sizes, exec bits, every sha256) the first
  time a process uses it (about 0.3 s), and thrown away and re-made when anything differs or is
  missing. The cache folder is `0700`; files are `0644`/`0755`.
* **Old versions go.** After a successful `ensure()` every other `qemu-*` folder is removed unless
  a process executes from it (`/proc/*/exe`) or it was used in the last 10 minutes (`.complete`'s
  mtime, touched by `ensure()`), and so are dead copiers' temporary folders. A QEMU running from an
  old copy keeps it (an updated front-end can adopt it, as before).
* **Failure.** No room (needs 2x + 64 MiB), a read-only cache, a corrupt bundle, a copy that does not
  start (`qemu --version` is run once per process: a `noexec` home or an SELinux denial): `ensure()` returns the
  bundled path and says why (`qemucopy.last_note`); QEMU then runs from the mount as before.
* The smoke test (`run_player.py --smoke`, which CI runs on the AppImage's AppDir) fails unless the
  copy was made.

**AppRun's wait stays**, unchanged in behaviour: it only waits for a QEMU whose executable is on
the mount, so with the copy it finds none and exits at once; without a copy (the fallback above) it
is still what keeps such a QEMU alive. Removing it would leave the fallback exposed to the old bug
for no gain.

**Checked** (WSL `OpenStacksDev`, AppImage `0.4.1-c2.test` built by `packaging/build_linux.sh` with
the cache, the FUSE mount from `--appimage-mount`; `appimage_test.txt`, `frozen_resolve.txt`):
* The AppImage's `--smoke` copies on the first run (whole run 1.0 s) and reuses the copy on the
  second (verified, not copied); the cache holds `qemu-0.4.1-3d244c5909b9/` with `MANIFEST` and
  `.complete`, 0700 parent.
* Control: a QEMU started from the mount (`-S`, QMP socket, `-device bstaudio`), then the runtime
  and its FUSE child SIGKILLed (mounts left: 0): the next QMP commands (`qom-list-types`,
  `query-qmp-schema`, `device-list-properties`...) end in `Bus error (core dumped)`. The same
  QEMU from the cache copy, killed-mount at the same moment, answers all ten commands and stays alive.
* AppRun with a QEMU from the copy running: the front-end's exit returns in 0.38 s, no "waiting"
  line. With a QEMU from the mount (started from `--appimage-mount`): "waiting for 1 running
  instance(s) started from this AppImage", it exits when that QEMU does.
* A 2-day-old extra copy is removed on the next run; the in-place source frozen-emulation
  (`sys.frozen`, the AppDir's executable) resolves QEMU to the cache path, sees the five OpenStacks
  devices through it (`-device help`), `checks.run()` has no problems, the opt-out env works.
* Selftest `check_qemucopy` (synthetic bundle, Windows and Linux): copy with exec bit, reuse, a
  damaged copy and a missing file re-made, a bundle file that no longer matches its manifest ->
  bundle used and nothing left in the cache, old copy and dead temporary folder removed, a recent
  copy kept, a copy a process runs from kept (Linux), two racing threads, `..` in the manifest refused.

**Not verified.** The Fedora laptop (not available): its real logout / `kill` of the runtime and the
SELinux labels of `~/.cache` and `noexec` homes: the `--version` start check falls back to the bundle
for them, but it was only exercised for the working case. A full instance start from the AppImage (no display and no assets in WSL): the engine
code path was exercised through `resolved_qemu_path` and `-device help`, not a boot.

### 10ai.5 Review round (READLINK confinement, copy and rumble details)

Two independent reviews of `backlog-c2`. The READLINK findings were security bugs; PoCs of the
reviewers (`rl_poc.c` A-D, `rl_poc2.c`) are now cases of `shfl_host_test` (Windows 144 checks,
Linux with ASan 139).

**READLINK rewritten (supersedes the "final target counts" model of 10ai.1).**
* *H1, existence oracle.* The old code opened the link's target with the OS following it, so a
  missing outside target gave FILE_NOT_FOUND and an existing one ACCESS_DENIED: the guest could
  rename a planted relative link deeper or shallower and learn what exists next to the share
  (also visible as timing for slow outside lookups). Now every refusal of a target (outside,
  missing, dangling, loop, device, too deep, absolute on Linux) is VERR_ACCESS_DENIED. The status
  of the guest's own entry (`/nosuch` -> not found, a regular file -> invalid parameter) is unchanged: it is about
  the share. `shfl_host_test` asserts eight different refusal causes give one code, and moves a
  planted link one level (PoC A).
* *M1, side effects.* Following made QEMU connect to `\\.\pipe\x` (PoC B: the pipe server saw a
  client, impersonation possible), would contact `\\server\share` (NTLM) and could hang on
  autofs / stale NFS. Now nothing outside the share is ever opened:
  * **Linux**: `openat2(root fd, "<guest path>", O_PATH, RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS)`
    from the fd the parent walk started from. The kernel refuses (EXDEV) at the first step that
    would leave the root. No `openat2` (kernel < 5.6) or blocked by a sandbox: READLINK answers
    NOT_SUPPORTED, there is no following fallback. **Absolute links are refused, also those that
    point into the share** (RESOLVE_BENEATH rejects them); relative links, `..` that stays inside
    and chains (the kernel's own 40-link limit) work.
  * **Windows**: the OS does not follow the link at all. The target text is read from the link
    (`FSCTL_GET_REPARSE_POINT` on a handle opened with FILE_OPEN_REPARSE_POINT; symlink and
    junction formats). An absolute target must be `\??\X:\...` (or a Volume{guid} path) and lie
    textually under the root's final path (case-insensitive, `/` and `\` normalised); UNC,
    `\\.\`, pipes, devices, `C:x`, `\x` (drive-relative) and everything else are refused unopened.
    The target is then walked hop by hop from the verified root handle with the same non-following
    relative open as every other call (`..` pops the walk and never leaves the root, a link on the
    way is expanded in place, an absolute one restarts at the root, at most 40 links, each name
    checked with `shfl_win_name_ok`). A chain that leaves the share textually and comes back is
    refused (before, the final target counted).
* *M2.* On Linux the parent the walk ended in was compared with nothing: an ancestor renamed during the
  call gave answers like `../../../t` (PoC rl_poc2, 3 of 12 tries) that climb past the guest's mount
  point. The parent's path relative to the root (from `/proc/self/fd`) must now equal the guest's own
  components, else the call is refused (3 s race test: 260 000 calls, 0 wrong answers on Linux, 24 000 on
  Windows, where the base is the guest's own component list by construction).
* *L1.* The share root is no longer opened a second time by name (PoC C swapped it for a link to `/`):
  the walk's own root fd is used for the lookup and the path comparison (test: 480 000 calls, 0
  answers for outside links).
* *L2.* A client that never sent SET_UTF8 gets NOT_SUPPORTED (the reply is UTF-8; vboxsf always sends
  it first).
* *L3.* The refusal-code and PoC tests above. `shfl_probe` against a live Pie64: outside link (exists and
  missing), pipe, UNC and `\\.\NUL` links all `rc=-38`, in-share answers as before (`review_pie_probe_links_probe.txt`;
  `ls -l`, `cat` through a chain, `ls` through `in_dirlink` and `readlink -f` in the guest still work).

**Rumble, IRQ and copy details.**
* The copy's `_in_use` compares the resolved path (a symlinked `~/.cache` missed running copies);
  `ensure()` refreshes `.complete` on every call, not only when it copies, so another version's
  cleanup does not take a long-running front-end's copy for an unused one (the 10-minute grace still
  applies to a copy nobody has asked for); a copy that fails verification while a process executes from
  it is left alone and the bundle is used; leftover `.broken-*` folders are removed like `.tmp-*`
  ones; the cache folder must not be a symlink and must belong to the user, else the bundle is used.
* The first copy no longer runs on the GUI thread: `resolved_qemu_path(block=False)` (preflight,
  settings dialog) starts it in a thread and answers with the bundled path meanwhile; the launch
  (a worker thread) waits for it.
* The network argv comment now points at the `SLOT_*` comment; `check_irq_slots` skips on a QEMU
  without the bst devices.
* Rumble: stopped when the tab loses the pads (`_sync_owner`) and in `Engine.stop()`; both
  `bst.enable_gamepad_detection` and `bst.enable_gamepad_vibration` are required (as HD-Player); the
  `_on_vibrate` docstring no longer claims SDL rate-limits (each call restarts the rumble, none queue); the selftest tests the 5 s cap
  through `Gamepads.clamp_ms` and that a long request is still running after 0.35 s, and fails (not
  raises) when no stop was recorded.
* `check_qemucopy` restores `OPENSTACKS_CACHE`, tests the rename-collision branch (the winner's copy is used,
  ours discarded; simulated by completing the final folder from inside the copy), `block=False`,
  the `.complete` refresh and (Linux) a symlinked cache folder.

## 10aj. Backlog batch E (5.22 builds, hotfix data refresh, update notice, host CPU, bst.version)

### 10aj.1 BlueStacks 5.22.296: build, key, images, a touch protocol change

- Finding the current build without installing anything: `GET https://cloud.bluestacks.com/api/
  getdownloadnow?platform=win&win_version=&mac_version=&client_uuid=&app_pkg=&platform_cloud=`
  (the download page's own call, no ids) answers 302 to
  `https://ak-build.bluestacks.com/public/app-player/windows/nxt/5.22.296.1002/3de000da711e8c12d50d59d87dce73a8/
  BlueStacksMicroInstaller_5.22.296.1002_native.exe` (a 955 KB web stub). The offline installer sits
  next to it: `.../FullInstaller/x64/BlueStacksFullInstaller_5.22.296.1002_amd64_native.exe`
  (2,255,187,104 B, HEAD 200). The guid in that path IS the image-download key.
- Taken apart with 7-Zip only (nothing run): `7z x -t7z` on the full installer (a PE with a 7z behind
  the stub) gives `BlueStacks-Installer_*.exe` (itself a 7z: `PF.zip` = program files,
  `PD.zip`, `CommonInstallUtils.zip`, `oem.cfg`), `BSX-Setup_10.42.296.1001.exe` (BlueStacks X) and
  three images: Nougat32, Pie64, Tiramisu64 (their md5 = the CDN files' `x-amz-meta-md5`).
  `PF.zip/HD-MultiInstanceManager.exe`: the only 32-hex string is `3de000da...e73a8` (same as the URL
  guid) and the only version string 5.22.296.1002. Config.txt of the installer: `-installBSX`.
- Added to `images.CLIENT_BUILDS` (5.22.296.1002): per CDN (HEAD, md5 header, all five from
  cdn3.bluestacks.com/downloads/windows/nxt/5.22.296.1002/<key>/Android/<Image>/<Image>.exe):

  | image | bytes | md5 |
  |---|---|---|
  | Nougat32 | 549,072,585 | 1144825588b5a7ae616faac858f343ab |
  | Nougat64 | 760,638,294 | ddb2ed134951d4806d9fa7f367e614c4 |
  | Pie64 | 656,298,204 | 39175a649de129a38446569fef93ccd7 |
  | Rvc64 | 690,103,628 | 3cce46d13a336eacedf1377a68c6da5b |
  | Tiramisu64 | 744,978,289 | 96902e26afe60795ced96d5b5c9c0762 |

  Tiramisu32 / Hirsute64 are 404. 5.22.290.1031 is still served (Tiramisu64 815,153,759 B).
  The default build stays 5.21.550.1031 (opt-in `--build 5.22.296.1002`); Tiramisu64 exists only in
  5.22 builds, so by the existing rule it now comes from the newest one, 296 (existing Android13
  instances keep the 290 image they have).
- Renderer: `libOpenglRender.dll` and `HD-Opengl-Native.dll` of 5.22.296 differ from the installed
  5.21.550 ones (sha256 8e4d55f3... vs af2c643c..., 2ecbb056... vs febd8847...). Instances with
  `renderer=bluestacks` use the installed DLL, so a 5.22 image would run against the older DLL there
  (untested; gfxstream, the default, is unaffected).
- Test (throwaway `OPENSTACKS_HOME=work/bs522/home`, instances T522 Tiramisu64 / P522 Pie64, own
  assets and ports 5610/5611, the user's instances untouched): both images download (md5 ok),
  patch and boot to the home screen in 47 s / 50 s (`ro.build.version.release` 13 / 9, kernels 5.15.119+ and
  4.19.195, both built 2026-11-25), 1600x900@240, `bstaudio` card with playback and capture PCMs,
  BlueStacks Virtual Touch present, screenshots non-black. `bst.version` still reads 5.21.550.1031
  (what we report, 10aj.5). Evidence: `work/evidence/backlog-d/item1_*`.
- **Found by the test: 5.22 Pie64's bstinput takes only the multi-touch frame.** Touch on the new Pie64
  did nothing (`bstinput: Cannot handle input event type 2` in dmesg): its 4.19 kernel is the first
  one with `inpMtTouchDispatch`. The choice `touch-mt=on` was keyed to the kernel's major version
  (>= 5), so 4.19 + type 5 was missed. `images.uses_mt_touch(kernel)` now looks for that symbol in
  the ramdisk's `bstinput.ko` (present: Tiramisu64 both builds, Pie64 5.22.296; absent: 5.21 Pie64,
  Rvc64, Nougat32/64). Verified: `getevent` in the guest shows ABS_MT_SLOT/TRACKING_ID/POSITION and
  BTN_TOUCH DOWN/UP for a tap through the controls channel on both new images, and still on the old
  Pie64.
- Cleanup: the test instances, their assets and the downloaded packages were deleted afterwards
  (see the report for what was kept).

### 10aj.2 Hotfix rule db and lib: refreshed from BlueStacks

- Where the stock rule db comes from (RE of com.bluestacks.home, `hpp_work/home_dex`):
  `Utils` builds `bst.bluestacks_cloud_url` (default `https://cloud.bluestacks.com`) +
  `/get_config_file_info`; `ConfigDbFileDownloaderApiServiceGenerator.extractLinks` takes the URL
  from the answer into the pref `configDbUrl`, and `ConfigDbManagerService` (action
  `DOWNLOAD_CONFIG_DB`) downloads it to `/data/downloads/.config.db`. Live: **a bare
  `GET https://cloud.bluestacks.com/get_config_file_info` (no query, no body) answers 302 to
  `https://ak-build.bluestacks.com/public/appsettings/config_db_files/.config.db_<unix time>`**; the file is
  the 2.2 MB JSON `{"packages": [...]}` (5240 packages on 2026-12-04, stamp 1796404528). The same answer
  with or without `oem/player_version/android_image` parameters. `prodversion_gte` gating is evaluated
  in the guest against `bst.version` (10aj.5). The `/public/appsettings/profiles/` base string is
  another consumer (per-profile files), not the rule db.
- `patches/_hpp.py` (stdlib only; used by the patch and by `openstacks/hotfix.py`) keeps the data:
  rules = the `hotfix: true` rules of every package (same reduction as the old snapshot; 226 packages,
  +`com.HoYoverse.Planet` and a changed `teamfighttactics` rule against the old 225). The committed
  snapshot `patches/assets/hpp_hotfix_rules.json` now carries `source.stamp`; a copy fetched into
  `deps/hpp/rules.json` is used when its stamp is newer, else the snapshot (offline, off, older, or a
  suspicious file: fewer than half the snapshot's hotfix packages, or not JSON, is refused).
  The lib: `get_patch_so_file` per image as before, cached in `deps/hpp/<Image>/`; a lib is only
  accepted from an https `*.bluestacks.com` URL, a sane version, and an ELF inside the zip (all hardened and
  hash-pinned in 10aj.6; the first version of this claimed every hop was checked, it was only the first).
- When: at most once a day per item (rules; lib per image), on instance start
  (`QemuEngine._refresh_patches` -> `hotfix.refresh_if_due`, blocking, one 20 s deadline per refresh (10aj.6), an hour of
  back-off after a failure), and always on `prepare_assets.py --repatch` (`refresh=True`). A refresh
  changes the image's `patch_fingerprint` (the cache's rules stamp and lib sha are part of it), so the
  existing `ensure_patched` re-patches the ramdisk before QEMU starts. The check for "newer" costs one
  redirect read; the 2.2 MB db is only downloaded when the stamp moved.
- What a request contains (written in `_hpp.py`'s docstring too): `get_config_file_info`: nothing (no
  query, no body, no cookies; header User-Agent `OpenStacks-patch/1.0`); the db download: a plain
  GET; `get_patch_so_file?oem=nxt&player_version=<build>&android_image=<Image>`: the build and image
  names only; the zip: a plain GET. BlueStacks' own client sends guid, install_id, machine_id,
  account id, installed apps...; none of it is needed (spec 2.1) and none is sent.
- Switch: global setting `online_refresh` (Settings > Online checks, default on) or
  `OST_HPP_OFFLINE=1`; `prepare_assets.py --offline`. Off = snapshot + whatever is cached.
- Tiramisu64: `get_patch_so_file` answers empty for client 5.21.550 and **v2.0.229 for 5.22.296**
  (the Android 13 image never got a hotfix lib; its `deps/hpp` was empty). The refresh can ask again as
  5.22.296 when the reported build gets nothing (`FALLBACK_PLAYER_VERSIONS`), but only for images installed from
  a client build >= 5.22.296 (10aj.6): images from 5.22.290 get none, as before. Unverified on an HPP game (needs one
  installed); the loader only touches apps on the rule list.
- Pie64's served lib moved on to v2.0.228 (the cache had 226); picked up by the first refresh.
- `tools/hotfix_refresh.py --dry-run` fetches and prints the diff without touching anything
  (`work/evidence/backlog-d/item2_dry_run.txt`: 226 hotfix packages of 5240, +0 -0 changed 0 against the new
  snapshot; against the old committed one +1 -0 ~1; libs: Pie64 v2.0.228, Rvc64 v2.0.185, Nougat32/64
  v2.0.140, Tiramisu64 v2.0.229). `--update` forces a refresh, `--write-snapshot` rewrites the committed file.
- Verified: selftest `hotfix rule/lib refresh` (fake answers: reduction, newer wins, older ignored, daily gate,
  same stamp = no download, truncated refused, off switch, lib parse/fallback/foreign host); live: a
  snapshot made older (stamp 2023, minus Standoff 2) is replaced by the fetched 226 packages
  (`item2_live_newer_than_snapshot.txt`); `--repatch Tiramisu64` in the test home fetched v2.0.229; starting
  the source Pie64 re-patched it automatically after the patch files changed (`image patches updated`).

### 10aj.3 Update notice

- `openstacks/updatecheck.py`: asks `https://api.github.com/repos/lasatre/OpenStacks/releases/latest` (public, no
  token; drafts and pre-releases are not returned/ignored) at most once a day and shows the manager's
  notice bar ("OpenStacks vX is available - release page", link to the release's `html_url`, Dismiss
  remembers that tag) when its tag is numerically newer than `__version__`. Tags that are not plain dotted numbers
  (`v0.5.0-rc1`) are never offered; the link must be under `https://github.com/lasatre/OpenStacks/`.
  Never downloads or installs anything.
- Request: one GET, `User-Agent: OpenStacks-update-check/<version>`, `Accept: application/vnd.github+json`;
  no ids. 6 s timeout, on a daemon thread 2.5 s after the manager opens. State: `update_check.json` next to
  `instances.conf` (last ok / last try / last answer / dismissed tag; gitignored). One request per day, one per
  hour after a failure; offline, 403/429 rate limit, 404, bad JSON are all silent.
- Setting: global `update_check` (Settings > Online checks, default on); off = no request at all, no state file.
- Verified: selftest `update check (fake GitHub answer)` (version compare, once a day, silent failures, retry hour,
  dismiss, setting off, draft/prerelease/foreign link/403/garbage); an offscreen manager showed the bar for a fake
  release and hid it on Dismiss (`item3_manager_notice.txt`); live call returned v0.4.1 = ours, so no notice
  (`item3_live_check.txt`). Not checked: the notice bar's look on a real desktop.

### 10aj.4 `-cpu host` on WHPX: works, now a per-instance option

- Test (Ryzen 7 7800X3D, Zen 4; WHPX; QEMU with the CPUID 0xD fix of 10p), `-cpu host,+invtsc,vmware-cpuid-freq=on` (set with
  `OST_CPU`; the same extras as the compatible model so the clock stays the TSC):
  - **Pie64** (Android 9, kernel 4.19, 4 vCPUs) and **Android13** (Tiramisu64, 5.15, 10 vCPUs, 8 GB), the dev box's own instances.
  - Boot to the home screen as usual; `/proc/cpuinfo` lists avx, avx2, **avx512f/dq/cd/bw/vl/ifma/vbmi/vbmi2/vnni/bitalg/vpopcntdq
    (+bf16 on 5.15)**, vaes, vpclmulqdq, gfni, sha_ni, fma, bmi1/2, adx, rdseed. Kernel: `Enabled xstate features 0xe7, context
    size is 2432 bytes, using 'compacted' format` (XCR0 0xe7 = x87|SSE|AVX|opmask|ZMM_Hi256|Hi16_ZMM; the 10p fix is what makes
    the size right), clocksource `tsc`.
  - A static workload (`work/bs522/cpu/avx.c`: AVX2 FMA + AVX-512 integer loops, one thread per vCPU, it queries CPUID and XCR0
    first): 240 s on both guests, 5.15 M rounds (4 threads) and 10.5 M rounds (10 threads), no dmesg oops/GP/lockup lines, no
    crash-buffer FATAL/SIGILL/SIGSEGV, system_server alive, load average 3.7 / 9.1 at the end. After it, Android13 launched
    Free Fire MAX, Roblox and Stardew Valley (houdini ARM translation, the user's installed apps): all three processes alive 20 s
    later, nothing in the crash log. Evidence: `work/evidence/backlog-d/item4_*`.
- Implemented: `Instance.cpu_model` = `compatible` (default, exactly the old `QEMU_CPU`) | `host` (`HOST_CPU`); manager Edit
  dialog "CPU model"; `OST_CPU` still overrides both. Takes effect at the next start. The default is unchanged.
- Not covered: Intel hosts (AVX-512 there is a different feature set), other AMD parts, KVM on Linux, a long game session.
  The compatible model's feature set is the same on every PC; `host` is per machine, so a data disk moved to another PC keeps
  working but apps may have cached their CPU feature detection (e.g. which native lib variant they picked).

### 10aj.5 Reported BlueStacks version (bst.version): per-instance option, default unchanged

- What the rules are (`work/evidence/backlog-d/item5_rules_gated_522.txt`; fetched config db of 2026-12-04, 5240 packages):
  62 rules (54 packages) are gated above 5.21.550.1031 and can match a real client (8 more carry the placeholder gate 16.0.0.0,
  never true): gates 5.21.600-5.21.730 (18 rules) and 5.22.0-5.22.265 (the rest). What they set: **Vulkan** (`vulkan` 19 rules,
  `VkHostInfo`, `vk_device_ext_ignore`: Sky, Infinity Nikki, Pokemon TCG Pocket, YouTube/Chrome on Android 13, ...), GPU
  identity and quirks (`Gl_renderer` Adreno/Mali, `GLHostInfo`, `GLVBOCacheDisable`, `GLPB`, `GLUBPerf`, `gl_extensions*`,
  `AngleDisabled`), **hotfix** (10 rules: Sky, Pokemon TCG Pocket, `com.lang.lang` on tiramisu64, Standoff 2 on Nougat32,
  Raid Legends on Nougat32, an affiliate test app), host integration (`mouseAction`, `enableNativeGamePad`, `mouseCursorStyle`,
  `desktop_mode`), per-game setting rewrites (`gameSettingDefault`, `DefaultProfile`, `cpu_core_freq`, `vms` memory size),
  window class (`small`/`full`), `camera*`, `hpp`/`oh`/`arch`/`XperfMode`.
  Factory `dataFS/downloads/config.db` of the images (read from Root.vhd with 7-Zip): 5.21 Pie64 4453 packages / 59 hotfix, 10 rules
  gated above 5.21.550 (highest gate 5.22.0.0); 5.22.296 Tiramisu64 5236 / 225, 62 rules (highest 5.22.265.1002), the same
  content as the fetched db apart from a few packages (`item5_factory_config_db.txt`). OpenStacks' own `.config_user.db` carries
  the hotfix subset of the fetched db (10aj.2), gates included.
- How the guest evaluates it: `BstFilterAppsService$Rule.isValidForCurrentBuild` compares `bst.version` with `prodversion_gte`
  component by component (a reported 5.22.296.1002 satisfies every gate up to 5.22.296.x), plus oems / countries /
  `android_images` (lower-cased, so `tiramisu64` matches) / hypervisor. Unknown modifier keys are ignored by the service.
- Everything else that reads `bst.version` (decompiled guest services, `hpp_work/guest/decomp`): `BstCommandProcessor` (`prod_ver`
  in its cloud calls), `BstUtilsService` (`player_version` in the session-token call). The hotfix lib selection is not one:
  `patches/_hpp.py` asks `get_patch_so_file` with its own constant (10aj.2, answered per image), and the image download has its
  own build table (10aj.1). The host side (`bstprops._version()`) reads the installed BlueStacks' registry version, so a PC with
  5.22 installed already reports that; without one the default is 5.21.550.1031. No Play/GMS code keys off it in the services
  we decompiled (the apps that did, home/nowgg/piggy, are stripped or inert here).
- Implemented: `Instance.bst_version` ("" = default; `5.22.296.1002` in the Edit dialog's "Reported version"), written as the
  `bst.version` override of that instance's props file; takes effect at the next start. Verified on a 5.22.296 Tiramisu64 test
  instance: `getprop bst.version` = 5.22.296.1002 and `service call bstfilterapps 84` (isHotFixApp) for `com.lang.lang` (only a
  `>= 5.22.0.0` + tiramisu64 hotfix rule) flips false -> true; Brawl Stars and Standoff 2 (older, ungated rules) stay true, an
  unlisted package stays false (`item5_hotfix_default.txt`, `item5_hotfix_522.txt`).
- **Why it is not the default**: the 5.22 rules switch on Vulkan for ~19 packages plus Vulkan host settings (`VkHostInfo`) that this
  emulator cannot honour (no Vulkan transport for the guest): a GLES-capable game would be told to use Vulkan and fail. They also
  switch on mouse-action / native-gamepad modes and per-game setting rewrites that were never exercised, and 5.22 rules may
  assume 5.22 guest services. The gain is small: `com.lang.lang` (Tiramisu64) and Raid Legends (Nougat32) are the only hotfix
  packages with nothing older to match. Use the option per instance for a game that needs one of the newer rules.
- Unverified: a 5.21 image with a reported 5.22 version (booted only the other way round; unknown keys are ignored by
  construction), any game's behaviour under 5.22 rules, whether libhpp v2.0.229 (Tiramisu64) expects `bst.version` >= 5.22.

### 10aj.6 Review fixes for the hotfix refresh (hash pin, redirects, builds, settings)

- **Every hop is checked (the 10aj.2 text overstated this).** `_hpp._get` installs `SafeRedirect`: a redirect to anything but
  https on `*.bluestacks.com` raises (urllib followed any scheme/host before); the first URL, the config db location
  (`config_db_location` now requires https there too) and the lib's CDN URL go through `host_ok`. The update check does
  the same for `api.github.com` / `github.com`. Unit tests: http, other host, look-alike hosts (`bluestacks.com.evil`,
  `evilbluestacks.com`), ftp/file.
- **libhpp is hash-pinned.** `patches/assets/hpp_known_libs.json` lists the sha256 per image and version seen on 2026-12-04
  (Nougat32/64 v2.0.140, Pie64 v2.0.226 + v2.0.228, Rvc64 v2.0.185 = the hash in hotfix_hpp_spec 2.1, Tiramisu64 v2.0.229). A fetched
  lib is saved to the cache only when its hash is listed; otherwise the note "BlueStacks now serves lib vX (sha256 ...), not on the
  known list; NOT shipped" goes to the launch warnings and the cached one stays. Ways in: `prepare_assets.py --repatch X
  --accept-new-hpp-lib`, `tools/hotfix_refresh.py --update` (explicit; prints the sha256 to add to the list), or the global
  setting `follow_lib_updates` ("Also take new hotfix library versions", Settings > Online checks, default off). Also checked
  before saving: one member named `libhpp32|64.so` (matching the image), zip total <= 16 MB uncompressed, ELF class/machine
  (Nougat32: 32-bit x86; others x86-64), the download itself over the cap is an error (no silent cut), files are written to a temp
  name and renamed. Evidence: `work/evidence/backlog-d/fix_pinning_simulation.txt` (a hypothetical v2.0.300 is kept out, then
  taken with the accept flag), `fix_dry_run_live.txt` (all five served libs are on the list).
- **The 5.22 fallback is per image build.** The lib that only 5.22 clients are served is used only for images whose manifest
  `client_build` is >= 5.22.296 (`images.manifest_build`, passed to the patch as `OST_HPP_CLIENT_BUILD`), or `OST_HPP_FALLBACK=1`;
  `lib_cached(image, build)` refuses a fallback-fetched cache entry for older images and the state token includes the build, so
  the dev Android13 (installed from 5.22.290) was re-patched back to no lib on its next start: ramdisk without
  `boot/ost/hpp`, no hook script, `isHotFixApp` false (`fix_m3_android13_*`). The v2.0.229 file my earlier run had copied
  into that instance's `/data/downloads/.hpp` stays on the data disk (the boot script only adds); I removed it with a guest-side
  `rm` over adb. An image downloaded from 5.22.296 (new Tiramisu64 instances) gets the lib.
- **Settings reach every path.** `hotfix.configure(global_settings)` runs when the manager and the player window open, after the
  Settings dialog is saved, at each launch, and in `prepare_assets.py` (the saved settings; `--offline` forces off). The selftest runs
  `apply_patches` against a probe patch and checks the env the patch sees for online_refresh off/on, follow, accept and the build.
- **Smaller fixes.** One re-patch per image at a time (`.repatch.lock`, stale after 15 min); `initramfs.bin` replaced by a rename;
  the patch fingerprint hashes the rules that would be shipped (not the db stamp: a newer db with the same hotfix rules does
  not re-patch) and the lib's sha; cache writes and the state file never raise (an unwritable cache dir is a failed refresh, not a
  failed re-patch); db stamps more than a day in the future are refused; one `Deadline` of 20 s per refresh (rules, or one image's lib)
  replaces per-socket timeouts, with chunked reads that check it, and the manager's status bar shows "Checking BlueStacks'
  app-compatibility data..." plus the result (`QemuEngine.status`); `uses_mt_touch` reads the ramdisk's `bstinput.ko` as an ELF through
  the cpio and falls back to the kernel-version rule when there is none; the `PLAYER_VERSION` comment no longer claims it
  is the reported bst.version (10aj.5 made that per instance).

## 10ak. Backlog batch F (review of 10aj.6, laptop test: Linux/KVM, Fedora 45 KDE Wayland)

Evidence under `work/evidence/laptop-fixes/` (local, gitignored); the laptop's own under `work/evidence/laptop-test/`.

### 10ak.1 Hotfix lib: the pin is checked where it ships

Review of d69448b found the hash pin was only enforced when a lib was downloaded: a cached `lib.so` shipped unchecked
(libs cached before the pinning commit, or accepted while "follow" was on and kept after it was turned off), the OST_HPP_*
environment leaked between runs, and the follow setting did not reach the daily refresh.

- `_hpp.shippable_lib(image, build, accept)` is the only way a lib reaches a ramdisk: `lib.so` is hashed and must equal the
  sha in `version.txt` (`lib_cached` reports `verified`), AND the sha is on the known list OR `version.txt` carries the
  `accepted` marker (6th line, written when an unlisted lib was taken) while accepting is on now (`--accept-new-hpp-lib` /
  follow setting). A cache from before the pin has no marker, so it ships only if listed; `refresh_lib` re-fetches instead
  of calling it "current".
- `state_token(image, build, accept)` uses that same test, so turning follow off (or on) changes the patch fingerprint and
  the ramdisk is re-patched. `images.patch_fingerprint` passes `FOLLOW_LIB_UPDATES` (repatch: also `--accept-new-hpp-lib`).
- `refresh_lib` no longer reads `OST_HPP_FOLLOW/ACCEPT`; `hotfix.refresh_if_due` passes `accept=images.FOLLOW_LIB_UPDATES` and
  the build. The patch script (a child of `apply_patches`) still reads the env it was given. `fallback_allowed` no longer
  falls back to `OST_HPP_CLIENT_BUILD`. `apply_patches` restores every `OST_HPP_*` variable in a `finally`.
- Network: `_get` re-arms the socket timeout to the time left before each read (`read1`, so one slow-drip read cannot
  outlive the 20 s deadline) and resolves the host in a helper thread that is abandoned at the deadline (DNS; redirect
  hops resolve inside urllib and are bounded by the per-read timeout only).
- `_atomic_write` uses `mkstemp` in the target dir (two writers no longer share `x.tmp`). ELF check also requires
  little-endian (`EI_DATA`) and `ET_DYN`.
- Re-patch lock: the lock file holds `pid:random`; release only unlinks a file that still has our token; a stale (>15 min)
  lock is taken over by renaming it to a unique name (one winner), not unlink+create.
- Selftest: tampered/unmarked/accepted-then-off libs, env-only accept refused, ELF data/type, lock token and takeover.

### 10ak.2 Export over adb: a name that makes the guest's tar spin

Laptop test (Android 11): a guest folder holding a file named `..\..\pwned.txt` made toybox 0.8.3 `tar -cf -` write one
512-byte block and then spin at ~100% CPU forever; "Downloading 1 item(s)..." never ended. Reproduced here on Android 11
(adb 5556): any name that *starts with* `..` (`..x`, `..\z`) does it; `a..b`, `x\..\y`, `a\b` do not. Findings:

- The stall watchdog (10af.11) did end it, but only after TAR_STALL_S = 60 s, and then failed the item. And killing the adb
  client does not stop the guest's tar: it kept burning a core (`top`: tar 96% after the export was cancelled).
- Fix: (1) the guest script first runs one `find -H "$R" -name '..*'` pass and answers `OST_NO_TAR` when there is such a
  name, so the item goes the per-file route at once (`pull_tree` validates every name there as before: the hostile file is
  skipped, `ok.txt` and `sub/b.txt` arrive; 0.2 s). (2) TAR_STALL_S is 20 s. (3) A stall raises `_TarStalled`; `pull_tree`
  removes the partial copy and falls back to the per-file route (a stall elsewhere, e.g. a hung disk, gets the same
  treatment). (4) Whenever the stream ended abnormally, `_kill_guest_tar` kills the guest's `sh -c <script>` and its children
  (the script starts with `: OSTTAR_<random>`; `pgrep -f 'OSTTAR_xxxx[x]'` so the killer does not match itself).
- Evidence: `work/evidence/laptop-fixes/b2_export.txt` (pre-scan route 0.2 s; with the pre-scan disabled by a monkeypatch the
  stall route: 20.3 s, same result, no `tar` left in the guest).

### 10ak.3 Stop app: the guest's StopApp (0x409) does not kill on Android 11

Laptop: gcall 0x409 answered status 0 (hcall 49) and the process lived on (`pidof` unchanged); `am force-stop` worked.
Now `PlayerWindow`'s Stop app takes the 0x409 answer (any status, or none) as a hint only: `Adb.ensure_stopped(pkg)` waits 1 s,
looks at `pidof <pkg>`, runs `am force-stop` when a process is left, and reports "stopped" (the call did it),
"force-stopped" (the fallback did), or an error when the process survives both. Checked here on Android 11: Settings
started, `ensure_stopped` -> `force-stopped`, pid gone (`work/evidence/laptop-fixes/b3_stop_a11.txt`). The 0x409 answer itself
cannot be sent from a script (it needs the player's game-controls channel), so whether Pie64/Android 13 honour it is left to
the fallback: it makes the question moot.

### 10ak.4 VNC display after Rotate (laptop: sideways for ~10 s "reconnecting", then a sheared landscape for 30+ s)

Not reproduced as such on Windows (Android 13, `display=vnc` set in memory for the test and restored). What was found and fixed:

- **A still screen dropped the connection every 15 s.** `RfbClient.connect` left the 15 s socket timeout on for good, and QEMU
  answers an incremental update request only when the picture changed, so on a quiet launcher `read_message` raised
  `TimeoutError`, the thread went to "reconnecting" and reconnected (a 70 s idle RfbClient loop: error at 15.1 s; `work/evidence/laptop-fixes/
  b1_idle_thread.txt`: 45 s with the fix, one connection, no reconnect). This is the status the laptop showed and, with a slow GUI,
  the window in which a rotation's frames were late. `read_message(wait=)` now returns None when there is nothing to read.
- **A slow GUI queued stale frames.** The thread emitted every update as a queued signal with a 5.7 MB copy; on a HiDPI Xwayland
  window the GUI thread draws slower than QEMU sends, so seconds of frames of the old orientation piled up (a landscape picture
  in a portrait window). The thread now hands over the latest frame at most ~30 times a second and never more than two ahead of
  what the GUI has acknowledged (`VncClientThread.ack()`, called by `_on_frame`).
- **A rectangle outside the frame stretched it.** A raw rectangle beyond the frame we hold (a missed DesktopSize) was written with a
  slice assignment that silently grows a `bytearray`; the picture then no longer matched its width. It now raises `RfbError`
  (reconnect from a clean ServerInit).
- Raw RFB against QEMU (own parser, `tools/vnc_rawgrab.py`): portrait ServerInit says 912x1600 (QEMU rounds the width to 16) and is
  followed by DesktopSize 900x1600, which the client handles; landscape is 1600x900 throughout. `RfbClient` and the raw parser
  agree to the byte on 7 rotations (`work/cmpgrab.py`: mean diff 0.00). The transition from portrait to landscape is a stream of thin
  diagonal rectangles (the guest's rotation animation) that ends in a full frame.
- Verified in the real player (front-end Rotate button, Android 13, VNC): 3 round trips portrait/landscape, frames at 1/3/6/10 s
  each, all upright, status "connected" the whole time (`rot_cycleA.png` with the old client, `rot_cycleB.png` with the new).
- **Left for the laptop:** the sheared landscape. The laptop's own raw grab of the landscape state was solid black while the player
  showed a sheared picture, which says QEMU's VNC server image (not the front-end) held garbage there. Suspects on the QEMU side:
  `pga_con_tick`'s surface swap racing the VNC worker threads, or `gx_frame` dropping a frame whose size differs
  (`gfxstream frame WxH != fb`, logged once as `gr_once 0xd0`) while the renderer's own display rotation is on. Check
  `logs/<name>.qemu.log` on the laptop for that line, grab with `tools/vnc_rawgrab.py` (prints every DesktopSize and rectangle) right after
  a Rotate back, and compare with a fresh connection.

### 10ak.5 Player window: no creep per restart on KDE/Xwayland, and a much lower minimum height

**Creep.** `_save_geometry` stores `frameGeometry()` (frame corner), `_restore_geometry` called `move(x, y)`. On Windows `move()` takes the
frame, on X11 it places the client area and the window manager decorates around it, so the frame landed one title bar higher on every
start (laptop: saved y 179 -> 151 -> 123, x stable). Fix without guessing the platform: after the move, once the window is decorated
(retry up to ~1 s), `PlayerWindow._move_frame_to` measures where the frame went and repeats the move shifted by the difference
(`winstate.corrected_move(want, frame_pos, last_move)`), bounded to 12 tries and 300 px. Save and restore are now the same kind
(frame). Selftest "player window position does not creep": models of a Windows move (frame) and an X11 move (client, 28 px title
bar), five restarts each, stable at 179. Windows path unchanged (returns after the first move).

**Minimum height.** The window's minimum came from the right-hand rail: 13 tools + 3 Android buttons, 38 px each with 4 px spacing and
8 px margins = about 690 px, plus tabs and status bar (measured here: minimum window 394x702 px at 100% scale; at the laptop's 1.45x
that is the ~961 px, which with the aspect snap means 16:9 needs ~1560 px width). The tools now sit in a `QScrollArea` (no frame, no
scroll bars, wheel scrolls) and only the three navigation buttons are fixed at the bottom: minimum window 394x360 px (same host,
`work/evidence/laptop-fixes/b4_min_518.png`), full-height window unchanged (`b4_rail_full.png`). Tools hidden in a short window are
reached with the mouse wheel over the rail.
Still the laptop's: confirm the move correction on KDE (the frame y must now stay put over 3 restarts) and the new minimum there.

### 10ak.6 Typing: one of every doubled key lost on X11 (zero-gap press after release)

Cause is ours, in `gr_display_x11.c.inc`, not the PS/2 queue: the KeyRelease handler dropped a KeyRelease that is followed by a KeyPress of
the same keycode with the same X timestamp (the old way to detect auto-repeat). With `XkbSetDetectableAutoRepeat` on (the normal case,
logged as "detectable key auto-repeat on") the server never sends such pairs for repeats, so every pair is real, and a synthetic
injector (xdotool, XTest, a compositor's virtual keyboard) that releases and presses within one timestamp lost the first letter of each
doubled pair ("ii" -> "i"; with 5 ms gaps all 124 characters arrived). Fix: the pair filter only runs when detectable auto-repeat is
unavailable, and then only when the key has been held >= 100 ms (a repeat cannot start sooner; last KeyPress time per keycode).
`gr_input_drain`, `g_heldQnum` and the PS/2 throttle do not drop a down after an up: the drain handles events strictly in order, and held
state only feeds the focus-loss release (checked by reading, and on Windows below).
Windows: zero-gap `keybd_event` doubles (10x "i", 2x each of a b c d, gap 0 and 5 ms) all arrive in the guest's `getevent`
(`work/evidence/laptop-fixes/b5_typing_windows.txt`), as expected, since the X11 code is not on that path. The Linux QEMU builds in
OpenStacksDev with the change; running it needs the laptop (zero-gap injection on X11 through Xwayland).

### 10ak.7 Host CPU first-boot panic (not chased)

Laptop: the first boot of a new Tiramisu64 5.22.296 instance with `cpu_model=host` panicked ("Cannot mount system directory"), never again.
Quick look at whether the first boot after patching can race: `ensure_patched` -> `repatch` runs before QEMU is started, holds the per-image
re-patch lock (10ak.1: token, stale takeover), builds the ramdisk in a work dir and replaces `initramfs.bin` with `os.replace`, so QEMU never
reads a half-written file; a second instance of the same image started during a re-patch fails soft on the lock and boots the previous ramdisk
(a different failure from a mount panic). Nothing found; recorded in BACKLOG with what to keep if it returns.

## 10al. Backlog batch G (VNC display stuck on a stale frame after a rotation)

Laptop re-test of 10ak.4 (Fedora 45 KDE/Xwayland, KVM, Android 13, `display=vnc`): after Rotate 4 of 6
pictures were wrong for good (the landscape launcher turned 90 degrees in a portrait window, or a frame
from the middle of the rotation animation), the guest's own screencap was upright, QEMU's VNC server
sent the wrong image (`tools/vnc_rawgrab.py`: `DesktopSize 900 1600`, one raw rect equal to the player
window). Any new guest frame (a swipe) fixed it. Native display: right within ~0.25 s.

**Cause, measured.** The frame source of the VNC console is gfxstream's async readback (GLES 3 hosts: a
PBO triple buffer, `ReadbackWorkerGl::doNextReadback`): each post starts a `glReadPixels` into one
buffer and hands out the one read before, so it runs behind the guest, and the last post of a burst
(end of the rotation, any still screen) stays inside the pipeline until the next post. That alone is one
frame, but what came out after the guest went quiet was a frame from the middle of the animation: with a
debug build that dumped the pulled frame, the pull after gfxstream's own `flushReadPixelPipeline` and a
fresh `repaintOpenGLDisplay` readback of the last posted colour buffer were both the tilted frame, while
a synchronous `FrameBuffer::readColorBuffer(getLastPostedColorBuffer())` of the same buffer 40 ms
after the last post was the right, final picture, and so was the native window (readback forced on next to
a native display, 8 rotations: the readback frame wrong 3 times, the window never). So the async pipeline
never gets the final picture out; QEMU's side (`gx_frame`, `pga_con_tick`: it re-copies on a rotation
change and on every new frame) was right all along. Windows did not show it in 12 cycles (the guest
posts more frames there, the last posts repeat the picture); the same pipeline is in use there (ES 3.0).
The `glTexImage2D: got err pre 0x502` lines are an old GL error from an earlier guest call (9 at boot on
Windows too), they are not tied to the rotation and were left alone.

**Likely upstream cause** (not chased): `ReadbackWorkerGl::doNextReadback` starts `glReadPixels` into a PBO
on the colour buffer's helper context and `getPixels` maps/copies that PBO from another thread and context
with no fence between the two (`flushPipeline` copies the same PBO), so the data it hands out can be older
than the post that triggered it. A fence (or a sync read) in gfxstream would fix it at the source.

**Fix** (`renderer/ost_renderer.cpp`, the puller thread): after a pull, if no post arrives for 40 ms the
puller reads the last posted colour buffer once, synchronously (`FrameBuffer::readColorBuffer`, RGBA, top
row first) and delivers that as the frame. The wait is 40 ms, or 2.5 times the gap between the last two frames (at most 0.5 s) when the guest draws slower than 25 fps, so a steady slow scene is not settled between its frames (60 swipes at ~8 Hz on Windows: 38 pulls, 2 settles). The read first checks that the last posted buffer still exists and has the frame's size (the handle holds no reference), holds a reference across the read, and skips delivery when the read left the buffer untouched (sentinel) or the buffer was replaced meanwhile. One read per burst of posts (a flag set by a real post and
cleared by the settle read), nothing polls, a still screen costs nothing. Only active with the readback
(VNC display, screenshots); the native display never uses it. `renderer/CMakeLists.txt` adds the gfxstream
host include directories for `frame_buffer.h`.

**Verified** (Android13, ten-plus Rotate cycles each way, 0/1/3 rotations; `rotverify`: a raw VNC client
keeps timestamped thumbnails, the guest screencap at 6-7 s is the truth, time-to-correct = first frame
that matches and stays matched; `work/evidence/laptop-fixes/`):

| | Laptop VNC, pipeline only | Laptop VNC, fix | Laptop native | Windows VNC (A13 / Pie64) |
|---|---|---|---|---|
| Rotate cycles right at 6 s | 3 of 12 | 12 of 12, twice | 12 of 12 (0.5 s) | 12 of 12 / 8 of 8 |
| time to correct picture | never (9 stale) | 1.0-1.7 s through an ssh tunnel (adb and grab), 0.8-1.0 s measured on the laptop | window turned at 0.2-0.27 s | 0.5-0.9 s / 0.8-1.2 s |

App-initiated rotation (Settings forced portrait with `.app.settings`, then Home) on the laptop: VNC
6 of 6 right (landscape->portrait 1.2-1.4 s, portrait->landscape 1.6-1.7 s through the tunnel); native 6
of 6 right at 0.5 s. Windows native (A13 and Pie64) turns within a second as before.

## 11. Next

- DONE: good path is the boot.py default; pristine Root.vhd boots (p66A).
- DONE: full ADB incl. push/install (p70); HD-Player host props (p71).
- DONE: live display (VNC console), touch (bstinput), keyboard (PS/2), front-end launch.
- DONE: audio playback. Open: capture source (mic), the shared-IRQ noise before config,
  big-slot (BAR2) clients, Linux portability (gfxstream), front-end GUI smoke test.

## Pitfalls (new)

- `dev\build.cmd` taskkills QEMU, so a running boot dies on rebuild. Grade it first.
- guestwrite lines are throttled (first 24 + new shapes): counts are lower bounds.
  `recDropped` and `exeFrame` lines are not throttled.
- Boot runs reach surfaceflinger in ~20 s under WHPX; 2–3 minutes is enough to grade
  the EGL init loop.

## Language convention

Refer to the guest process as "the guest", "surfaceflinger" or "the EGL client" and use "it".
The old canon personifies it ("she/her"); don't carry that over.

## 10am. Backlog batch H (review of 10aj/10ak: hotfix pinning, small bugs; laptop findings)

### 10am.1 Hotfix lib pinning and the small review items

- **M1, parallel patch runs.** The patch switches (`OST_HPP_CLIENT_BUILD/FOLLOW/ACCEPT/REFRESH/OFFLINE`) are
  process environment, and two `apply_patches` in two threads (two images starting together) shared it: one
  could ship the 5.22-only lib to an old Tiramisu64, and the first run's `finally` deleted the other's
  variables. `apply_patches` now holds a module-level `RLock` for the whole run (set, patch, restore); the
  patches keep reading the environment, but only one run sees it at a time. Selftest runs two threads with
  different builds and a patch that sleeps between two reads.
- **M2, `--accept-new-hpp-lib` is remembered.** The accepted sha256 goes into `deps/hpp/accepted_libs.json`
  (`_hpp.remember_accepted`, written by `refresh_lib(persist=True)` and by the patch when the cached lib was
  taken under `OST_HPP_ACCEPT`). `shippable_lib` and so `state_token` treat a sha on that list like a listed
  one, so the next start's fingerprint is the same and the re-patch is not undone. `follow_lib_updates` is a
  setting and is not remembered. The refusal message and `prepare_assets --help` say so.
- **L1, re-patch lock.** The stale takeover was a rename of the old lock; a taker that stat'ed it stale could
  still rename a fresh lock a faster taker had just created. Now the takeover runs under an `O_EXCL`
  `.repatch.lock.takeover` guard (itself stale after 60 s) and re-checks the lock's age under the guard. A
  failed `os.write` in `_create` removes the empty lock.
- **L2** `OST_HPP_PIN=<sha>`: `shippable_lib` rejects any other sha (the fetch already did).
- **L3** The fingerprint records what the patch run shipped: `30_hpp_hotfix` sets `_hpp.LAST_SHIPPED`
  (rules hash + sha of the lib put into the ramdisk; with no lib: the live token with no lib, so an offline
  empty cache does not re-patch on every start), `apply_patches(info=...)` hands it out, `install_image` and
  `repatch` pass it to `patch_fingerprint(hpp_state=...)` instead of recomputing from the live cache.
- **L4** Documented in `_hpp._resolve`: the DNS bound only holds with a caching resolver (the pre-resolve
  warms the OS cache; urllib resolves again). Connecting to the resolved address with SNI/Host kept is not
  simple through urllib, so it stays documented; the worst case is a slow start, never a foreign lib.
- Export pre-scan: the guest's `find` pre-scan of a huge tree ran under the 20 s stall timer. `_TarStream`
  now allows `TAR_PRESCAN_S` (120 s) until the first byte, then `TAR_STALL_S`.
- `Adb.pids_of` (used by `ensure_stopped`): a guest without `pidof` read as "no process". It now uses
  `command -v pidof`, else `ps -A -o PID,NAME` with an exact name match. Package names are checked with
  `PKG_RE.fullmatch` (the `$` of `match` accepted a trailing newline).
- VNC: a socket closed under `select`/`recv` (shutdown, the app killed during VNC) raised `TypeError` /
  `AttributeError` (`NoneType` has no `recv`) in the reader thread. `read_message` reads through `_rn`, which
  turns that into `ConnectionError` (the reader's normal reconnect/stop path). `_inflight` (reader thread
  increments, GUI thread `ack()` decrements) is under a lock.
- X11 key filter (`gr_display_x11.c.inc`): the held-key test subtracted `Time` (64-bit unsigned long holding
  a 32-bit server time); across the 32-bit wrap the difference was huge and passed the REPEAT_MIN_MS test.
  Both operands are cast to `uint32_t` first. Not built here (Linux-only file; a compile check needs the
  laptop or the WSL QEMU tree).
- Player window: the frame-correction loop (`_move_frame_to`) stops when the frame is not where the last
  correction should have put it (the user dragged the window).

### 10am.2 Stale camera frame files

`/dev/shm/openstacks-cam-<uid>-<instance>-<nonce>` is created by QEMU's bstcamera and unlinked only by this
app (gr_render leaves through `_exit`, QEMU's own unlink never runs: 10ad). Every app path that stops an
instance removes the file, so what stayed on the laptop (A11T, Android11, T522, T522b) came from QEMUs that
ended without the app: killed from a script or monitor `quit`, the guest powering off while the app was
closed, or the app itself killed. The only other cleanup was the starting instance's own prefix, so other
instances' leftovers (and instances since deleted) were never removed.
`qemu_engine.sweep_stale_camera_shm(is_running)` removes every file of this user's pattern whose instance is
not running and that no process has open (`/proc/*/fd`), and runs at app start (`run_app`) and in
`QemuEngine.start`. A live instance is safe twice over (by name via the engine, by an open fd). Checked in
the OpenStacksDev WSL (`work/evidence/backlog-d-final/camera_sweep_wsl.txt`) and in the selftest.

### 10am.3 One app per user; clean SIGTERM

`--launch <name>` with the app already running started a second manager and player. `single.py`: the first
process listens on a `QLocalServer` named `openstacks-<user>-<hash of the data folder>`; later starts
(`run_manager`, used by `run_player.py`, `--launch` and `python -m openstacks.player`) connect, send one JSON line
(`{"launch": name}` or `{"show": true}`), wait for "ok" and exit 0. The running app raises its manager and
launches the instance (`ManagerWindow.handle_request`). A stale socket file is removed at listen. If the
socket cannot be created the app runs without the guard. Selftest: a real second process forwards to a
listener. Checked by hand on Windows with the source app (`work/evidence/backlog-d-final/single_*.txt`: the
second start returned at once, one app process remained).
SIGTERM / SIGINT / SIGHUP (not Windows): a handler sets a flag, a 200 ms timer in the Qt loop (Python gets no
signal otherwise while Qt runs) calls `terminate_app`: windows close, the app exits, instances are NOT stopped
(a QEMU is its own session and the next start adopts it; stopping them stays the job of the manager's close).
Before, nothing handled the signal while Qt ran, which is how the laptop got leftover processes. Not run on
Linux (no PySide6 in the OpenStacksDev distro): laptop re-test.

### 10am.4 Unclean-kill boot hang and the first-boot panic (findings, no fix)

`work/evidence/laptop-retest/boot_hang_A13_native.serial.log`: the data disk replays its journal and clears
orphaned inodes ("recovering journal", "Clearing orphaned inode ...", then "clean"): that is the unclean kill
and ext4 handled it. From there it is the same as a normal boot up to 3.169 s (linkerconfig, keystore
`earlyBootEnded -68`, logd reset: all present in healthy boots such as `frontend/logs/Android13.serial.log`,
which also replays a journal). Then the serial console is silent (userspace logs go to logcat, not the
serial port) until the sysrq dumps someone triggered at 78 s and later; the only other lines are
hwservicemanager looking for audio HALs at 78 s and 223 s. So the hang is in Android userland
(system_server/zygote) with nothing in the serial log to tell why; the matching `qemu.log` of that boot is
not among the evidence. Not clearly ours, not changed.
The panic string is in the boot ramdisk's stage 1 (`Cannot mount system directory`): the loop mount
`mount -o loop /boot/android/android/system system` of the system image inside Root.vhd (read through the
`snapshot=on` overlay) failed. Candidates: the loop device not ready yet (busybox `mount -o loop` needs
`/dev/loop*`), a timing matter that `-cpu host` could shift; the system image is not written by the guest, so
a dirty kill cannot corrupt it. Not reproducible; BACKLOG has what to keep and the one cheap mitigation to
try if it returns (retry the loop mount a few times in the patched stage 1).

## 10an. Player window resize on Linux: the picture lagged seconds behind the window

**Report** (owner's recording, Fedora KDE Wayland/Xwayland, 1.45x, Android11 native display, a portrait game
animating at 60 fps; `work/evidence/resize/frames/`, montages `s10_*.png` at 10 fps). 0-1.5 s: window still,
picture fine. 1.6-1.9 s: the corner drag starts; the window shrinks but the picture keeps its size and runs out
of its box (right and bottom cut, "700" coin counter clipped). 2.0-2.4 s: the window is small, the picture is a
smaller box at the top-left of its area with the right part missing (a slice). 2.5 s: the window jumps back up
to a tall size by itself (the aspect snap) and the picture is now far too small, at the top of a mostly black
area. 2.6-4.3 s: the owner drags again; at every step the picture has an older size than the window: too small
with black around it (3.0-3.9 s), or too big and cut (4.1-4.4 s). 4.5-7.0 s: the drag is over, window about
380 px tall; inside a correctly sized narrow portrait box only the top-left of a much larger picture shows (the
gear and "Le" of "Level 3", the sign board), still animating, for the whole 2.5 s to the end of the recording;
grey strips (the player's) left and right, the manager window behind.

**Cause.** QEMU's X11 display thread (`gr_display_x11.c.inc`) ran a full gfxstream layout (`gx_show_in` ->
`setupSubWindow`: stop the post thread, `XMoveResizeWindow` the GL subwindow and wait for its ConfigureNotify,
set the viewport, re-present the last frame with a vsync-blocking swap, 10ag/issue #6 vsync on Linux) for
EVERY ConfigureNotify of its window. A drag sends one per pointer step; at ~25-40 ms per layout the thread fell
seconds behind, showing each old size in turn. The subwindow is a child of our window, so a too-big old size is
clipped to the new box (the cropped slice, anchored top-left) and a too-small one leaves black. Reproduced on
the laptop with our own player window (XResizeWindow in 100 steps of 8 ms, 846x1491 -> 542x450, stopwatch
running): 0.1 s after the drag the display window was 182x324 and gfxstream's subwindow 510x908, at 1 s
382x681, correct only at 3 s (`laptop/b_port_t*.png`, `b_land_t*.png`; montage `lap_before_drag.png`). Windows
does not have it: the player's SetWindowPos sends WM_SIZE synchronously, one layout per size, and vsync is off.

**Fix.** `grx_event` only records the new size (and Expose only sets a flag); `grx_thread` lays out once after
draining the event queue, at the latest size, and repaints once for any number of Expose events (a layout
presents anyway). Same laptop run after: subwindow = display window at 0.1 s, 1 s, 3 s
(`laptop/a_port*_t*.png`, `a_land_t*.png`, montage `lap_after_drag.png`); sampled every 10 steps during
200-step drags the subwindow trailed the window by at most 26 px (one or two steps) and matched 0.3 s after
(`work/rslag.py`). Also:
- `gx_show_in` filled the window when the aspect was within 2 px; at 1.45x the player's box (logical px)
  is up to ~4 physical px off, which drew 2 px black bars top and bottom. Tolerance now 1 % (min 2 px).
- The Linux aspect snap (`_snap_aspect`, 10ag.3) made the side the user changed most drive; with a portrait
  guest the window's minimum width stops the width early, so the width "changed most" and a window dragged
  down to 400 px was snapped back to 950 px (the jump at 2.5 s). `player.snap_target`: when the user made
  the window smaller on both sides, the snap never makes a side bigger than asked (it switches to the other
  side; a width under the minimum is left as pillarbox strips). Laptop: 542x400 now stays 542x414 (the
  minimum), before 542x950 (`laptop/a_snap_*.png` vs `rs0_04_*`). Selftest "player aspect snap keeps a
  shrunk side short (Linux)".

**Verified.** Laptop (AppImage 0.5.0-rs1, fresh instance RS11, DeskClock stopwatch running, portrait via
user_rotation 1 and landscape): the drags above plus single steps 1200x1400 -> 542x400 -> 1200x1500. Windows
(source app, Android11, same stopwatch): programmatic resizes 1000 -> 380 px tall (`wp_*.png`,
`win_after_port.png`) and real mouse drags of the corner through WM_SIZING, portrait and landscape down to the
minimum and back (`wd_*.png`, `wl_*.png`, `win_after_drag_*.png`): picture fills its box at every step.
Not done: a real interactive KWin drag on the laptop (XTest does not work in that session; the test drives
our window with XResizeWindow bursts, which give the same ConfigureNotify stream).

**Review fixes.** (1) The layout's XQueryTree round trip reads events that arrived during the 25-40 ms layout
into Xlib's queue, where poll() cannot see them: the last ConfigureNotify/Expose (or a click) could wait for
the 500 ms poll timeout. The poll timeout is now 0 while `XEventsQueued(QueuedAlready)` is non-zero. Laptop
(rs2), 100-step drags, polled every 5 ms until the subwindow matched the display window: release -> match
0-30 ms over 12 drags (portrait and landscape, shrinking to the minimum and growing to 1400x1000); the first
fix was only checked at 0.3 s after release, not timed finely. (2) A click, wheel or touch-move in the same batch as a resize runs the pending layout first, so
it maps through the new picture rect. (3) `snap_target` takes the narrowest area width the window allows and
clamps to it (pillarbox) so `_snap_size` records the size the window really gets; an unchanged size is left
alone (a later ConfigureNotify with no change made the width drive and grew the height back to 964). The
selftest gains cases the old rule fails: (542x400 from 1200x600, portrait) -> 225x400, old 542x964;
(1500x820 from 1600x900, landscape) -> 1458x820, old 1500x844; a target under the minimum width -> 542x600,
old 400x711; unchanged 542x600 -> kept, old 542x964.

## 10ao. Fixes from the full Windows test of 0.5.0 (`fix-050`)

Evidence in `work/evidence/fix-050/`; the test that found these is `work/evidence/full-test/`.

### 10ao.1 Tiramisu64 from 5.22.290 gets the pinned hotfix lib (Brawl Stars crash loop)

- **Symptom.** Brawl Stars on the source Android 13 (image installed from client build 5.22.290) died in every app process
  forked, SIGSEGV with fault address `0xdead0000` (`full-test/a13_brawl_fresh_logcat.txt`); an Android 13 made from 5.22.296 reached
  the age gate.
- **Cause.** Brawl Stars is an app on BlueStacks' hotfix list (10x), and on an Android 13 image the loader that expects the hook
  library is present regardless of whether the library is. Batch D (10aj.6, M3) limited the 5.22-only Tiramisu64 lib (v2.0.229) to
  images from client build >= 5.22.296 because no HPP game had run with it. Images from 5.22.290 therefore had the hook points but
  no lib. Now that the 296-based image is seen working, that caution is moot.
- **Fix.** `patches/_hpp.py` `FALLBACK_MIN_BUILD` is (5, 22, 290). The pin is unchanged: the lib is only shipped when its sha256 is on
  `patches/assets/hpp_known_libs.json` (v2.0.229 is), unlisted libs still need `--accept-new-hpp-lib`. Images from older builds
  (5.21.x) and unknown builds (empty `client_build`) stay as before: no 5.22-only lib. The state token includes the build, so the
  dev Android 13 re-patched itself on its next start ("image patches updated"). 5.22.290 is the first build with Tiramisu64.
- **Verified live** (source Android13, 5557; `fix-050/`): ramdisk `boot/ost/hpp/libhpp64.so` and the guest's `/data/downloads/.hpp`
  copy both sha256 `ea862b69...` (`a13_hpp_state.txt`); `isHotFixApp` true for Brawl Stars (`a13_isHotFixApp.txt`); Brawl Stars
  launched and stayed alive past 2 minutes with no `Fatal signal`/`dead0000` (`a13_brawl_t25/t85/t125.png`: loading bar 40 %
  and the notification prompt, nothing tapped; `a13_brawl_logcat.txt`). Free Fire MAX reaches its login screen
  (`a13_freefiremax.png`) and Roblox its home screen (`a13_client.png`) after the change; no sign-in, nothing tapped.
- Selftest: the 5.22.290 case now gets the lib and an unlisted hash is still refused; 5.21 and unknown builds get none.

### 10ao.2 Port fields: validation, collisions, clones get free ports

- **Symptoms.** Clicking into the pre-filled ADB port and typing appended (5555 + 5601 = `55555601`), `99999` was saved, and a clone
  was given 5555/5901/4446 and then refused to start because another instance held them.
- **Cause.** `apply_to` did `int(text)` and ignored errors; nothing checked range or collisions; `Store._next_port` only looked at
  the same kind of port of the other *configured* instances (not the derived ones, not ports taken on the machine).
- **Rules** (`config.py`): ADB and monitor ports 1024-65535 (below 1024 is privileged), VNC 5900-65535 (QEMU's display number is
  port - 5900), the monitor port at most 62535 because the controls channel (monitor + 2000) and camera channel (monitor + 3000) are
  derived from it. Integers only (`parse_port`: ASCII digits, no sign/space inside/decimals). A port may not equal another port of
  the same instance, nor any port of any other instance, derived ports included (`Instance.port_map`, `Store.port_conflicts`).
  `Instance.validate` reports range problems; `Store.changed_port_problems` / `Store.update` judge only the ports that changed against the stored instance (10ao.8.2: the first
  version judged all of them, which locked out any instance whose other ports already overlapped); `Store.create` refuses an explicit
  bad ADB port. (`Store.update` compares with the stored object, so the manager checks `changed_port_problems(inst, work)` before it
  copies the edit into the instance.)
- **UI.** The edit/new dialog's port field only takes up to five digits, selects its whole text when it gets focus, and `accept()`
  shows "Invalid port" with the reason (range, not a number, "already used by instance X (monitor)") and does not close. Only the
  ADB port is editable in the dialog; VNC and monitor ports exist only in `instances.conf` and are chosen by the store.
- **Free ports.** New instances and clones pick ADB/VNC/monitor ports with `_free_port`/`_free_monitor`: skip everything any
  instance uses (derived ports too) and anything bound on 127.0.0.1 right now (`qemu_engine._port_in_use`; the clone's monitor
  candidate needs monitor, +2000 and +3000 all free). The New dialog suggests `Store.suggest_adb_port()`.
- Selftest "port fields": bad texts, collisions with another instance's adb/vnc/monitor/controls/camera, own-port clashes, range
  edges, refused updates leave the store unchanged, clones and three more clones get distinct ports, a listening port is skipped,
  and the dialog (in a child process; Qt on offscreen) caps typing, takes digits only and refuses taken ports.
- Not verified: the dialog by hand on screen (only offscreen Qt).

### 10ao.3 The status bar follows the selected tab

- **Symptom.** With two instances open the status bar could read "Pie64 ... adb 5555" while the Android13 tab was in front
  (`full-test/src_diag.png`).
- **Cause.** Every `PlayerPane` connected `statusChanged` straight to the one shared status bar; a background tab's periodic adb
  refresh (and its flash messages) overwrote whatever the tab in front had shown, and a tab switch did not redraw it.
- **Fix** (`player.py`): a pane's status only reaches the bar while that pane is the current tab; `_on_current_tab` shows the new
  tab's last status text at once. Side effect (review L10): a background tab's `flash` messages (rate-limited guest events, adb
  state changes) no longer reach the status bar at all; they still go to its activity log.
- **Verified** (`fix-050/status_check.py`, source app with Pie64 and Android13 open, tab switched every 12 s, bar sampled every
  2 s for 36 s): the bar always named the tab in front (`item3_status_after.txt`). The failing state of 0.5.0 was not re-run
  side by side; the cause is read from the code.

### 10ao.4 Delete can remove the instance's disks

- **Before.** Delete removed only the configuration; the data disk stayed in `instances/<name>/` with no way to remove it from the app.
- **Now.** The confirmation has "Also delete this instance's disks and data (N GB)", off by default (disabled when there is
  nothing to delete). `Store.delete(name, delete_data, running)` removes the configuration, after the data when asked (a failure there
  leaves the configuration so it can be retried).
- **Safety** (`config.py`): the folder is exactly `<instances dir>/<name>` (name must match the instance-name rule, its real path must
  equal the real instances dir + name); a folder that is itself a symlink or a Windows junction/reparse point is refused; the walk
  never follows links: a link inside is removed as a link (target untouched), and it is not counted in the size; a running instance is
  refused (the manager checks before and after the dialog, the store checks again); a data disk configured outside the instance's
  folder is not touched (only `<instances dir>/<name>` is). Read-only files are made writable to delete.
- Selftest "delete with disks" uses a temp data dir with real junctions: size, running refused, default keeps disks, the checkbox
  removes only that folder, an inner link's target and a linked instance folder's target survive, an outside data disk survives,
  names like `..` are refused.
- Not verified: the dialog by hand on screen.

### 10ao.5 "failed to get xsave state: No error" at every stop (WHPX)

- **Symptom.** `logs/<name>.qemu.log` had `qemu-system-x86_64.exe: failed to get xsave state: No error` once per vCPU at every stop
  (hundreds of lines over a few weeks of runs).
- **Where.** QEMU proper, `target/i386/whpx/whpx-all.c` `whpx_get_xsave_state` (not our CPUID 0xD patch from 10p). A temporary
  diagnostic build printed `hr=0x80370301` (`WHV_E_INSUFFICIENT_BUFFER`), `written=2472`, `len=2432`: the buffer is sized from
  CPUID 0xD sub-leaf 0 ECX (2432 bytes on this host) but `WHvGetVirtualProcessorState(XsaveState)` needs 2472 and reports the
  size it wants. Upstream then reports `strerror(errno)` (errno is not set by a COM-style HRESULT, hence "No error"), returns
  `-errno` = 0 (success), leaks the buffer, and the caller ignores the result: the guest's FPU/SSE/AVX state was never read back at
  these syncs (the state QEMU held stayed stale).
- **Fix.** `qemu/apply_to_tree.py` (`bst-patch: xsave get size`): on `WHV_E_INSUFFICIENT_BUFFER` with a plausible reported size
  (<= 1 MiB) reallocate that size and ask once more. A remaining failure still prints, now with the HRESULT and sizes, frees the buffer and
  returns `-EIO`. No change to the set path or the CPUID patch.
- **Verified.** Built with `OST_NO_KILL=1` (`fix-050/qemu_build_xsave.log`). Android7: cold boot to `sys.boot_completed`, `stop`,
  `cont`, `quit`: zero `xsave` lines in the QEMU log (`a7_qemu_after_xsave_fix.log`); the same sequence with the diagnostic build
  printed three. Because the state is now really read back at those syncs, the later live runs in this batch (Android 13 games,
  item 6 tests) double as a regression check.
- Windows/WHPX only: the file is not built on Linux, so there is no Linux compile check for it.

### 10ao.6 Player shortcuts while the keyboard focus is inside the native screen

- **Symptom.** Ctrl+L / Ctrl+Shift+L did nothing with the focus in the native display; they worked with the focus on the Screen tab
  (VNC) or elsewhere in the window.
- **Reproduced** with real input (`fix-050/hotkey_check.py`: `SendInput` with scan codes, `KEYEVENTF_SCANCODE`, a mouse click into the
  screen for the focus; Android7 and Android11): Ctrl+L, Ctrl+Shift+L, Ctrl+Shift+I opened nothing (`hotkey_before.txt`).
- **Cause.** The native screen is QEMU's own child window inside the player. Keys typed into it go to QEMU's window procedure (and to
  Xlib on Linux) and from there to the guest or the controls channel; Qt never sees them, so no `QAction` shortcut fires. This holds
  for every shortcut of the player, not only these two.
- **The shortcuts** (all `QAction`s of `PlayerWindow`): Ctrl+L open a web address in Android, Ctrl+Shift+L launch an app by package
  name, Ctrl+Shift+R rotate, Ctrl+S screenshot, Ctrl+I install APK, Ctrl+Shift+F Files, Ctrl+Shift+I Import files, Ctrl+Shift+P pop
  the screen out / back.
- **Decision: they are reserved by the player.** The front-end tells QEMU its combinations over the controls channel (`hot <mods << 10 |
  evdev> ...`, mods 1 Ctrl, 2 Shift, 4 Alt; up to 32; sent at each connect by `Engine.set_hotkeys`). `gr_render.c` `gr_input_key`
  (the one place both the Win32 child window and the X11 path end up, in evdev codes) tracks the modifiers from the key stream, and a
  press whose exact modifier set matches goes out as `Y <code>` (10ao.8.3; first `H <index>`, which collides with guestlink's
  `H <id> <b64>` completions) instead of to the guest; its auto-repeats and its release are taken
  too. The front-end triggers the `QAction` (`PlayerWindow._on_hotkey`, queued, so the dialog does not run inside the channel's read
  slot). It also works from the popped-out screen window. The modifier keys themselves still reach the guest (a lone Ctrl does
  nothing in Android); the letter does not. A plain letter, or any other modifier combination, is untouched.
- **One exception, for games.** A plain Ctrl+key (not Ctrl+Shift) yields to the game controls when they map that key: Ctrl (crouch) +
  S (back) in a shooter must not take a screenshot. Ctrl+Shift combinations are always the player's.
- Windows: a key event that arrives with scan code 0 (injected by virtual key only) used to be dropped; the scan code is now derived
  with `MapVirtualKeyW`, so such input reaches the guest or a shortcut like any other.
- **Verified** on Android11 with the fixed build (`hotkey_check.py` + the guest's own `getevent`, `a11_getevent_hotkeys.txt`):
  Ctrl+L opens "Open in Android", Ctrl+Shift+L "Launch app", Ctrl+Shift+I the import file dialog, the focus being re-clicked into the
  screen before each chord; the guest saw 3 x LeftCtrl and 2 x LeftShift (down/up) and **no** L or I from the three chords, and
  exactly one L (down/up) from the plain L pressed afterwards (no dialog). Linux: `gr_render.c`/`bst_vmsg.c` compile in
  OpenStacksDev (`qemu_build_linux.log`); the X11 path shares `gr_input_key` and was not run there. Not run live: Ctrl+S, Ctrl+I,
  Ctrl+Shift+R/F/P (same path, codes checked by the selftest), the controls yield rule.

### 10ao.7 Game compatibility guide

- `docs/game_compatibility.md` (linked from the README's feature list): a players' guide, plain language, with a game x Android
  7/9/11/13 table (works / broken / untested + a note), general rules (ARM-only games and houdini, Free Fire on Android 13 #14,
  emulator-refusing games, ARM-only Minecraft #26), which images get the app-patch library, how to pick an image and how to report a
  game, then a short technical section. Everything is marked 0.5.0 / December 2026.
- Source of the results: the full Windows test (`work/evidence/full-test/games_*.txt`, screenshots) plus the 10ao.1 re-check of Brawl
  Stars, Free Fire MAX and Roblox on Android 13. A game/version not tried is "Untested", never guessed. Package names that the
  test files do not show (Hide Ball) are left out of the table.
- Keep it current: a new result is one table cell; a changed fix (e.g. #14, #26) changes the rules-of-thumb text.

**10ao.5 addendum (regression run).** After the xsave fix, with the state really read back: Android13 cold boot, Brawl Stars alive after
90 s and Free Fire MAX at its login screen after 60 s, no `Fatal signal` in logcat (`a13_regress.txt`, `a13_post_xsave_*.png`), and
no `xsave` line in that instance's QEMU log over the boot, both games and a normal stop (`a13_qemu_after_xsave_fix.log`).

## 10ao.8 Review fixes for fix-050

### 10ao.8.1 `apply_to_tree.py`: line endings, failing hunks, the xsave write-back (review H1, L9)

- **H1.** The CPUID 0xD hunk read and wrote `whpx-all.c` in text mode: on Windows that turned the file's LF into CRLF, and the 10ao.5
  xsave hunk (read with `newline=""`) then no longer matched its LF anchors, printed a WARNING and exited 0. The dev tree was
  already patched, so only a fresh tree showed it (CI would have shipped without the xsave fix). Now every whpx hunk reads and
  writes through `read_lf`/`write_lf` (match on LF text, write back with the file's own line ending), each hunk has its own "already
  patched" marker (`Rcx == 0 /* bst-patch */`, `bst-patch: xsave get size`, `bst-patch: xsave unread`), and a hunk that does not
  apply is a failure: `fail()` collects it and `main()` returns 1 (`build.cmd`/`build.sh` stop on it). The main-loop warnings
  went through `fail()` too.
- **Verified** on a fresh copy of `deps/qemu-11.1.0.tar.xz` unpacked in a temp dir, with the MSYS2 ucrt64 Python (the CI one): all
  three whpx hunks apply, the file stays LF, a second run is idempotent (`fresh_tree_apply1.txt`, `fresh_tree_apply2.txt`); a tree with
  an anchor broken on purpose gives `FAILED: ... hunk not found`, exit 1.
- **L9.** If the xsave read fails for real (not the size case, which retries) QEMU's copy of the vCPU's FPU/SSE/AVX state is stale and
  the next register write would have pushed it into the guest. A per-vCPU flag (`bst_xsave_unread`) is set on a failed read
  (or failed decompact), cleared on a good one, and `whpx_set_xsave_state` is skipped while it is set.
- **Only seen on one CPU.** The 2432 vs 2472 byte sizes were measured on an AMD Ryzen 7 7800X3D (Windows 11, WHPX). The retry takes
  the size from the API, so it should hold on other CPUs, but no Intel host was tried (BACKLOG).

### 10ao.8.2 Port edits on instances whose ports already overlap; start-up repair; delete safety (review M2, L8)

- **M2.** The dialog's `port_problem` and `Store.update` judged all five ports, so a 0.5.0 clone (the defaults, same as the original)
  could not be edited at all, not even its RAM, and an out-of-range VNC/monitor port (only settable in `instances.conf`) blocked every
  edit with no UI to fix it. Now only ports that changed are judged (`Store.changed_port_problems(old, new)`; the dialog skips an
  unchanged ADB port; the manager filters the unchanged range errors out of `validate()`), and a rejected store update shows the
  reason instead of raising out of the slot.
- **Repair.** `Store.repair_ports(is_running)` runs when the manager starts: instances are taken oldest folder first (the folder's
  creation time; a clone is newer; name as the tie-break), and an instance whose port clashes with an earlier one (derived controls
  and camera ports included), with its own other ports, or is out of range gets free ports for exactly the clashing kinds (the ADB
  port is kept when it is not the one in conflict). An instance that is running is left alone (QEMU holds its ports; it is tried
  again at the next start). The conf is saved and the status bar says what changed. Live (`overlap_edit_check.txt`, temp conf,
  offscreen manager): with the clone marked running the repair skips it and the Edit flow saves a RAM change (no error box); with
  nothing running the clone got ADB 5555 -> 5558, VNC 70000 -> 5902, monitor 4446 -> 4447, the older instance kept its ports, all ports distinct and valid.
- **L8, delete.** The data-folder delete is also refused when another instance's name differs only by case (on Windows they share
  the folder) and when another instance's `data_disk` lies inside the folder; an empty folder can be removed (the checkbox is enabled
  whenever the folder exists); the dialog shows the exact folder path (text and tooltip), also when `instances_dir` is not the default;
  running is re-checked right before the delete (the store takes the state at call time). Selftest cases for each.

### 10ao.8.3 Shortcuts: protocol, acting pane, yield rule, VK-only keys (review M3, M4, L6, L7)

- **L6.** The out line was `H <index>`, which collides with guestlink's `H <id> <b64>` hcall completions (a two-field `H 26` would
  have been taken for shortcut 26). It is now `Y <code>` with the combination's code (`mods << 10 | evdev`), the front-end keeps a
  code -> key sequence map (no positional list, so an invalid entry cannot shift the others) and accepts exactly two fields; QEMU's
  `hot` parser takes only codes with a known modifier set and a key below 768. Selftest feeds `Y`/`H` lines to a real `Engine`.
- **M3.** A shortcut typed in a popped-out screen acted on the tab in front. `_on_hotkey` now runs the action with the sending pane
  (`PlayerWindow._acting_pane`, consumed by `_with_pane`). Live (`hotkey2_result.txt`, Android11 + Android13 open, Android13 in
  front): Ctrl+L in the main tab acted on Android13; with Android11's screen popped out, Ctrl+L typed into it acted on Android11.
- **M4.** The yield rule was only for plain Ctrl+key. It now applies to any modifier set: a combination goes to the game when its
  controls map the letter or any modifier held (Ctrl crouch + Shift sprint + R is not a rotate). Live: Ctrl+Shift+R rotated with
  nothing mapped, and did not with `cap 19` (R) or `cap 42 54` (Shift) set on the controls channel (rotate calls 1, then still 1).
  The 10ao.6 sentence that Ctrl+Shift is always the player's is superseded by this.
- **L7.** Scan code 0 (VK-only injection): `MapVirtualKeyW(vk, MAPVK_VK_TO_VSC_EX)` with the 0xE0 prefix as the extended bit.
  Measured: for the arrow/navigation VKs it returns the numpad scan code without the prefix (arrows arrived as KP4/KP6/KP8/KP7/KPDOT
  with the first version of the fix), so the extended VKs (PgUp..Down, Insert, Delete, PrtSc, right Ctrl/Alt, numpad divide,
  NumLock, Win keys, Apps) are marked extended by VK. Live with `WM_KEYDOWN`, lParam 0 (`a11_getevent_vk.txt`): Left, Up, Right, Down,
  Home, End, PgUp, PgDn, Insert, Delete and A arrived in the guest as KEY_LEFT ... KEY_DELETE and KEY_A.
- Linux: both QEMU files compile in OpenStacksDev (`qemu_build_linux_review.log`); the review's xsave work is Windows only.

### 10ao.8.4 Compatibility guide corrections (review M5)

- Draw Car: the crash with the Kotlin assertion is the Android 9 result (`games_p9.txt`); on Android 11 the log has the same error and
  the process showed nothing (0 frames), so both are "broken", worded as such. Hide Ball is `com.hide.ball.mod` and only its
  notification prompt was seen (downgraded from "works"). Minecraft on Android 13 is "Untested" (the #26 guess removed). The Android 13
  patch library row says an instance with no recorded download build gets none.
- Free Fire India retested on the fixed Android13 (`a13_ffi_retest.png`, `a13_ffi_retest_logcat.txt`): it still dies with
  `SIGSEGV 0xdead1007` in `UnityMain` (pid 3627) and the launcher comes back, so the missing patch lib was not the cause; the table says
  broken on 13 and no longer ties it to the lib.

## 10ao.9 Re-review fixes: repair order, creation stamp, small items

- **Repair cascade (M-a).** `repair_ports` built its free-port pool from the instances already handled only, so a port picked for an
  older instance could be one a newer, healthy instance already used (A: VNC 70000 -> 5901, then B: 5901 -> 5902), and with B running A
  could be given B's port. The pool is now every other instance's current ports plus what is already accepted, and running
  instances are accepted first (stopped ones give way to them, whatever their age), then the rest oldest first. Reviewer's PoC
  (`cascade2.py`): A gets 5902, B untouched, with B stopped or running (`cascade2_after.txt`). It is a selftest case now, with the
  running-newer-keeps case. (So in `overlap_edit_check.txt` the instance marked running keeps 5555 and the stopped original moves.)
- **Creation stamp (M-b).** `st_ctime` changes on Linux when the folder's contents change and folder-less instances sorted last. The
  conf now has `created` (epoch seconds), set at create and clone. Instances without one get it in `repair_ports`: the folder's
  birth time when the OS has it for all of them (Windows), otherwise the order of their ADB ports (stamps 1, 2, ..., older than anything
  made later); it is saved with the repair.
- **Repair notice (L-b).** Besides the status bar: each changed instance's activity log gets the line, and a non-modal dialog lists
  what moved (a changed ADB port breaks `adb connect` lines). If the conf cannot be saved the in-memory ports and stamps are put back
  and the message says nothing was changed.
- **L-a** `changed_port_problems` reports each own-port clash once (sorted pair, set). **L-d** delete is also refused when another
  instance's shared folder lies inside the folder, and a relative `data_disk` is resolved against the instances dir and the assets
  dir. **L-e** `_on_hotkey` and its queued call check the pane is still a tab. **L-f** Draw Car row: Android 9 and 11 both "the app's own
  Kotlin error, comes back showing nothing".
- **L-c** a reset-level register write (`level >= WHPX_LEVEL_RESET_STATE`) clears `bst_xsave_unread` (hunk `bst-patch: xsave reset`),
  verified on a fresh tree with the ucrt64 Python (all four whpx hunks, idempotent; `fresh_tree_apply_review2.txt`) and built.
  **L-g** the Kconfig/meson appends and the top `meson.build` write keep LF (`newline="\n"`); the fresh tree's files are plain LF.

## 10ap. Instance manager layout refresh (`ui-manager`)

The manager's `QListWidget` + button row became a multi-instance-manager layout: toolbar (Select all, Sort by, Search), a scrolling list of
`InstanceRow` widgets (checkbox, thumbnail, name, Android label, Start/Stop, settings, clone, delete, expand chevron), and a bottom bar
(+ Instance, batch Start/Stop/Delete of the ticked rows, version, app Settings, About). View only: every action still calls the same
`_launch/_stop/_clone/_delete/_edit_settings/_set_default/_open_player/_new` code; those now take an optional instance name so rows and
batch actions need no "current item". `manager_ui.py` holds the colour tokens (dark and light), the single stylesheet (set on the central
widget only, so dialogs keep the app look) and the row. New line icons (`gear clone trash chevron_* search info plus monitor`) in `icons.py`.
Below 640 px the Android label moves under the name, below 560 px the small thumbnail goes (the details panel keeps the big one).

### 10ap.1 Frameless manager, themed status bar (live feedback)
- The status bar is styled from the same tokens as the bottom bar (`statusbar_stylesheet`), grip off; the window draws a 1 px outline in
  `border` (paintEvent) and the title bar, rows, bottom bar and status bar are the only things on screen, so no un-themed strip remains.
- The manager is frameless with its own `TitleBar` (icon + OpenStacks, help = About, menu = Settings/About, minimize, maximize/restore,
  close). Move = `QWindow.startSystemMove()`, edge/corner resize = `startSystemResize()` from an application event filter (5 px zone,
  resize cursors, none while maximized), double-click title = maximize. Window title is still set (taskbar, Alt+Tab); Qt keeps
  WS_SYSMENU/WS_MINIMIZEBOX on the frameless window (checked with GetWindowLong), so taskbar minimize and Alt+F4 work.
  Not done: WS_THICKFRAME / DWM shadow and rounded corners (needs WM_NCCALCSIZE handling; nice-to-have).
- Escape hatches: `OST_NATIVE_FRAME=1`, and `_go_native()` when `startSystemMove()` returns False.
- A row's Android label comes from `Instance.image` (`config.py`, default `Pie64` when the conf has no `image=` key). Rvc64_2 in
  `frontend/instances.conf` has no `image=` line, so it is a Pie64 instance as far as the app is concerned (it boots the Pie64 assets).

### 10ap.2 Windows title bar done the native way; combo arrow
- `FramelessWindowHint` drops WS_CAPTION/WS_THICKFRAME, which killed edge resize, Aero Snap and the min/max animations. On Windows the
  manager now keeps the normal styles and hides the frame in `nativeEvent` (`winframe.py`): `WM_NCCALCSIZE` (wParam TRUE) returns 0 so the
  client area is the whole window, and when maximized the rect is set to the monitor's work area (-1 px at the bottom for an auto-hide
  taskbar); `WM_NCHITTEST` gives resize borders (SM_CXSIZEFRAME + SM_CXPADDEDBORDER at the window's DPI), HTCAPTION for the title bar
  outside its buttons (drag, Snap, double-click maximize, system menu) and HTCLIENT elsewhere. DWM supplies shadow, border (theme
  colour, attribute 34), Windows 11 round corners (33) and dark title colours (20) via `apply_dwm`. The window is asked for its size again
  after the first `WM_NCCALCSIZE` (it is created for client + frame, so it came out 16x39 px too large). Linux keeps the frameless +
  startSystemMove/startSystemResize path; `OST_NATIVE_FRAME=1` still restores the normal frame. No HTMAXBUTTON (snap-layout flyout).
- Live check, `work/evidence/ui-manager/live_test.py` (real mouse input through `SetCursorPos`/`mouse_event`, dark and light, 19 checks):
  styles CAPTION|THICKFRAME|MIN|MAX present; corner and left-edge resize; drag to the left screen edge snaps to half the work area and
  dragging away restores the size; double-click title maximizes and restores; maximized client == work area; 3 max/restore cycles and a
  minimize/restore leave the size unchanged; clicks on our maximize/minimize buttons work; captures are not black. Animations not asserted.
- Sort combo: own `::drop-down` (26 px, no border) and `::down-arrow` (our chevron rendered to a PNG in the temp dir, theme colours, hover /
  open / disabled variants) plus a styled popup list in both themes; the old native arrow is gone.

### 10ap.3 New/Edit instance dialog, one theme for all dialogs
- `instance_dialog.py` (moved out of `manager.py`, same widget names and `apply_to`): a short default view (Name, Android version for new
  instances, CPU cores and Memory presets capped at the host's cores/RAM, Resolution as orientation + size presets, DPI 160/240/320, Instance
  count for new) and an "Advanced settings" scroll area with sections: Performance (vCPUs, RAM, CPU model), Display (resolution, DPI exact),
  Graphics (GPU renderer; shown disabled with the reason where only gfxstream exists), Peripherals (microphone, camera, gamepad), Desktop
  integration (clipboard, links from Android, notifications), Files (shared folder, read-only), Network and ports (ADB port), System (reported
  version, PCI devices, extra -append). "Custom" in a preset combo opens the matching exact field. Port validation and saving are unchanged;
  an old-vs-new run of the same choices (git master's dialog) gave identical Instances; selftest `instance dialog` covers the round trip.
  The dialog stays under 680 px high (advanced area scrolls). New instances now also store the options `Store.create()` has no argument for
  (renderer, notifications, microphone, camera, gamepad, clipboard, links, shared folder): the old New dialog showed them but dropped them.
  "Instance count" creates name, name_2, ... with the next free ADB port each (the store picks VNC/monitor ports).
- `theme.py` is the single place for colours (TOKENS), the application stylesheet (manager rules scoped by object name, dialog rules by
  `QDialog`), the dialog palette, and the `Framer`: an application event filter that gives every top-level `QDialog` (ours, QMessageBox,
  QInputDialog, the player's and the controls editor's) a themed title bar (title + close), and `ProgressDialog` (replaces QProgressDialog,
  which lays its children out by hand). Windows: real window styles + `winframe.DialogNativeFilter` (NCCALCSIZE/NCHITTEST, DWM shadow,
  round corners); elsewhere frameless + `startSystemMove` + a painted outline. `OST_NATIVE_FRAME=1`: normal frame, still themed inside.
  QFileDialog stays native (the platform's own picker). The player window is not a QDialog and matches no rule (grab with and without the
  stylesheet is pixel-identical, `work/evidence/ui-manager/player_check.py`).
- Selftest gotcha: a check that needs a widget `QApplication` must run before the camera checks (they create a GUI-less one; creating widgets
  on it aborts the process with 0xC0000409), so `check_instance_dialog` runs early.

### 10ap.4 Dialog fixes
- QDialogButtonBox (QMessageBox) sized its buttons before our padding and the bold default applied, so "Keep running" was clipped in the
  player's close box. `Framer.fit_buttons` gives every dialog button at least its own `sizeHint` width after polish (and the dialog the room);
  the selftest `dialog buttons fit their text` and `work/evidence/ui-manager/clip_sweep.py` (every dialog, both themes) cover it. Advanced
  fields of the instance dialog share one width and label column; the expanded New dialog is centred and then kept inside the screen.

### 10ap.5 Player: themed title bar, two layouts, new icon set
- **Layouts** (`GlobalSettings.player_layout`, Settings > Appearance > Player layout, and the player's menu > Player layout; default
  `simple`): *Simple* = one window per instance (the manager opens a second window for a second instance), no tab bars, the Android screen
  fills the window, logs come from the menu (Logs and views); *Complex* = the previous player (tab per instance, Screen / Console /
  Diagnostics / Activity), restyled. Both are the same `PlayerWindow` class with `layout_mode`, so the side panel, its actions, the
  shortcuts, the close dialog and the aspect logic are shared, not copied.
- **Chrome** (`chrome.py`): `PlayerTitleBar` (logo, name + "Android version . OpenStacks version", back, menu, minimize, maximize, close, collapse
  side panel) and `ChromeMixin`. Windows: the real window styles stay and `winframe.handle` hides the frame (NCCALCSIZE / NCHITTEST). The
  Android screen is a native child window, so the window keeps a 5 px margin of its own as the resize border (`chrome_border`; a child
  would swallow the hit test at the edge). The window is created for client + frame, so the size the caller asked for is remembered in
  `setVisible` and applied again after the first NCCALCSIZE. Qt then reports a frameGeometry smaller than geometry; `_restore_geometry`
  counts no frame while the custom chrome is on. Elsewhere: FramelessWindowHint + startSystemMove / startSystemResize (5 px zone, event
  filter). `OST_NATIVE_FRAME=1` keeps the normal frame. Not run on Linux yet.
- **Full screen is new** (the player had none): rail button, F11 / Alt+Enter, Esc. Keys typed into the Android screen never reach Qt, and
  QEMU's hotkey route only knows combinations with a modifier (`Engine.hot_code`), so the registered shortcut is Alt+Enter; F11 and Esc work
  when the window itself has focus. No title bar, side panel or status bar in full screen.
- **Side panel**: 50 px, 24 px icons, collapse toggle in the title bar (keeps the aspect), settings button (instance settings, through
  `PlayerWindow.settingsRequested` to the manager's dialog), Android Back / Home / Recents at the bottom, tools scroll when short.
- **Icons** (`icons.py`, rewritten): one 24 px grid with a 2 px margin, 1.5 px stroke, round caps and joins, outline metaphors, Normal /
  hover / disabled looks, the "on" states (microphone, camera) in the accent colour, a red dot for "in use". `python -m openstacks.icons
  sheet.png` writes a contact sheet (both themes, 1x, 2x and the 18 px size the UI uses).
- **Live check** (`work/evidence/ui-manager/live_player.py`: a copy of instances.conf, Pie64 and Android13 started, real mouse and keys,
  57 checks in dark, a subset in light): display renders and takes clicks and keys (getevent in the guest), rotation both ways reshapes the
  window, collapse, full screen in and out (button, Alt+Enter from the screen, F11, Esc), double-click title / buttons maximize and
  restore, Aero Snap, drag away, corner resize keeps the guest aspect, minimize / restore, window styles, two instances = two windows,
  Complex layout (tabs, logs, display, clicks), menu switch between layouts, close dialog, Shut down.

### 10ap.6 Side panel: smaller, always fits
- Panel 40 px wide, buttons 34 px, glyphs 20 px (was 50 / 42 / 24). `icons.icon(name, color, px)` draws the 24-grid artwork at the shown size with
  the stroke widened by 24/px, so the line stays 1.5 px at 1x and 2x (no resampled, blurry lines); the panel icons all come from one helper
  (`PlayerWindow._ricon` / `_refresh_icons`), so every state (mic on / off / live, camera, volume muted) has the same size.
- The "tiny mic above the gear" was not a size bug: the tool group sat in a scroll area with a fixed minimum height, so on a short window the
  mic, camera and input buttons were cut off at the viewport edge. Now `RailScroll` tells the window its height and `_rescale_rail` shrinks the
  tool buttons (down to 24 px / 16 px glyphs) to fit; only below that does the group scroll (wheel; no scroll bar; small up / down arrows
  show what is out of view). Settings and Android Back / Home / Recents stay pinned at full size.
- Title bar: Simple shows the Android version only ("Pie 64-bit"), Complex just "OpenStacks Player"; the version stays in About.

### 10ap.7 Display background follows the theme
- The bars around the Android picture (letterbox / pillarbox, the window before the first frame, while it turns or resizes, full screen) were
  fixed grey / black in three places: the Qt widgets (`NativeDisplay.paintEvent` used the palette window colour, `VncDisplay` `#101014`) and
  QEMU's own screen window (`gr_render.c` `WM_ERASEBKGND` painted `BLACK_BRUSH`; the X11 window was created with `BlackPixel`). The gfxstream /
  BlueStacks child window sits exactly on the picture and has no bars of its own; the renderer (`ost_renderer.cpp`) clears nothing.
- One colour, `display_bg` in `theme.TOKENS` (dark `#13142b`, light `#dadeef`: a little darker than the window background, next to the side
  panel). Qt: `NativeDisplay.set_bg` / `VncDisplay.set_bg` through `PlayerPane.apply_display_bg`, called when a pane opens and on every theme
  change (`PlayerWindow.apply_theme`). QEMU: `GR_BG=rrggbb` in the environment at launch (`qemu_engine.display_bg`, set from the theme by the
  manager) and, live, the controls-channel line **`bg <rrggbb>`**: exactly six hex digits, anything else ignored (`bst_vmsg.c`, then
  `gr_render_set_bg`, thread-safe). Windows: the host window is invalidated (`WM_APP + 3`) and `WM_ERASEBKGND` fills with the colour (the
  BlueStacks-DLL path now fills the bars too); X11: `XSetWindowBackground` + `XClearWindow` on the display thread (compiled with the rest on
  Windows only; the Linux side is unbuilt here). `Engine.set_bg` sends it again when a new QEMU connects. No colour given (an old front-end) =
  black, as before.
- Live check (`work/evidence/ui-manager/live_bg.py`: Pie64, pixel samples of the real window): bar beside the picture and QEMU's own
  letterbox (the aspect is forced off to expose it) in landscape and portrait, full screen, after a live theme switch, in both player layouts,
  the bar never black while rotating.

### 10ap.8 Frameless resize zone, compact title text
- User test on Fedora: the 5 px resize edge of the frameless windows could hardly be grabbed. One helper, `chrome.EdgeResize` (manager and player share
  it; the duplicated filter code in `ManagerWindow` and `ChromeMixin` is gone): 10 logical px along a side (scales with the screen DPI), 16 px along
  each side of a corner. An application-wide filter takes the press over any child widget; a 40 ms timer follows the pointer for the cursor (mouse
  move events only reach widgets that track the mouse). The player's Android screen is a native child that takes its own events, so the player keeps a
  reserved margin of `CHROME_BORDER` = 8 px (panel colour, 1 px outline off Windows) around it; the Windows hit-test border of the manager is
  SM_CXSIZEFRAME + SM_CXPADDEDBORDER (8 px at 100 %) and the player's is now the same 8 px. Dialogs are fixed-size and have no resize zone.
- `OST_FORCE_FRAMELESS=1` runs the non-Windows path on Windows. `work/evidence/ui-manager/edge_test.py` drives it with real mouse input: grabs at 3, 6
  and 9 px from every edge and corner of the manager and the player, checking the size change and the cursor shape.
- Title text: the player title's name and subtitle are one compact block (zero spacing and margins, fixed fonts, label height = the font's line
  height, centred in the bar).

### 10ap.9 Player resize on Windows: no calls into QEMU during the size loop
- **Superseded by 10ap.10** (the user's re-test: still broken, and the title bar no longer dragged the window). The diagnosis below was
  half right; the fix (`WA_NativeWindow` on the display) caused the title-bar regression and did not stop the see-through chrome.
- Report: dragging an edge of the player on Windows lagged, the window stopped repainting (the title bar and rail were not drawn while the frame
  followed the cursor), the edge ended far from the cursor. The screen recording shows the new frame outline but the old content.
- Cause: every resize step re-laid the embedded renderer window out (`NativeDisplay._layout` -> `container.setGeometry`), and moving or resizing a window
  of another process is a synchronous call that waits for that process's display thread, which is busy rendering / presenting. Windows' modal
  size loop (WM_ENTERSIZEMOVE .. WM_EXITSIZEMOVE) runs on the UI thread, so one slow QEMU frame per mouse step stalled it. (`_poll` also asked the
  foreign window for its title, i.e. WM_GETTEXT, every 250 ms.) The WM_SIZING aspect handling itself was fine: no programmatic resizing happens in
  the loop.
- Fix: `PlayerWindow.nativeEvent` tells every `NativeDisplay` when the loop starts / ends (`hold_layout`); while held it does not touch the
  renderer window (it keeps its last rect; `NativeDisplay` has an HWND of its own on Windows, so Windows clips it to the widget and it cannot cover the
  side panel) and skips the title poll; one layout when the loop ends. `OST_NO_HOLD=1` restores the old behaviour for tests.
- Test (`work/evidence/ui-manager/drag_live.py`): Pie64 running, slow continuous drags (60 steps, 25 ms) with real mouse input on every edge and
  corner, both layouts, both orientations; every step samples the cursor and GetWindowRect: the dragged edge stays within 14 px of the cursor,
  the size is monotonic. To reproduce the stall a helper thread suspends QEMU's display thread for 120 ms every 500 ms during the drag
  (`SuspendThread`), with and without the fix.
- Result: with the fix, slow continuous drags with real mouse input (Pie64 running, QEMU's display thread suspended for 120 ms every 500 ms during the drag)
  kept the dragged edge within 6-10 px of the cursor with no oscillation, and the player repainted its title bar, side panel and status bar all the way
  (`v9/drag-right-edge-fixed.gif`); without the fix and a heavier stall (250 ms of every 500 ms) the player stopped responding altogether. Normal drags:
  simple and complex layout, landscape and portrait, right edge, bottom edge and corner: edge within 3 px of the cursor. A drag that makes the window
  taller than the desktop cannot follow (the aspect lock caps the height at the work area); that is by design, not tracked as an error.
  The manager (Windows native path): 15 of 16 drags clean; the bottom-edge drag up to the work-area limit shows 1-2 px jitter at the limit.

### 10ap.10 Player resize on Windows, done right; title-bar drag back
- **The size-loop workaround below (screenshot stand-in, QEMU's window hidden during the drag) is superseded by 10ap.11** and removed: the real
  cause was the window having no non-client area at all. The title-bar part (no `WA_NativeWindow`) stands.
- **Reports.** (1) Dragging an edge of the player was "very broken": the screen recording (c910d5f, Android11) shows the frame outline at the cursor
  but the title bar, side panel and status bar see-through (the windows behind show), only the Android picture drawn, and the size jumping between
  states. (2) After 2c6c96a (10ap.9) resizing was still bad and the title bar no longer moved the window at all.
- **Title bar (2c6c96a's regression).** 10ap.9 set `WA_NativeWindow` on `NativeDisplay`. Qt then makes every ancestor *and their siblings*
  native: the title bar became a child HWND of its own (EnumChildWindows: 16 Qt child windows, `WindowFromPoint` over the title = that
  child, its `WM_NCHITTEST` = HTCLIENT). Windows sends the hit test to the child under the cursor, so the top-level's HTCAPTION never
  happened: no drag, no double-click maximize, no snap. Without the attribute the only child HWND is QEMU's `gr_renderHostWnd` (Qt's window
  container parents a foreign window to the top-level, not to the container), and the title hit test is HTCAPTION again. Reverted.
- **Resize, measured** (`work/evidence/ui-manager/v10/`, Pie64, real mouse input through `SendInput`, a fast bottom-right drag of 300 events
  ~2-8 ms apart, the window rect and the screen sampled during the drag):
  | variant | edge behind cursor | chrome on screen |
  |---|---|---|
  | c910d5f as shipped | up to 124-202 px, catching up after the mouse stops | see-through most frames (= the user's GIF) |
  | aspect handling off (`_aspect_chrome` -> None) | 135 px | see-through |
  | QEMU window not laid out during the drag | 5-6 px | **still see-through** |
  | same + `SWP_ASYNCWINDOWPOS` instead of Qt's `setGeometry` | 184 px | see-through |
  | QEMU window released from the player | 9 px | painted every frame |
  | QEMU window hidden (`ShowWindowAsync`) during the drag | 5 px | painted every frame |
  | the manager (no foreign child) | 4 px | painted |
  Two causes, both from QEMU's window being a child window of another process: (a) each layout step resizes it, and its `WM_SIZE`
  (gr_render.c `gr_layout` -> `gx_show_in` -> gfxstream re-creates its subwindow surface) runs on QEMU's thread while our UI thread waits
  (the two threads' input queues are attached by the cross-process parent/child link, so `SWP_ASYNCWINDOWPOS` does not help); and (b) while that
  child is shown, the top-level's own repaints do not reach the screen during the size loop, even with the child left alone (Qt painted
  every step: 140 resize / 141 paint events of the window in one drag), so the frame grew around a see-through window. The WM_SIZING aspect
  code was not involved (same result with it off), and nothing resizes the window programmatically inside the loop on Windows.
- **Fix** (`NativeDisplay.size_loop`, called from `PlayerWindow.nativeEvent` and the pop-out `ScreenWindow`): when Windows' size loop
  starts from a border (`WM_ENTERSIZEMOVE` with the window's own hit test at the cursor = HTLEFT..HTBOTTOMRIGHT; the first `WM_SIZING`
  for keyboard sizing) the display takes a screenshot of the picture (GDI `BitBlt` from the screen, ~10-20 ms: the renderer presents through
  DXGI, so the window's own DC is empty), hides QEMU's window with `ShowWindowAsync` (posted, never waits) and draws the screenshot scaled
  into its target rect while the edge moves; no layout and no `GetWindowText` poll into QEMU's window meanwhile. `WM_EXITSIZEMOVE`: one
  layout, `ShowWindowAsync(SW_SHOWNA)`, the screenshot dropped 400 ms later (QEMU's window covers it by then; gfxstream re-presents the last
  frame when its window is shown, `gx_repaint`). A move by the title bar never hides anything (DWM moves the surface). Safety net: if the
  loop's end were missed, the display's 250 ms poll ends the hold once our thread no longer has the mouse capture. `OST_SIZE_LIVE=1`
  keeps the old live layout (comparison). Linux is untouched (no size loop there).
- **Live check** (`work/evidence/ui-manager/v10/`: `h.py` = the app with an exec socket, `verify.py` + `rec.py` + `final_misc.py` +
  `final_mgr.py`, run by `final_all.py`, log `final_all.log`): Pie64, Simple and Complex layouts, landscape and portrait. Per combination: title
  drag 1:1; 12 border drags (four edges out and in, four corners), 60 steps of 22 ms: the dragged edge within 3 px of the cursor, sizes monotonic,
  the area at the guest's aspect (<1 %), afterwards the picture fills the area (<= 1 px bar) and QEMU's window sits on it, shown. Screen recordings
  (`rec_<layout>_<orientation>_<what>.gif` + frames): slow corner, fast corner, left edge, top edge, title drag: title bar, side panel / border
  and status bar painted in every frame (pixel probes at the window's current rect, 9 px inside the moving edges: the compositor shows the
  window one frame, 2-5 px, behind GetWindowRect). Also: Aero Snap by dragging to the left edge of the left monitor and away again (size
  restored), double-click maximize / restore, minimize button / restore, side-panel Home (Settings -> launcher in the guest), a click on the
  screen arrives as touch (getevent), the manager's title drag and edge resizes unchanged (<= 3 px).
  Result: 202 of 203 checks pass; the one miss is a portrait recording whose window ran past the bottom of the screen (probes off-screen; the
  frames show the chrome painted). Android13 (`a13run.py`): title drag, corner and left-edge drags, slow / fast / title recordings, 10 of 10.
  The picture is a still for the length of a drag (the guest keeps running; it comes back live on release). Not re-run: `OST_NATIVE_FRAME=1`
  (same messages, so the same path) and the Linux build (untouched code path).
- Not changed: dragging a top or bottom edge into the screen edge triggers Windows 11's vertical snap (full work-area height at the old
  width), which bypasses WM_SIZING, so the picture gets bars until the next resize. Pre-existing.

### 10ap.11 Player resize on Windows: the real cause (client area = whole window)
- **Root cause.** `winframe.handle` answered `WM_NCCALCSIZE` with "client = the whole window rect", so the window had **no non-client
  area at all**. Windows' modal size loop then stops jumping to the latest mouse position: it works through the queued mouse moves one by
  one (a fast drag of 300 input events gave ~200 size steps instead of ~100, and the rect proposed in `WM_SIZING` trailed the live cursor
  more with every step). As long as a step is cheap nobody notices; any per-step work on the UI thread (re-layout of the window and of
  QEMU's display window, paint, Python handlers; much more on a slower machine or with the in-process screen recorder of 10ap.9/10) makes
  the edge fall behind and keep catching up long after the mouse stops, and the window's own repaints did not get on screen in time
  (the see-through title bar / side panel). QEMU's child window is **not** needed for it: with QEMU's window hidden the same lag appears;
  hiding it (10ap.10) only helped because it made each step cheaper. Master's player has the native frame (non-client area), which is
  why the same QEMU binary and the same per-step `setGeometry` were fine there.
- **Fix.** Keep the standard left / right / bottom frame as non-client: `WM_NCCALCSIZE` calls `DefWindowProc` and only puts the top back
  (the caption goes), as Windows Terminal does. On Windows 10/11 that frame is the invisible resize border outside the 1 px DWM outline
  (`DWMWA_EXTENDED_FRAME_BOUNDS` is 7 px inside `GetWindowRect` on those sides), so the window looks the same (cropped frames compared).
  Maximized: unchanged (work area). Dialogs (not resizable) keep client = whole window (no size loop). `_hit`: left / right / bottom =
  outside the client rect, plus the player's own `chrome_border` margin inside it; top = inside (margin or the standard width).
  `NativeDisplay.size_loop`, the screenshot stand-in, `_sizing_by_mouse` and `OST_SIZE_LIVE` are removed (native.py / player.py back to
  c910d5f): the picture is live during the drag again, QEMU's window is laid out on every step like on master.
- **Variables, one at a time** (Pie64, Simple layout, fast bottom-right / right drags, magenta backdrop; `work/evidence/ui-manager/v12/`).
  In-process recorder (the v10/v11 harness, where the capture thread makes every step slow):
  | WM_NCCALCSIZE / DWM variant | edge lag max / mean px | after the mouse stops | see-through frames |
  |---|---|---|---|
  | client = whole window (c910d5f..5719a53 with `OST_SIZE_LIVE=1`) | 132-153 / 71-78 | 125-146 | 27-35 of ~125 |
  | same, `DwmExtendFrameIntoClientArea` margins 0 instead of top 1 | 141-151 / 75 | 139-148 | 18-23 |
  | `DefWindowProc` frame computed, then client set back to the whole window | 150 / 75-77 | 145-148 | 23-26 |
  | not handled (native frame visible) | 13-14 / 3 | 0 | 0 |
  | `DefWindowProc` frame, top restored (**the fix**) | 13-15 / 3 | 0-4 | 0 |
  | client inset 8,0,8,8 by hand (no DefWindowProc) | 15-17 / 3 | 1-4 | 0 |
  | client inset 1 px at the bottom only | 14-16 / 3 | 0-4 | 0 (but the 1 px strip draws dark at the corner) |
  So the variable is "is there any non-client area", not DWM margins, not DefWindowProc, not QEMU. Out-of-process recorder
  (`ext_drag.py`: input + capture in a separate process) with an artificial per-step cost (busy loop in the player's resize event):
  | per-step cost | old frame: lag max / mean, after stop, size steps | fix: lag max / mean, after stop, size steps |
  |---|---|---|
  | 0 ms | 3-4 / 1.8, 0-1, 205-211 | 2-5 / 1.9, 0-1, 110 |
  | 15 ms | 36-45 / 19-20, 31-36, 195-201 | 6 / 3, 0-1, 103 |
  | 30 ms | 139-140 / 69-71, 135, 189-190 | 5 / 1.3, 1-2, 89-93 |
  | 30 ms, QEMU's window hidden | 147 / 74, 141, 196 | 5 / 2.2, 2, 74 |
- **Live check** (`v12/suite.py` in `h.py`, log `full.log`, table `table_full.json`; Pie64, real mouse input, Simple and Complex, landscape and
  portrait): 12 slow edge / corner drags per combination (edge within 8 px, monotonic, aspect, afterwards the picture fills the area and
  QEMU's window sits on it); fast drags of all four edges and corners plus slow BR / L / T and a title drag with the out-of-process
  recorder and the magenta backdrop: the driving edge within 1-6 px of the cursor (mean <= 2), 0 see-through frames in all 48 recordings.
  The ten "failures" in the log are portrait corner drags where the scripted cursor path is not at the guest's aspect: the window height
  follows the width (aspect lock), so the cursor's y is off by design; x (the driving side) is within 1-2 px. During a border drag
  QEMU's window stays shown and is resized ~40 times (live picture); title drag 1:1; Aero Snap to the left monitor and back (size
  restored); double-click maximize / restore; minimize / restore; side-panel Home; taps reach the guest (getevent); manager title drag
  and edge drags <= 3 px. `OST_NATIVE_FRAME=1` (`native.log`): landscape, both layouts, the same slow and fast drags, 120 of 120, plus
  double-click maximize / restore and a tap. Not re-run: full screen (F11 / Alt+Enter; the window loses WS_THICKFRAME there, so
  `DefWindowProc` gives no border), Android 11/13 instances, other DPIs and Windows 10, the Linux build (untouched path).
- Harness lesson: the v10/v11 recorders grabbed the screen from a thread inside the app, which holds the GIL ~40 ms per grab and slows
  every size step; that magnified the bug (and is why the 10ap.10 numbers were so large). `ext_drag.py` records from its own process.



## 10aq. First-launch setup, offline mode, images without the internet, BlueStacks import (`first-launch`)

### 10aq.1 Setup screen (`setup.py`)
A themed `QDialog` (the app's dialog frame), step indicator and Back / Next: **Welcome** (theme System / Light / Dark, applied live),
**Internet** (Online | Offline cards; separate checkbox "Block internet inside Android too"), **Online features** (one switch per feature, each
with what it does and the host it contacts; skipped when Offline), **Get started** (Create an instance = the normal New instance dialog,
Import from BlueStacks, Skip). Settings > Internet has the same switches and "Run setup again...". Nothing is saved before the step to
Get started (`commit()` writes the choices, `setup_done=true`); until then `netpolicy.hold(True)` keeps the whole app offline, so closing the
setup early leaves a quiet app and the setup shows again next time. First launch = no `setup_done` and no instances
(`Store.needs_setup()`); a user who already has instances is marked done silently with today's settings (everything online).
New global settings: `setup_done offline images_download third_party_downloads block_guest_net` (+ the existing `controls_download`,
`online_refresh`, `follow_lib_updates`, `update_check`); new instance setting `block_net`.

### 10aq.2 Network policy (`netpolicy.py` over `patches/_net.py`)
`_net.py` (stdlib only, shared by the front-end and the in-process patches) owns the policy and the only `urlopen`: `_net.urlopen(feature, req,
timeout, opener=None)` raises `OfflineError("<feature> is turned off in Settings")` (an `OSError`; " (OpenStacks is set to Offline)" is added
when the master switch is the reason) before any socket is touched. Features and their switches: `images` (images_download), `controls`
(controls_download), `hotfix` (online_refresh), `update` (update_check), `thirdparty` (third_party_downloads: Lawnchair, Magisk, adb
platform-tools); `offline` overrides all. `hotfix.configure(g)` (already called at manager start, player start, Settings save, CLI tools)
pushes the settings in; patches read the same module (`import _net`) and the env `OST_NET_BLOCK` mirrors it for child processes.
Routed through it: images.py (`_open`, install start), `_hpp._get`, controls/cloud.py (`fetch` returns "offline" without recording a failure),
updatecheck.py, magisk.py, checks.py, `_lib.fetch`. Selftest `every outbound request goes through netpolicy` greps for any other
`urlopen`/`opener.open`. Not covered on purpose: 127.0.0.1 traffic and links opened in the user's own browser. UI: the preflight's "Download
platform-tools" button is hidden when blocked; the image dialogs explain what is off.
**Block internet inside Android**: `restrict=on` on the user netdev (`qemu_engine.guest_net_blocked`: instance `block_net` or global). The
`hostfwd` adb port, the controls channel, monitor and VNC are untouched (verified: boot, adb, `ping 8.8.8.8` gets no answer).

### 10aq.3 Images while offline (`images.py`, `imageflow.py`)
Sources: **download** (needs `images` allowed), **installed BlueStacks** (`install_from_bluestacks`: reads Engine/<Image>/fastboot.vdi for the boot
files, copies Root.vhd / Data_orig.vhdx / oem files, then runs the patches; BlueStacks is only read; Windows only, hidden elsewhere; before
this an installed-engine build was never patched), **a downloaded installer** (`install_from_file`: `identify_installer` matches size then md5
against every catalog build, refuses wrong / damaged / other-image files; unpack + patch as a download; the user's file is never deleted).
The instance dialog shows an "Image source" row for an image that is not installed; `ImageSourceDialog` asks otherwise (setup, import).
Patches offline: `_lib.fetch` uses the deps cache, else raises OfflineError; `10_debloat_lawnchair` then skips the launcher swap **and keeps
BlueStacks' launchers** (otherwise the image has none), `30_hpp_hotfix` uses the rule snapshot and ships no lib; each calls `_net.note(...)`.
`apply_patches(info=)` returns the notes, stored in `manifest.source.notes` (and the instance's Activity log). The patch fingerprint does not
contain the network state, so nothing re-patches in a loop (selftest: `ensure_patched` returns None for an offline-patched image). Once the
matching switches allow it, the manager shows a one-line bar (`images.pending_online_fixes`) with "Apply them now" = the normal `repatch`.

### 10aq.4 Import from BlueStacks (`bsimport.py`, `importdlg.py`)
Reads only `display_name cpus ram fb_width fb_height dpi` per `bst.instance.<name>.*` of `ProgramData/BlueStacks_nxt/bluestacks.conf` (the file also
holds an account name) and lists instances that have `Engine/<name>/Data.vhdx`; image = name without `_<n>` (Pie64_5 -> Pie64 -> Android 9). Clones
are full copies, not differencing disks: on this machine Pie64_4 has its own `Root_4.vhd` and Pie64_5 references Pie64's Root.vhd, all three
`Data.vhdx` are type="Normal" with no VHDX parent locator. `vhdx_info` reads the header (File Parameters HasParent flag / parent locator
item); such a disk is listed as "cannot be imported". Import = `copy_disk` through `Data.vhdx.part` (progress, cancel, error: partial removed),
then `Store.create` with the same cores / RAM / resolution / DPI; refuses when HD-Player & co run, when free space < size + 2 GB. The Root.vhd
is ours (the base image's assets), not the clone's copy. Test: see 10aq.6.

### 10aq.5 Selftest
`python -m openstacks.selftest` (or `--first-launch` for only these): offline mode with tripwires on socket / urllib / http.client running the update
check, controls lookup, hotfix refresh, image install start, third-party fetches and a whole patch run (0 attempts); source scan; guest restrict;
setup flow; BlueStacks import on a synthetic folder (incl. a differencing VHDX); installer identification and an offline install from a
fabricated 7z. Known failing check on this box that is unrelated: `shfl host C test` ("link to a named pipe").

### 10aq.6 Live checks (`work/evidence/first-launch/`)
Screenshots of every setup page, the import list (real BlueStacks instances), Settings and the instance dialog, both themes (real windows).
`fresh_run.log`: fresh profile, Offline, Pie64 from the installed BlueStacks (6 s), instance with `restrict=on`, boots to the launcher
(BlueStacks' own: no Lawnchair offline) in ~18 s, guest cannot ping out, 0 non-loopback connection attempts by the front-end (tripwires).
`import_run.log`: Pie64_5 (smallest, 15.4 GB) imported and booted.
