# Storage peripherals: shared folder (vboxsf/HGCM), Import/Export, USB

Issue #15, `docs/peripherals_plan.md` step 3. Scope: what the BlueStacks 5 images and HD-Player
5.21.550 do for host storage, the wire formats we have to serve, and a plan for `vmmdev.c`,
`bst_vmsg.c` and the front-end.

Confidence tags as in the other specs: **[C]** confirmed (code read and/or observed at run time),
**[I]** inferred, **[D]** a decision taken here (nobody was available to ask).

Evidence was kept locally in `work/re_storage/` (gitignored, not in the repo): extracted
initramfs and `Root.vhd` files of each image, decompressed kernels, the VirtualBox 6.1.36
guest-additions sources (official `VBoxGuestAdditions_6.1.36.iso`), VirtualBox host-service
sources (`vbsf.cpp`, `VBoxSharedFoldersSvc.cpp`), HD-Player disassembly and files pulled from the
running Android13 instance (BstCommandProcessor decompiled with jadx). Nothing from BlueStacks
is committed; addresses below are for HD-Player 5.21.550.

**Implementation status (NOTES 10ab):** sections 3-5 were the plan; what was built and where it
differs is marked **[built]**. The device side is `qemu/hw/misc/vmmdev.c` +
`vmmdev_shfl.c.inc` (protocol) + `vmmdev_shfl_host.c.inc` (host file access), the front-end
side `frontend/openstacks/transfer.py`, `qemu_engine.py`, `manager.py`, `player.py`,
`files.py`. Tests: `qemu/tests/shfl_host_test.c` (host layer, Windows and Linux) and
`qemu/tests/shfl_probe.c` (a guest program that sends raw HGCM requests through
`/dev/vboxguest`).

---

## 0. Summary

* Every image (Nougat64, Pie64, Rvc64, Tiramisu64) ships the **same VirtualBox 6.1.36 r152435
  `vboxsf.ko`** (built per kernel) plus BlueStacks' `mountsf` script and `mountvsf` (VBox 6.1
  `mount.vboxsf`). The guest mounts the shares listed in the prop `bst.shared_folders` at
  **`/mnt/windows/<share>`**. BlueStacks configures four shares: `BstSharedFolder` (rw,
  `<DataDir>\Engine\UserData\SharedFolder`, shared by all instances), `InputMapper` (rw),
  `Documents` and `Pictures` (host user folders, mounted **ro** in the guest). [C]
* Before this work our vmmdev answered every SHFL call with stubs, so each mount failed with
  `vboxsf: could not stat root of share: -2` (seen in the guest log). [C]
* **[built]** vmmdev now serves a real **VBoxSharedFolders** service: the SHFL functions the
  guest calls, the three buffer kinds (embedded, page list, contiguous page list; LinAddr is
  refused, the guest never sends it with features 0xF), a handle table per client and host
  file I/O confined to the chosen folder.
  One share, `BstSharedFolder`, mounts at `/mnt/windows/BstSharedFolder` on Android 9 and 13
  (verified), from any host folder or drive.
* **Import/Export (gcall 0x3f5/0x3f6)** in BlueStacks: HD-Player hard-links/copies the picked
  files into `SharedFolder\Bst-<ms>\` and sends gcall 0x3f5 with the folder name.
  BstCommandProcessor forwards it to `com.bluestacks.filemanager` (BlueStacks "Media Manager").
  That app **is not in any of the four images** (BlueStacks installs it at run time), so on our
  images gcall 0x3f5/0x3f6 does nothing useful. Tiramisu64's BstCommandProcessor has a newer
  self-contained path (gcall **0x419/0x41a** "AgentImport/ExportFiles", JSON) that copies files
  itself. [C] Plan: the front-end does Import/Export itself (shared folder plus adb), section 5.
* **USB:** none of the four kernels has USB core, any host controller driver or usb-storage
  (no `usbcore`/hub/HCD strings, no `/sys/bus/usb` on Android13). USB passthrough would need
  out-of-tree modules built against BlueStacks' kernels. Not viable now. [C]

---

## 1. Guest side: what mounts what

### 1.1 Modules and versions [C]

| image | Android | kernel | vboxsf.ko | vboxguest.ko |
|---|---|---|---|---|
| Nougat64 | 7.1.2 | 4.9.95 (`vermagic=4.9.95 SMP preempt mod_unload`) | 6.1.36 r152435, 107472 B | 6.1.36 |
| Pie64 | 9 | 4.19.195 (`modversions`) | 6.1.36 r152435, 115035 B | 6.1.36 |
| Rvc64 | 11 | 4.19.195 (`modversions`) | 6.1.36 r152435, 115035 B (different build from Pie) | 6.1.36 |
| Tiramisu64 | 13 | 5.15.119+ (`modversions`) | 6.1.36 r152435, 108472 B | 6.1.36 |

Source: `initrd_<img>/boot/bstmods/vboxsf.ko` (`strings`: `version=6.1.36 r152435`, `vermagic=`).
All four load it from the initramfs `/boot/init` (`load_module /boot/bstmods/vboxsf.ko`, right after
vboxguest). The protocol is the same on all four; our qemu logs show the same boot sequence on
Android7/Pie64/Android11/Android13 (`frontend/logs/*.qemu.log`).

### 1.2 Who mounts [C]

1. vold sets `bst.config.mountsf=1`. The string is in `/system/bin/vold` of all four images. In
   Tiramisu's vold it is used at `0x94e27`, followed by `android::base::SetProperty` at `0x94e58`.
2. init: `on property:bst.config.mountsf=1` → `start mountsf`;
   `service mountsf /system/bin/logwrapper /system/bin/mountsf` (user root, oneshot). In rootfs
   `/init.rc` for Nougat/Pie and in `/system/etc/init/hw/init.rc` for Rvc/Tiramisu.
3. `/system/bin/mountsf` (a shell script, md5 `09bd0834…`, **identical on all four images**):
   * `BST_SHARED_FOLDERS=$(getprop bst.shared_folders)`, comma-separated;
   * `mkdir -p /mnt/windows; chmod 775`; for each volume: `mkdir /mnt/windows/<v>; chmod 770`,
     then
     `mountvsf "<v>" "/mnt/windows/<v>" -o "<DATA>,<FLAGS>" -n` with

     | share | DATA | FLAGS |
     |---|---|---|
     | `BstSharedFolder` | `uid=1000,gid=1015,dmode=0777,fmode=0777,fmask=00000,dmask=00000` | `nosuid,nodev` (rw) |
     | `InputMapper` | `uid=1000,gid=1015,dmode=0777,fmode=0777,fmask=00002,dmask=00002` | `nosuid,nodev` (rw) |
     | anything else (`Documents`, `Pictures`) | same as InputMapper | `nosuid,nodev,ro` |

     If the rw mount fails it retries once with `ro`, which is why each share is mapped twice in
     our logs. (A read-only OpenStacks share exploits this [built, NOTES 10ai.1]: MAP_FOLDER does
     not say which mount the guest wants, so the first MAP of an unmapped read-only share
     answers `VERR_WRITE_PROTECT` and the retry succeeds: the guest sees `ro`.) uid 1000 = system, gid 1015 = sdcard_rw.
   * creates `/mnt/windows/.nomedia` (root:sdcard_rw 0600) unless
     `/data/downloads/.tmp/.bstfolder_enable_media_scanner` exists.
4. `/system/bin/mountvsf`: a static i386 build of VBox 6.1 `mount.vboxsf` (usage text
   "Mount the VirtualBox shared folder NAME…", options `ttl/dcachettl/inodettl/cache/iocharset`),
   md5 `78b9b247…`, identical on all images.
5. `bst.shared_folders` comes from host props (bstconf). HD-Player sets it to
   `Documents,Pictures,InputMapper,BstSharedFolder`, or to `InputMapper,BstSharedFolder` in a second
   mode (HD-Player `0x14003f270` / `0x14003f3bf`; the switch condition was not traced, probably
   a privacy setting). We already forward `bst.shared_folders` (`frontend/logs/*.bst.props`,
   `bstprops.py` GLOBAL_KEYS).

The path apps see is **`/mnt/windows/<share>`**. Nothing bind-mounts it into
`/storage/emulated/0`. BlueStacks' own code uses only `/mnt/windows/BstSharedFolder`:
BstCommandProcessor `BST_SHARED_FOLDER_PATH = "/mnt/windows/BstSharedFolder/"`, APK installs
(`hcallOnInstallApkCompletedClbk … apkFileName = /mnt/windows/BstSharedFolder/Bst-…apk` in
BlueStacks' `Player.log`) and app-icon export (`saveIcontoFile`). `/system/etc/mounts` (Tiramisu)
is a static text file that lists `/storage/emulated/0/windows/*` vboxsf mounts. Nothing at run
time produces such mounts; it is presumably a decoy for root/emulator detectors [I], so ignore it.

Live state on our Android13 (Tiramisu64, 127.0.0.1:5557) before this work:
```
vboxsf  : g_fHostFeatures=0xaaaaaaaa g_fSfFeatures=0x0 g_uSfLastFunction=29
mountsf : Documents
vboxsf  : could not stat root of share: -2
mountvsf: mounting failed with the error           (x2 per share, all four shares)
```
On real BlueStacks (`Engine/Pie64/Logs/BstkCore.log`):
`vboxsf: g_fHostFeatures=0x8000000f g_fSfFeatures=0x1 g_uSfLastFunction=29`.
With the service built (Android 13, share on a USB stick):
```
vboxsf: g_fHostFeatures=0xf g_fSfFeatures=0x1 g_uSfLastFunction=24
mountsf: BstSharedFolder
BstSharedFolder -> 1
BstSharedFolder on /mnt/windows/BstSharedFolder type vboxsf (rw,nosuid,nodev,relatime,iocharset=utf8,uid=1000,gid=1015,dmode=0777,fmode=0777)
```

SELinux: it is disabled on Pie/Rvc/Tiramisu (NOTES 10t). Nougat's `sepolicy` has no `vboxsf`
rule (0 hits), but as OpenStacks boots it Android 7 runs **Permissive** (checked: `getenforce`),
so the mount is usable there too (section 7, item 4).

### 1.3 Boot-time HGCM sequence (all images) [C]

From our `frontend/logs/Android13.qemu.log` (also Pie64/Android11/Android7):

| # | request | notes |
|---|---|---|
| 1 | Connect `VBoxGuestPropSvc` → ENUM `/VirtualBox/GuestAdd/VBoxGuest/*` → Disconnect | vboxguest boot options |
| 2 | Connect (type 60) loc=2 `VBoxSharedFolders` | one client for the whole vboxsf.ko lifetime |
| 3 | GET_HOST_VERSION (type 4) | vboxguest.ko; this is where `g_fHostFeatures` comes from |
| 4 | fn 25 QUERY_FEATURES `[64bit f64Features][32bit u32LastFunction]` | |
| 5 | fn 16 SET_UTF8 (0 parms) | names are UTF-8 from now on |
| 6 | fn 20 SET_SYMLINKS (0 parms) | guest wants symlinks reported, not followed |
| per mount | fn 17 MAP_FOLDER `[str name][32 root out][32 '/'=0x2f][32 fCaseSensitive=1]` | |
| | fn 3 CREATE root `"/"`, flags 0x101 (LOOKUP\|FAIL_IF_NEW) | "stat root"; currently fails with -2 |
| | fn 13 UNMAP_FOLDER (after the failure) | |

---

## 2. Wire protocol (VMMDev HGCM + VBoxSharedFolders)

All little-endian. Sources: 6.1.36 `include/VBox/VMMDev.h`, `VMMDevCoreTypes.h`, `shflsvc.h`,
`VBoxGuestLibSharedFoldersInline.h` (exact guest build), plus our captured request dumps.

### 2.1 Request transport [C]

The guest writes the **guest-physical** address of the request (32-bit) to `BAR0 + 0`
(`VMMDEV_PORT_OFF_REQUEST`) and then reads `header.rc` straight away
(`vgdrvIoCtl_HGCMFastCall`, VBoxGuest.c:2847). If `rc == VINF_HGCM_ASYNC_EXECUTE (2903)` it
sleeps until `fu32Flags & VBOX_HGCM_REQ_DONE`. Otherwise the call is complete. **Completing
synchronously inside the port write is valid**, and that is what vmmdev does today.

### 2.2 GET_HOST_VERSION (type 4, 0x28 bytes) [C]

`+0x18 u16 major, +0x1a u16 minor, +0x1c u32 build, +0x20 u32 revision, +0x24 u32 features`.
vmmdev currently leaves the guest's 0xAA fill in place, so features = 0xAAAAAAAA, which by
accident means EMBEDDED (bit 1) and NO_BOUNCE (bit 3). Features:

| bit | name | effect on guest |
|---|---|---|
| 0 | `HGCM_PHYS_PAGE_LIST` | vboxguest turns *every* kernel LinAddr parameter (guest props too) into a PageList (`VBGLR0_CAN_USE_PHYS_PAGE_LIST`) |
| 1 | `HGCM_EMBEDDED_BUFFERS` | CREATE/INFO/REMOVE/READLINK/small READ/WRITE put their buffers inside the request (type 11) |
| 2 | `HGCM_CONTIGUOUS_PAGE_LIST` | MAP_FOLDER name, LIST buffers, rename src, Read/WriteContig use type 12 instead of LinAddr |
| 3 | `HGCM_NO_BOUNCE_PAGE_LIST` | Read/WritePgLst use type 13 instead of 10 (same layout) |
| 31 | `FAST_IRQ_ACK` | ISR acks with `IN BAR0+8` instead of an AcknowledgeEvents request |

**[D, built] Report `major=6, minor=1, build=36, revision=152435, features=0x0000000F`.**
The guest then logs `vboxsf: g_fHostFeatures=0xf g_fSfFeatures=0x1 g_uSfLastFunction=24`. With these
features every SF buffer is guest-physical (no `cpu_memory_rw_debug` through page tables). Leave
bit 31 clear until we raise HGCM IRQs (section 3.6). Important: once bit 0 is set, the
guest-property calls arrive as **PageList** (type 10) instead of LinAddr (type 4), so
`hgcm_do_guestprop` must move to the generic buffer accessor (section 3.2) **in the same change**.
**Read/WritePgLst always use a page list (10 or 13) regardless of the bits**, so page lists are
mandatory for file I/O.

### 2.3 VMMDevHGCMCall (type 63 = Call64) [C]

```
+0x00 u32 size          +0x04 u32 version (0x10001)  +0x08 u32 type (63)   +0x0c s32 rc (VMMDev status)
+0x10 u32 reserved1     +0x14 u32 fRequestor         +0x18 u32 fu32Flags (bit0 DONE)  +0x1c s32 result (service status)
+0x20 u32 u32ClientID   +0x24 u32 u32Function        +0x28 u32 cParms
+0x2c HGCMFunctionParameter64[cParms] (16 bytes each, pack(4))
… then page lists / embedded buffers, anywhere inside [0, size)
```
Guest prefill: `result = 0xFFFFFF1F` (-225). The guest library reads `header.rc` first and then
`result` (VbglR0HGCMFastCall). **Every SHFL error goes into `result`; `rc` stays 0.**

HGCMFunctionParameter64 (`type` at +0, union at +4):

| type | name | union |
|---|---|---|
| 1 | 32bit | `+4 u32 value` |
| 2 | 64bit | `+4 u64 value` (unaligned) |
| 4/5/6 | LinAddr (in+out / in / out) | `+4 u32 size, +8 u64 guest-linear addr` |
| 10 | PageList | `+4 u32 size, +8 u32 offset` → HGCMPageListInfo at `gp+offset` |
| 11 | Embedded | `+4 u32 (fFlags:8 \| offData:24<<8)`, `+8 u32 cbData`; data at `gp+offData` |
| 12 | ContiguousPageList | same as 10, one page entry, physically contiguous |
| 13 | NoBouncePageList | same as 10 |

HGCMPageListInfo: `u32 flags (VBOX_HGCM_F_PARM_DIRECTION_*: 1 to host, 2 from host, 3 both);
u16 offFirstPage; u16 cPages; u64 aPages[cPages]` (page-aligned GPAs). Data starts at
`aPages[0]+offFirstPage` and runs to the end of each 4 KiB page, `size` bytes in total.

Worked example, captured CREATE of `/` on Android13 (size 0xce):
```
p0 @0x2c: 01 00 00 00 | 01 00 00 00 …            32bit root=1
p1 @0x3c: 0b 00 00 00 | 01 c8 00 00 | 06 00 00 00 Embedded flags=1(TO_HOST) off=0xc8 cb=6  -> SHFLSTRING "/"
p2 @0x4c: 0b 00 00 00 | 03 5c 00 00 | 6c 00 00 00 Embedded flags=3(BOTH)   off=0x5c cb=108 -> SHFLCREATEPARMS
@0x5c: Handle=ffff…ff Result=0 CreateFlags=0x101 Info=0…
@0xc8: 02 00 01 00 2f 00                          SHFLSTRING u16Size=2 u16Length=1 "/\0"
```

### 2.4 Shared-folder structures [C]

* **SHFLSTRING**: `u16 u16Size (buffer bytes), u16 u16Length (bytes, no NUL), u8 data[u16Size]`;
  UTF-8 after SET_UTF8, NUL-terminated, header 4 bytes.
* **SHFLFSOBJINFO** (92, pack 1): `i64 cbObject, i64 cbAllocated, i64 AccessTime,
  i64 ModificationTime, i64 ChangeTime, i64 BirthTime` (ns since the Unix epoch), then Attr at
  +48: `u32 fMode, u32 enmAdditional (1 NOTHING, 2 UNIX), +56 Unix{u32 uid, u32 gid,
  u32 cHardlinks, u32 INodeIdDevice, u64 INodeId, u32 fFlags, u32 GenerationId, u32 Device}`.
  fMode is unix-style: `RTFS_TYPE_DIRECTORY 0040000`, `RTFS_TYPE_FILE 0100000`,
  `RTFS_TYPE_SYMLINK 0120000`, permissions in the low 12 bits, DOS bits `<<16`
  (`RTFS_DOS_DIRECTORY 0x10<<16`, `RTFS_DOS_READONLY 1<<16`). The guest only uses the type bits
  plus permissions; mountsf's dmode/fmode override the permissions.
* **SHFLCREATEPARMS** (108, pack 1): `u64 Handle, u32 Result, u32 CreateFlags,
  SHFLFSOBJINFO Info`.
  * Result: 0 NO_RESULT, 1 PATH_NOT_FOUND, 2 FILE_NOT_FOUND, 3 FILE_EXISTS, 4 FILE_CREATED,
    5 FILE_REPLACED.
  * CreateFlags: `LOOKUP 0x1`, `OPEN_TARGET_DIRECTORY 0x2`, `DIRECTORY 0x4`; if-exists mask 0xF0
    (`OPEN 0x00`, `FAIL 0x10`, `REPLACE 0x20`, `OVERWRITE 0x30`); if-new mask 0xF00 (`CREATE 0x000`,
    `FAIL 0x100`); access `READ 0x1000`, `WRITE 0x2000`, `APPEND 0x40000` (deny/attr bits can be
    ignored).
* **SHFLDIRINFO** (LIST entry): `SHFLFSOBJINFO Info (92); u16 cucShortName (+92);
  u16 uszShortName[14] (+94); SHFLSTRING name (+122)`. Entries are packed back to back, stride
  `126 + name.u16Size` (no padding; guest dirops.c:535). The guest skips `.` and `..` itself.
* **SHFLVOLINFO** (40): `i64 total, i64 available, u32 bytesPerAllocUnit, u32 bytesPerSector,
  u32 serial, SHFLFSPROPERTIES {u32 cbMaxComponent; u8 fRemote, fCaseSensitive, fReadOnly,
  fSupportsUnicode, fCompressed, fFileCompression}`.
* Handles: `SHFL_HANDLE_NIL = ~0ULL`, `SHFL_HANDLE_ROOT = 0` (volume queries), `SHFL_ROOT_NIL = ~0u`.

### 2.5 Functions the 6.1.36 Linux guest actually issues [C]

Taken from the call sites in vfsmod.c / dirops.c / regops.c / utils.c / lnkops.c (helpers that
only exist in `#if` branches for old kernels are left out). "Buf" = parameter kind with
features 0xF.

| fn | name | parms (in order) | buffer kinds | used for | prio |
|---|---|---|---|---|---|
| 25 | QUERY_FEATURES | u64 features OUT, u32 lastFn OUT | - | init | P0 |
| 16 | SET_UTF8 | - | - | init | P0 |
| 20 | SET_SYMLINKS | - | - | init | P0 |
| 17 | MAP_FOLDER | str name, u32 root OUT, u32 delimiter, u32 fCaseSensitive | ContigPageList (LinAddr_In without bit 2) | mount | P0 |
| 13 | UNMAP_FOLDER | u32 root | - | umount | P0 |
| 3 | CREATE | u32 root, str path, CREATEPARMS (BOTH) | Embedded | lookup/stat, open, create, mkdir, opendir | P0 |
| 4 | CLOSE | u32 root, u64 handle | - | close | P0 |
| 5 | READ | u32 root, u64 handle, u64 off, u32 cb IN/OUT, buf OUT | PageList/NoBounce (13), Embedded (small), ContigPageList | read, mmap readpage | P0 |
| 6 | WRITE | u32 root, u64 handle, u64 off IN/OUT, u32 cb IN/OUT, buf IN | same | write | P0 (rw) |
| 8 | LIST | u32 root, u64 handle, u32 flags, u32 cb IN/OUT, str filter (size 0), buf OUT, u32 more OUT, u32 cEntries OUT | ContigPageList ×2 | readdir | P0 |
| 9 | INFORMATION | u32 root, u64 handle, u32 flags, u32 cb IN/OUT, info | Embedded (ContigPageList for SetObjInfoWithBuf) | `GET\|FILE` fstat, `SET\|FILE` chmod/utimes, `SET\|SIZE` truncate, `GET\|VOLUME` statfs | P0 |
| 11 | REMOVE | u32 root, str path, u32 flags (1 file, 2 dir, 4 symlink) | Embedded | unlink/rmdir | P0 (rw) |
| 14 | RENAME | u32 root, str src, str dst, u32 flags (1 file, 2 dir, 4 replace) | Contig (src), Embedded (dst) | rename | P0 (rw) |
| 18 | READLINK | u32 root, str path, buf OUT | Embedded, Contig | readlink | P2 |
| 19 | SYMLINK | u32 root, str link, str target, FSOBJINFO OUT | Embedded, Contig | symlink | P2 (refuse) |
| 27 | COPY_FILE_PART | 8 scalars | - | copy_file_range, only if lastFn >= 27 | P2 |
| 24 | SET_FILE_SIZE | u32 root, u64 handle, u64 size | - | truncate uses INFORMATION SET\|SIZE instead (the SET_FILE_SIZE call in utils.c:947 is commented out), implemented anyway | P1 |
| 15 | FLUSH | u32 root, u64 handle | - | not called by this build | P1 (trivial) |
| 1/2/21/22/23/26/28/29 | mappings, copy, error style | | | not called by Linux vboxsf | answer NOT_SUPPORTED |

QUERY_FEATURES answer **[D, built]**: `features = SHFL_FEATURE_WRITE_UPDATES_OFFSET (1)` (as BlueStacks;
the host must return the new file offset in WRITE p2, which append needs), `lastFn = 24` until
COPY_FILE_PART exists (24 is also the guest's default). Raise it to 29 later.

Semantics (VBox host, `vboxsrc/vbsf.cpp`):
* CREATE with LOOKUP: stat only. `Result = FILE_EXISTS` plus Info, or `FILE_NOT_FOUND` /
  `PATH_NOT_FOUND` with **result = VINF_SUCCESS** (vbsf.cpp ~990: "This actually isn't an
  error"). Handle stays NIL.
* CREATE open/create: on success Handle = new handle and Result = EXISTS/CREATED/REPLACED, Info
  filled. If-new FAIL on a missing file gives `Result=FILE_NOT_FOUND`, rc 0. If-exists FAIL on an
  existing file gives `Result=FILE_EXISTS`, rc 0. A missing parent gives `PATH_NOT_FOUND`.
  `DIRECTORY` opens or creates a directory handle for LIST.
* READ: `cb OUT` = bytes read (0 at EOF, rc 0). WRITE: `cb OUT` = bytes written; for an APPEND
  handle write at EOF; p2 `off OUT` = offset after the write.
* LIST: fill as many entries as fit in `cb`; `cb OUT` = bytes used, `cEntries OUT`,
  `p6 = 1` while more remain, `0` when done. No entries left gives **VERR_NO_MORE_FILES**.
  `SHFL_LIST_RESTART (2)` rewinds. `SHFL_LIST_RETURN_ONE (1)` returns one entry.
* MAP_FOLDER: unknown name gives **VERR_FILE_NOT_FOUND (-102)** (guest: "share not found", -ENXIO).
  Compare names case-insensitively, as VBox does.
* A read-only share refuses CREATE-for-write, WRITE, REMOVE, RENAME, INFORMATION SET and SYMLINK
  with **VERR_WRITE_PROTECT (-113)**.

IPRT codes to map from errno/Win32: INVALID_PARAMETER -2, INVALID_HANDLE -4, NO_MEMORY -8,
NOT_IMPLEMENTED -12, NOT_SUPPORTED -37, ACCESS_DENIED -38, BUFFER_OVERFLOW -41,
FILE_NOT_FOUND -102, PATH_NOT_FOUND -103, INVALID_NAME -104, ALREADY_EXISTS -105,
TOO_MANY_OPEN_FILES -106, WRITE_PROTECT -113, SHARING_VIOLATION -114, NOT_SAME_DEVICE -119,
FILENAME_TOO_LONG -120, DIR_NOT_EMPTY -125, NOT_A_DIRECTORY -126, IS_A_DIRECTORY -127,
FILE_TOO_BIG -128, DISK_FULL -152, NO_MORE_FILES -201, DEV_IO_ERROR -250.

---

## 3. vmmdev.c implementation

### 3.0 As built [built]

The plan below (3.1-3.7) was followed with these differences:

* **Files.** `vmmdev.c` (PCI, request dispatch, HGCM transport, client table, guest props)
  `#include`s `vmmdev_shfl_host.c.inc` (host file access: plain C, no QEMU/glib, so
  `qemu/tests/shfl_host_test.c` compiles it standalone) and `vmmdev_shfl.c.inc` (SHFL
  protocol). `apply_to_tree.py` copies both next to `vmmdev.c`; no meson change needed.
* **Transport.** The whole request (<= 1 MiB) is first copied into host memory and every
  parameter is parsed from that snapshot, so the guest cannot change a size or offset after
  it was checked. Embedded data must lie inside the request after the parameter array; a page
  list's descriptor must lie inside the request and cover `offFirstPage + size`; buffers are
  capped at 16 MiB; every guest-physical access is page-chunked and refused unless
  `address_space_translate` lands in RAM (never MMIO, never ROM for writes). Out values are only
  written into parameters of the matching type.
* **Threading (revises 3.6).** Calls still complete synchronously in the port write, but the
  port is marked `memory_region_enable_lockless_io` and the device has its own mutex. WHPX and
  KVM dispatch port exits outside the BQL, so a slow host operation stalls only the vCPU that
  issued it. Measured on a USB stick whose 4 KiB writes sometimes take 1.4 s: before, the QEMU
  main loop (display, audio, network, monitor) stalled up to 1.42 s; after, monitor round
  trips stayed under 2 ms during the same 1 GiB copy. Phase 2 (async + IRQ) is no longer
  needed for responsiveness; it would only let other guest threads use that vCPU meanwhile.
* **Links (revises 3.4.5).** Windows: the target's parent is opened by path and its
  `GetFinalPathNameByHandleW` must lie under the root's final path (junctions, symlinks, mount
  points, 8.3 names in the middle are resolved by then; one that stays inside the share is
  allowed). That handle stays open without FILE_SHARE_DELETE and every step is relative to it:
  `NtCreateFile(RootDirectory = parent, bare name, FILE_OPEN_REPARSE_POINT)` for lookup, open,
  create (`FILE_CREATE`) and mkdir, delete through the opened handle, rename with
  `NtSetInformationFile(FileRenameInformation[Ex])` and a name relative to the destination
  parent's handle (the Win32 `SetFileInformationByHandle` rejects that form); the final path of
  each opened object is checked again. A path string is never reopened after the check (the
  first version did, which a concurrent junction swap could exploit). Files are truncated
  through the handle, so nothing is ever created or truncated through a link. Linux: the parent is opened component by
  component with `O_PATH|O_NOFOLLOW` and any symlink on the way is refused (stricter than
  `RESOLVE_BENEATH`, which would allow links that stay inside); the last component uses `*at()`
  calls with `O_NOFOLLOW`/`AT_SYMLINK_NOFOLLOW`; FIFOs, sockets and devices are never opened.
  Links are reported as symlinks (lstat), opening one is refused (`VERR_ACCESS_DENIED`),
  SYMLINK answers `VERR_WRITE_PROTECT` (EPERM). Removing or renaming a link acts on the link
  itself. **READLINK [built, NOTES 10ai.1]** answers only for a link whose final target (every
  hop followed, `..` and absolute targets as the host resolves them) lies under the share
  root, with the path from the link's directory to that object (`../x/y`, `.` for the
  directory itself; built from the final path names of two opened handles, never from the link's
  own text; guests resolve relative targets against the link's directory). Links to the outside,
  dangling links and loops are refused (guest: EPROTO / ENOENT). No other call follows a link:
  the guest resolves each hop with LOOKUP + READLINK, so every hop is confined on its own.
  Windows opens the target relative to the verified parent handle with reparse following and
  checks `GetFinalPathNameByHandleW`; Linux opens it `O_PATH` relative to the walked parent fd
  and compares `/proc/self/fd/N` paths (absolute in-share targets work, which
  `RESOLVE_BENEATH` would refuse).
* **Names.** Windows-only rejects as planned (3.4.3) plus `CONIN$`/`CONOUT$`/`CLOCK$`, `COM0`/
  `LPT0` and the superscript-digit `COM¹`-style names; components are limited to 255 UTF-16
  units on Windows, 255 bytes on Linux; listings skip names that are not valid UTF-8.
* **Read-only shares** refuse, besides the calls in 2.5, any CREATE that asks for write/append/
  attribute-write access or could create or truncate (as VBox: `CREATE_IF_NEW` even when the
  file exists), so `chmod`/`touch` also get EROFS.
* **Not implemented:** mode changes (INFORMATION SET|FILE applies only the access and
  modification times; the mount's dmode/fmode decide what the guest sees), SYMLINK,
  COPY_FILE_PART (lastFn stays 24), QUERY_MAPPINGS/QUERY_MAP_NAME (the Linux guest never asks),
  LOCK, wildcard LIST filters (`VERR_NOT_SUPPORTED`; Linux guests never send one).
* **Limits.** 1024 open handles per client, 1536 in all, 8 shared-folder clients; 8 KiB
  directory batches freed at the end of a listing. Each request type has a minimum size
  before its fields are touched; LinAddr parameters are refused (the guest-virtual read could
  hit MMIO). Guest strings in log lines are escaped.
* **Logging.** The first 400 SHFL calls are logged one line each; after that only errors (first
  400) and calls that set a new per-function duration maximum above 20 ms
  (`[vmmdev] shfl slow call: ...`). `VMMDEV_TRACE_SHFL=1` logs every call; file contents are
  never logged. QOM `/machine/peripheral/vmmdev0` property `shfl-stats` (read-only) gives calls,
  errors, bytes read/written and the slowest READ/WRITE.

### 3.1 What vmmdev did before [C]

* Port write at BAR0+0 runs `vmmdev_submit()` synchronously: it writes rc=0 for every request
  type and does not fill GET_HOST_VERSION.
* Connect assigns client ids 1, 2, … and remembers the service name. Disconnect is a no-op.
* `VBoxGuestPropSvc`: GET/ENUM/SET/DEL/GET_NOTIFY are served from a fixed table, through
  **LinAddr + `cpu_memory_rw_debug(current_cpu)`**.
* Everything else: result=0 plus QUERY_FEATURES `(0, 29)`, QUERY_MAPPINGS `0`, MAP_FOLDER
  `root=1`, LinAddr_Out zero-filled. Embedded and page-list parameters are not handled, so the
  CREATE of `/` comes back with `Result=0` and the mount fails.
* BAR1 is plain zeroed RAM: `VMMDevMemory.u32Version = 0`, so the guest logs it as "bogus" and
  never looks at events. No IRQ is ever raised.

### 3.2 Layering [D]

Split into `vmmdev.c` (PCI, request dispatch, HGCM transport) and `vmmdev_shfl.c` (service). Add
the new file to `apply_to_tree.py`'s device copy list and meson snippet the same way the other
devices are added.

```
vmmdev_submit(gp)
  ├─ GET_HOST_VERSION → write 6.1.36 r152435, features 0xF
  ├─ HGCM_CONNECT     → client table {id, service enum, per-client state ptr}
  ├─ HGCM_DISCONNECT  → service->disconnect(client)  (closes handles, drops mappings)
  └─ HGCM_CALL64/32   → HgcmCall ctx (gp, size, parm base/stride, cParms)
                         → service->call(ctx, client, fn)
                         → ctx_complete(rc)  (result @+0x1c, DONE bit)
```

**Generic parameter accessor** (one place for all buffer kinds):

```c
typedef struct HgcmBuf { uint32_t type, size; hwaddr gp; uint32_t off; /* embedded/pglist */
                         uint64_t lin; uint8_t dir; } HgcmBuf;
bool  hgcm_parm_u32(ctx, i, uint32_t *v);   bool hgcm_set_u32(ctx, i, v);
bool  hgcm_parm_u64(ctx, i, uint64_t *v);   bool hgcm_set_u64(ctx, i, v);
bool  hgcm_parm_buf(ctx, i, HgcmBuf *b);    /* types 4/5/6, 10, 11, 12, 13 */
ssize_t hgcm_buf_read (HgcmBuf *b, uint32_t off, void *dst, uint32_t n);
ssize_t hgcm_buf_write(HgcmBuf *b, uint32_t off, const void *src, uint32_t n);
void  hgcm_set_buf_size(ctx, i, uint32_t n); /* Embedded cbData / PageList size: VBox does not shrink; leave as is */
```
* Embedded: `offData = word>>8`, `fFlags = word & 0xff`. Check `offData + cbData <= request
  size`; data at `gp + offData`.
* PageList/Contig/NoBounce: read HGCMPageListInfo at `gp + offset` (check that it lies inside
  the request and that `cPages <= (size + offFirstPage + 4095) / 4096`), then walk the pages with
  `address_space_read/write(&address_space_memory, …)`. For contiguous lists, one
  `address_space_map` of the whole range is fine. Reject any page outside guest RAM
  (`memory_region_is_ram`).
* LinAddr: keep the current `cpu_memory_rw_debug` path as a fallback. With features 0xF it is no
  longer used for SF, and with bit 0 set it is not used for guest props either.
* Cap every buffer at 16 MiB (vboxsf's cMaxIoPages default is far smaller).
* **Move `hgcm_do_guestprop` onto this accessor** before turning feature bit 0 on.

### 3.3 Service state [D]

```c
typedef struct ShflShare { char name[64]; char *host_root; bool ro; bool present; } ShflShare;
/* device props: sf0-name, sf0-path, sf0-ro … sf3-* (4 slots; empty name = unused) */

typedef struct ShflHandle {          /* one per open object */
    uint64_t id;                     /* never 0 (ROOT) or ~0 (NIL); 48-bit counter + slot */
    uint32_t root;                   /* share index */
    bool is_dir, append, writable;
    char *rel;                       /* share-relative UTF-8 path, for logs/rename checks */
#ifdef _WIN32
    HANDLE h; HANDLE find; WIN32_FIND_DATAW pending; bool have_pending;
#else
    int fd; DIR *dir; struct dirent *pending;
#endif
} ShflHandle;

typedef struct ShflClient {
    uint32_t id; bool utf8, show_symlinks;
    uint32_t map_refs[SHFL_MAX_SHARES];       /* MAP/UNMAP counting */
    GHashTable *handles;                      /* id -> ShflHandle*, max 4096 */
} ShflClient;
```
* Root id = share slot index (0..3). MAP_FOLDER returns the slot whose name matches
  case-insensitively and whose path exists. A missing path (unplugged removable drive) gives
  VERR_FILE_NOT_FOUND.
* Handles are per client (vboxsf uses one client). Close all of them on Disconnect and on device
  reset (add `rc->phases.hold` / `dc->legacy_reset` to clear the client table; a guest reboot
  reconnects).
* `SET_UTF8` sets `utf8=true`. If a client never sends it, refuse path calls with
  VERR_NOT_SUPPORTED; UTF-16 is not worth supporting (every image sends SET_UTF8).

### 3.4 Path translation and confinement [D]

Input: a SHFLSTRING path relative to the share, delimiter `/`, which may start with `/`.

1. Validate: `u16Length < u16Size <= cbBuffer - 4`, a NUL at `u16Length`, no embedded NUL,
   valid UTF-8, total length at most 4095 and each component at most 255 bytes.
2. Split on `/`; drop empty and `.` components; **reject `..` with VERR_INVALID_NAME** (the guest
   VFS never sends it; vboxsf resolves `..` itself).
3. Windows-only rejects (VERR_INVALID_NAME): `\`, `:` (alternate data streams and drive
   letters), `* ? " < > |`, control characters, a trailing `.` or space, and the reserved names
   `CON PRN AUX NUL COM1-9 LPT1-9` (also with an extension).
4. Join onto `host_root`: Windows `\\?\` + root + `\`-joined (UTF-16 through `g_utf8_to_utf16`);
   Linux: walk relative to an `O_PATH` dirfd of the root.
5. **Symlink and reparse confinement** (a symlink created on the host side must not leak outside
   the share):
   * Linux: `openat2(rootfd, rel, {flags, RESOLVE_BENEATH | RESOLVE_NO_MAGICLINKS})` (5.6+).
     Fallback: open component by component with `O_NOFOLLOW` and refuse symlinks (ELOOP gives
     VERR_ACCESS_DENIED).
   * Windows: open with `FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS`. If the
     object is a reparse point (symlink/junction), refuse it, or (P2) resolve it and accept only
     if `GetFinalPathNameByHandleW` of the target still starts with the root's final path.
     Check every open's final path against the root prefix in any case (cheap, and it catches
     8.3 short names and junctions on intermediate components).
6. Reports: LIST/stat report symlinks as `RTFS_TYPE_SYMLINK`. READLINK and SYMLINK return
   VERR_NOT_SUPPORTED in P0.
7. A read-only share opens everything without write access and refuses mutating calls with
   VERR_WRITE_PROTECT.

### 3.5 Host file API mapping [D]

| op | Linux | Windows (mingw, UTF-16 APIs) |
|---|---|---|
| lookup/stat | `fstatat`/`statx(AT_SYMLINK_NOFOLLOW)` | `GetFileAttributesExW` or open + `GetFileInformationByHandleEx(FileBasicInfo, FileStandardInfo, FileIdInfo)` |
| open/create | `openat2` (`O_CREAT/O_EXCL/O_TRUNC/O_APPEND`, `O_CLOEXEC`) | `CreateFileW` (CREATE_NEW / OPEN_EXISTING / OPEN_ALWAYS / CREATE_ALWAYS / TRUNCATE_EXISTING), `FILE_SHARE_READ\|WRITE\|DELETE` |
| mkdir | `mkdirat` | `CreateDirectoryW` |
| read/write | `pread`/`pwrite` (loop on short I/O) | `ReadFile`/`WriteFile` with OVERLAPPED.Offset (synchronous handle) |
| list | `fdopendir`/`readdir` + `fstatat` per entry | `FindFirstFileExW(FindExInfoBasic, FIND_FIRST_EX_LARGE_FETCH)` / `FindNextFileW` |
| truncate | `ftruncate` | `SetFileInformationByHandle(FileEndOfFileInfo)` |
| times/attrs | `futimens` (skip zero times) | `SetFileInformationByHandle(FileBasicInfo)`; mode → READONLY bit only |
| remove | `unlinkat` (`AT_REMOVEDIR` for dirs) | `DeleteFileW` / `RemoveDirectoryW` (clear READONLY first) |
| rename | `renameat2` (`RENAME_NOREPLACE` unless flag 4) | `MoveFileExW` (`MOVEFILE_REPLACE_EXISTING` if flag 4) |
| flush | `fsync` | `FlushFileBuffers` |
| volume | `fstatvfs` | `GetDiskFreeSpaceExW`, `GetVolumeInformationByHandleW` |

Info conversion: Windows FILETIME → ns: `(ft - 116444736000000000) * 100`. Mode: directory →
`0040755`, file → `0100644` (plus `0100444` if READONLY). Inode: Linux `st_ino`, Windows
`FileIdInfo` low 64 bits (or `nFileIndexHigh:Low`). Volume info on Windows reports
`fCaseSensitive=0`. Note that MAP_FOLDER passes fCaseSensitive=1; VBox ignores the mismatch,
and so do we.
Errors: errno/`GetLastError()` go through one table into the codes in 2.5 (`ENOENT` → FILE_NOT_FOUND
or PATH_NOT_FOUND depending on whether the parent exists; `ERROR_SHARING_VIOLATION` →
SHARING_VIOLATION; `ENOSPC`/`ERROR_DISK_FULL` → DISK_FULL; anything else → ACCESS_DENIED or
DEV_IO_ERROR).

### 3.6 Threading: phase 1 sync, phase 2 async [D]

* **Phase 1 (ship first):** run every SHFL call synchronously in the port-write handler (vCPU
  thread, BQL held), like today. It is simple and correct. While a large read or write runs,
  that vCPU and the BQL stall for the host I/O time. Fine for a USB stick or SSD at
  ≤1 MiB per call.
* **Phase 2:** if Phase 1 shows stalls, return `rc = VINF_HGCM_ASYNC_EXECUTE` from the port
  write, run the call on a worker pool (qemu `thread_pool_submit_aio`), and on completion write
  the result, set DONE, set the HGCM event and raise INTx. For that we need:
  initialise BAR1 as `VMMDevMemory {u32Size=0x20.., u32Version=1}` (otherwise the guest ignores
  events, VBoxGuest.c:1112); keep `fHaveEvents`/pending mask `VMMDEV_EVENT_HGCM (1<<1)`;
  AcknowledgeEvents (type 41) returns and clears the mask (or advertise FAST_IRQ_ACK and answer
  `IN BAR0+8`); `pci_set_irq` level semantics; and Cancel/Cancel2 (64/65) mark requests cancelled.

### 3.7 Logging

Keep one line per call (`[vmmdev] shfl fn=CREATE root=0 path='/x' flags=0x… -> res=… rc=…`) for
the first N calls, then go quiet unless `VMMDEV_TRACE_SHFL` is set; never log file contents.

---

## 4. Host configuration model

### 4.1 BlueStacks (reference) [C]

* The shares are added at VM start by HD-Player (`vmmgrGlueCreateSharedFolder`,
  `VmmgrVbox.cpp`, strings at `0x14045b084…0x14045b289`). Only the Tiramisu `Android.bstk.in`
  carries a `<SharedFolders>` template; the Pie/Rvc `.bstk` files carry none. `BstkCore.log` of
  a Pie64 run:
  ```
  Host path 'C:\ProgramData\BlueStacks_nxt\Engine/UserData/SharedFolder', map name 'BstSharedFolder', writable, automount=false
  Host path 'C:\Users\<user>\Documents', map name 'Documents', writable, automount=false
  Host path 'C:\ProgramData\BlueStacks_nxt\Engine/UserData/InputMapper', map name 'InputMapper', writable
  Host path 'C:\Users\<user>\Pictures', map name 'Pictures', writable
  ```
* `bluestacks.conf`: `bst.shared_folders="Documents,Pictures,InputMapper,BstSharedFolder"`
  (global), `bst.media_folder=""`, `bst.shortcut.open_media_folder="Ctrl + Shift + 6"`.
* **One SharedFolder for every instance.** Collisions are avoided with `Bst-<ms>` names.

### 4.2 OpenStacks [D]

**[built], revising the table below:** two keys, `shared_folder` (default empty = off; any
folder or a drive root such as `D:\`) and `shared_folder_ro` (default false). No default
folder is created and Documents/Pictures are not shared (privacy; one share covers the use
cases). The engine adds `sf0-name=BstSharedFolder,sf0-path=<p>,sf0-ro=on|off` (commas
doubled) only when the folder exists at launch, otherwise it warns ("not found (drive
unplugged?)") and attaches nothing; `bst.shared_folders` is overridden to `BstSharedFolder` or
to empty, so mountsf never tries Documents/Pictures/InputMapper. A QEMU build without the
`sf0-path` property gets no share and a warning. The settings dialog has a "Shared folder" row
(folder picker, Off, Read-only, and the Android path `/mnt/windows/BstSharedFolder`); changes
apply at the next start. The Files window gets a "Shared folder" place. No "Open shared folder"
rail entry (the user picked the folder, it is in Explorer already).

The original plan, for reference. instances.conf (per instance):

| key | default | meaning |
|---|---|---|
| `shared_folder` | `<instances_dir>/<name>/Shared` (created on first start) | host folder exposed as `BstSharedFolder` (`/mnt/windows/BstSharedFolder`); any folder or drive root such as `E:\` |
| `shared_folder_writable` | `true` | false mounts it read-only (host refuses writes; mountsf retries ro) |
| `share_documents` / `share_pictures` | `false` | also expose the user's Documents/Pictures read-only, as BlueStacks does; off by default for privacy |

* Front-end → QEMU: `-device vbox-vmmdev,sf0-name=BstSharedFolder,sf0-path=<p>,sf0-ro=off[,sf1-…]`.
  Commas in paths must be doubled for QEMU's option parser. Add only slots whose folders exist.
* Front-end → guest props: `bst.shared_folders=` the names actually configured (for example
  `BstSharedFolder` or `Documents,Pictures,BstSharedFolder`). Override any value forwarded from
  the user's bluestacks.conf so mountsf does not try shares that do not exist. `InputMapper` is
  left out: the guest does not need it for our controls engine (it is HD-Player's keymap
  directory) [I].
* Changes need an instance restart: the guest mounts once at boot, and the 6.1 Linux module
  never calls WAIT_FOR_MAPPINGS_CHANGES.
* UI: instance settings "Shared folder" (folder picker, removable drives allowed, writable
  checkbox); a player-rail entry "Open shared folder" (host Explorer / `xdg-open`); add a Files
  window place "Shared folder" → `/mnt/windows/BstSharedFolder`.
* Removable drives: if the path disappears while the instance runs, calls fail with
  PATH_NOT_FOUND/DEV_IO_ERROR and the guest sees I/O errors. The front-end should warn and
  never attach a drive that is missing at start.

### 4.3 Visibility to apps [C/I]

`/mnt/windows/BstSharedFolder` is 0777 (uid system, gid sdcard_rw). With SELinux off
(Pie/Rvc/Tiramisu), any app with a raw file path can read it (file managers, games that take a
path) [I, not tested]. MediaProvider does not index `/mnt`, and `.nomedia` is created anyway,
so gallery and SAF pickers do not see it. That is what Import (section 5) is for. A bind mount
into `/data/media/0/…` is possible later but risky with sdcardfs (Pie) and FUSE passthrough
(11+). Not planned.

---

## 5. Import / Export (gcall 0x3f5 / 0x3f6 and friends)

### 5.1 Wire formats [C]

gcall (host → guest, 'gcal' channel; the out window holds the message, see kmm_controls 3.16.1).
String arguments are `u32 n (strlen+1)`, then n bytes including the NUL, with **no padding**:

| op | name | payload after `{u32 op, u32 total_len}` | evidence |
|---|---|---|---|
| 0x3ef | InstallApk | 3 strings: file name in BstSharedFolder (`Bst-<ms><orig>.apk`), attemptId, source (`apk_dragdrop`) | Player.log `gcallInstallApkRpc(Bst-…apk, <uuid>, apk_dragdrop)` [C]; exact encoding [I] |
| 0x3f5 | ImportFiles | `u32 n; char folder[n]`, total_len = 12+n | HD-Player `gcallImportFilesRpc` 0x1402a3ab0 (GcallEnc.cpp:0x119): `{0x3f5, strlen+13, strlen+1, str}`; guest `gcallDecode` case → `gcallImportFilesClbk(msg+0xc)` (strlen) [C] |
| 0x3f6 | ExportFiles | same layout | HD-Player 0x1402a3810 [C] |
| 0x419 | AgentImportFiles (Tiramisu only) | 2 strings: requestId, JSON | libgcall_jni jump table 0x10620, case 0x2cf68 [C] |
| 0x41a | AgentExportFiles (Tiramisu only) | 2 strings: requestId, JSON | case 0x2d02e [C] |

hcal (guest → host, 'hcal' channel: `in+0 method, in+4 total_len, args…`; reply: the guest reads
the first u32 of the out window as the status):

| method | name | args | sent by |
|---|---|---|---|
| 0x0f | ExportFiles | `u32 n, char folder[n]` | Media Manager, after copying into the folder |
| 0x10 | StartImportFiles | `u32 n, char str[n], u32 bool` (only the low byte is meaningful) | Media Manager "Import from Windows" |
| 0x11 | StartExportFiles | none (total_len 8) | Media Manager |
| 0x2b | OnImportFilesCompleted | `i32 status, u32 n, char folder[n]` | Media Manager, after the copy |
| 0x46 | AgentFileTransferCompleted (Tiramisu only) | `u32 n1, requestId, u32 n2, resultJson` | BstCommandProcessor |

(libgcall_jni on Tiramisu: `hcallExportFilesRpc` 0x2e9f0, `hcallStartImportFilesRpc` 0x2eb70,
`hcallStartExportFilesRpc` 0x2ed10, `hcallOnImportFilesCompletedRpc` 0x317b0,
`hcallAgentFileTransferCompletedRpc` 0x342f0. Method ids are the immediates written at
buffer+0.)

### 5.2 BlueStacks flow [C unless marked]

Import (Windows → Android):
1. The user picks files: either in HD-Player's own dialog ("Choose File(s)", "All Files (*)",
   FUN_140055660), or when Media Manager sends hcal 0x10 and HD-Player handles it in
   `plrOnStartImportFilesClickedHcall(std::string, bool)`.
2. `plrImportFilesToGuest` (FUN_1400d5b50, PlrUi.cpp) creates
   `<DataDir>\Engine\UserData\SharedFolder\Bst-<steady-clock ms>\`. For each file it tries a
   **hard link** first (`"Failed to create hardlink %s from %s"`) and falls back to a copy
   (`"Failed to copy file…"`, then shows `fShowAllImportFailedPopup`). Then it calls
   `gcallImportFilesRpc("Bst-<ms>")`. The argument is the folder name only, relative to the
   share.
3. Guest: BstCommandProcessor `importFilesClbk(folder)` → `startServiceAsUser(
   com.bluestacks.filemanager/.service.GetFilesFromWindowsService, extra "folder")` (Pie, Rvc and
   Tiramisu; Nougat's BCP is odex-only and was not decompiled [I: same]).
4. Media Manager copies `/mnt/windows/BstSharedFolder/<folder>/*` into Android storage
   (destination unknown, the APK is not available) and sends hcal 0x2b
   `OnImportFilesCompleted(status, folder)`.
5. HD-Player `plrOnImportFilesCompletedHcall` recursively deletes the folder
   (`"{}: Failed to recursively delete folder…"`).

Observed in BlueStacks' Player.log (Pie64_4):
```
21:53:26.536 GCALL  gcallImportFilesRpc(Bst-63252433)
21:53:26.897 HCALL  hcallOnImportFilesCompletedClbk : status = 0 folder = Bst-63252433
21:53:37.290 HCALL  hcallStartImportFilesClbk called
21:53:37.317 ...    Update activity for package com.bluestacks.filemanager
```
Media Manager is `com.bluestacks.filemanager` "Media Manager" versionCode 7050, reported as
`isSystemApp:true` in BlueStacks' installed-app sync. It is **not in the Root.vhd of any of our
four images** (searched `/system/app`, `/system/priv-app`, `product`, `system_ext`, `vendor`; the
14/12 raw hits in the images are references, not an APK), nor in `Data_template.vhdx`.

Export (Android → Windows), host side [C], guest side [I]: Media Manager sends hcal 0x11. HD-Player
`plrOnStartExportFilesClickedHcall` (PlrHcall.cpp, around 0x1400663xx) creates
`SharedFolder\Bst-<ms>` (`"ERROR: Folder %s already exists."`) and sends gcall 0x3f6 with that
name. The guest (Media Manager `GetExporFolderFromWindowsService`) copies the selected files
there and sends hcal 0x0f ExportFiles(folder). HD-Player `hcallExportFilesClbk` then moves them
to the user's destination (exact UI not traced).

Agent path (Tiramisu BstCommandProcessor only, newer than our HD-Player 5.21.550, which has no
`gcallAgent*` strings):
* 0x419 JSON `{"sharedDir": "<dir under /mnt/windows/BstSharedFolder>", "guestDest": "<abs guest
  dir>", "files": [{"src": "<rel>", "dst": "<rel>"}…]}` → copies each `src` (file or directory)
  to `guestDest/dst` (mkdirs). No media scan.
* 0x41a JSON `{"sharedDir", "hostDest", "files": [{"src": "<abs guest path>", "dst": "<rel>"}]}`
  → copies into `/mnt/windows/BstSharedFolder/<sharedDir>/dst`.
* The result returns as hcal 0x46 `(requestId, {"status": "success"|"failure", "failed_files": […]})`.

### 5.3 OpenStacks plan [D]

**[built]** `frontend/openstacks/transfer.py`, as planned in points 1, 2 and Export, with:
the share is used only when `/proc/mounts` shows the vboxsf mount and a freshly created
`<share>/Bst-<ms>-<rand>/` is visible in the guest (so a setting changed while the instance
runs, or a missing drive, falls back to adb instead of copying into the wrong folder); items
are always copied, never hard-linked (BlueStacks links, but the share is guest-writable and a
link would let the guest change the user's original); each item gets its own numbered slot
in the staging area and is processed on its own (an item that fails through the share is
retried over adb, finished items are not redone); guest destinations get a free name
(`x (1).jpg`); export needs a read/write mount and reserves host names atomically (O_EXCL /
mkdir, `name (2).ext`, folders `v1.2 (2)`), adb exports go through a temporary folder and the
same placement; the staging folder is removed afterwards (read-only files included) and
leftovers older than an hour are swept; the media scan is one batched shell with
percent-encoded `file://` URIs. Guest file names are never trusted on the host: Export
refuses names a host path would interpret (separators, `..`, drive/stream colons, device
names, ...) and places only direct, non-link entries of its own staging slot; the stale
sweep only removes `Bst-<ms>-<hex>` folders that carry our marker file, judged by the marker's
age. The plan's `mountpoint -q` check and `cp .../. <dest>/` copy
were replaced by the above. The
player's new rail button "Import files" (Ctrl+Shift+I) and files dropped on the player use it;
the Files window's upload and "Download..." use the share too (into the current folder / the
chosen host folder). APK install via share, gcall 0x419 and string gcalls were not built.
Checked on the live images: `com.bluestacks.filemanager` is not installed (Android 13 lists
`com.bluestacks.BstCommandProcessor` and `com.bluestacks.settings` only), so gcall 0x3f5/0x3f6
would reach nothing; they are not implemented.

gcall 0x3f5/0x3f6 alone cannot work on our images (no Media Manager). So:

* **Import files** (player rail "Import files…", and dropping non-APK files on the window,
  which today pushes to `/sdcard/Download`):
  1. If the shared folder is mounted (front-end check:
     `adb shell mountpoint -q /mnt/windows/BstSharedFolder`): create `<share>/Bst-<ms>/` on the
     host, `os.link` each file (cross-volume: `shutil.copy2`), then over adb
     `cp -r /mnt/windows/BstSharedFolder/Bst-<ms>/. <dest>/`. `<dest>` by type: image →
     `/sdcard/Pictures/OpenStacks`, video → `/sdcard/Movies/OpenStacks`, audio → `/sdcard/Music`,
     everything else → `/sdcard/Download`. Then `adb.media_scan(each)` (exists) and delete the
     `Bst-<ms>` folder on the host. This is BlueStacks' flow with the guest step done by us; it
     is fast for big files (no adb transfer).
  2. Fallback (no share, Nougat, share disabled): the existing `adb push` + media scan.
  3. Tiramisu option (later): use gcall 0x419 with the JSON above instead of `adb shell cp`.
     It runs as system without adb, but it needs string gcalls (below) and does no media scan.
* **Export**: Files window "Download…" already exists (adb pull). With the share mounted, do
  `adb shell cp -r <src> /mnt/windows/BstSharedFolder/Bst-<ms>/` and then move it on the host
  (faster for large files).
* **APK install via share** (optional, later): copy to `<share>/Bst-<ms><name>.apk` and send
  gcall 0x3ef. This works without adb, the way BlueStacks drag-and-drop does. Verify the 0x3ef
  argument encoding first.
* **bst_vmsg.c changes needed for any string gcall:** queue entries are currently
  `u32[16]`. Add a byte-blob queue entry (≤ 4 KiB, matching HD-Player's 0x1000 gcal out
  window) and a line command, for example `gs <opcode> <base64 str>…`, that builds
  `{op, 8+Σ(4+n), (u32 n, bytes+NUL)…}`. Also answer hcal 0x0f/0x10/0x11/0x2b/0x46 with status 0
  and forward them to the front-end as a log line (today they fall into "rejected method").
  Only Media Manager or the Tiramisu agent sends them.

---

## 6. USB (3.3, record only)

| image | kernel | USB core / hub | HCD (xhci/ehci/ohci/uhci) | usb-storage | `/sys/bus/usb` | other block paths |
|---|---|---|---|---|---|---|
| Nougat64 | 4.9.95 | no | no | no | n/a (not run) | AHCI; vfat; no sr/iso9660; no virtio-scsi |
| Pie64 | 4.19.195 | no | no | no | n/a | AHCI, virtio_scsi, sr (CD-ROM) + iso9660, vfat |
| Rvc64 | 4.19.195 (same build family as Pie) | no | no | no | n/a | same as Pie64 |
| Tiramisu64 | 5.15.119+ | no | no | no | **absent** (live, Android13) | AHCI, virtio_scsi, sr + udf, vfat, **exfat**, **virtiofs** built in |

How established [C]:
* No kernel has IKCONFIG (`IKCFG_ST` absent from the gunzipped vmlinux of every `kernel.bin`), and
  Tiramisu has no `/proc/config.gz`.
* String probes on the decompressed vmlinux (`LC_ALL=C grep -a -c -F`): `usbcore`,
  `USB device number`, `usb-storage`, `usbhid`, `new full-speed` are all **0**. The few
  `xhci`/`ehci`/`usbmon` hits are the PCI early-handoff quirk ("…dwc3 driver can claim this
  instead of xhci") and BlueStacks' anti-detection path list (`/sys/class/usbmon/usbmon1`), not
  drivers. Tiramisu live: `/sys/bus` has no `usb`.
* Modules: only the nine bst/vbox modules in `/boot/bstmods`. `CONFIG_MODULES=y`, but
  Pie/Rvc/Tiramisu use `modversions`, so new modules (usbcore + xhci-hcd + usb-storage) would
  need BlueStacks' exact kernel source and config to match symbol CRCs. Not viable now.
* vold's fstab (all images) has `voldmanaged=usb:auto` for `/devices/*/usb*/*` and
  `voldmanaged=cdrom:auto` for `/devices/*/block/sr*`. A USB stick could therefore auto-mount if
  a USB stack existed. An emulated **CD-ROM (ISO or read-only drive image)** on Pie/Rvc/Tiramisu
  might be picked up by vold as a public volume [I, untested]. Record only.
* Raw USB passthrough (`qemu-xhci` + `usb-host`) is **blocked by the guest kernels**. Drop it from
  the plan unless BlueStacks ships a USB-enabled kernel.

---

## 7. Open unknowns

1. Media Manager's import destination and its guest-side behaviour (the APK is not available;
   BlueStacks installs it at run time). It only matters if we ever want gcall 0x3f5 parity.
2. Encoding of gcall 0x3ef InstallApk arguments (3 strings assumed).
3. What switches HD-Player between the two `bst.shared_folders` values (privacy setting?).
4. Nougat: **answered for our boot** - `getenforce` says Permissive on Android 7.1.2 as
   OpenStacks boots it (init also logs "Service mountsf does not have a SELinux domain
   defined"); the mount works, files are `u:object_r:unlabeled:s0`, the shell user reads and
   writes, no AVC denials. Under an enforcing policy apps would likely be denied (no vboxsf
   rules); not relevant while the image runs permissive.
5. Whether vold sets `bst.config.mountsf` before or after `/data` decryption on every image
   (it ran 3 s after vboxsf load on Android13; static evidence only for the others).
6. Performance of phase 1: **measured** (NOTES 10ab). toybox moves 4 KiB per call (~390 MB/s
   from a warm host cache), `dd bs=8M` 8 MiB per call (4-5 GB/s warm, 109 MB/s cold from a USB
   3 stick, slowest READ 79 ms). The USB stick's 4 KiB writes sometimes take 1.4 s; under the
   BQL that froze QEMU's main loop for as long, so the port now runs lockless (3.0) and the main
   loop stays responsive (<= 2 ms). Phase 2 is not needed for responsiveness.
7. Nougat's BstCommandProcessor is odex-only and was not decompiled.

## 8. Implementation checklist

Status: 1-5 done (with the differences in 3.0, 4.2, 5.3), 6 and 7 not done (see BACKLOG
"Shared folder gaps" and "Import via the guest's own agent").

1. vmmdev: GET_HOST_VERSION → 6.1.36 r152435, features 0xF; generic HGCM buffer accessor; move
   guest props onto it (PageList). (P0)
2. `vmmdev_shfl.c`: client/handle tables, share slots (qdev props `sfN-name/path/ro`), path
   validation and confinement, then QUERY_FEATURES (1, 24), SET_UTF8, SET_SYMLINKS, MAP/UNMAP,
   CREATE, CLOSE, READ, WRITE, LIST, INFORMATION (4 variants), REMOVE, RENAME, FLUSH,
   SET_FILE_SIZE; everything else VERR_NOT_SUPPORTED. (P0)
3. Device reset clears clients and handles. (P0)
4. Front-end: instance keys and settings UI, `-device` options with escaping,
   `bst.shared_folders` override, "Open shared folder", Files-window place. (P0)
5. Import via share + `adb shell cp` + media scan; export via share. (P1)
6. bst_vmsg: string gcalls and answers to hcal 0x0f/0x10/0x11/0x2b/0x46. (P1)
7. READLINK/SYMLINK confined, COPY_FILE_PART (lastFn 27→29), async HGCM + IRQ. (P2)

Test plan: on each image after boot, `mount | grep vboxsf` shows 1–3 mounts; check
`ls -la /mnt/windows/BstSharedFolder`; check that `dd` of a 1 GiB file round-trips (sha256 on both
sides); mkdir/rename/rm, `touch -d`, `truncate`, append (`>>`); a read-only share refuses
writes with EROFS; `ln -s` fails cleanly; a host-side symlink or junction pointing outside the
share is refused; unplugging a removable drive gives EIO, not a hang.
