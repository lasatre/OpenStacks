# BlueStacks 5 camera path - RE spec and OpenStacks implementation

Issue #15, `docs/peripherals_plan.md` step 4, NOTES 10ad. How BlueStacks gives Android a camera
(its own PCI device, a V4L2 driver and per-image HALs) and how OpenStacks does the same.
Sections 0-4 are the reverse engineering (static, plus read-only probing of Android 13 before
the device existed); section 5 is what was built, section 6 the live checks with a real
webcam, section 7 what is open. "[built]" marks decisions that differ from the first plan.

Evidence (nothing of BlueStacks is shipped here, only what it does):
- KO = guest kernel module `boot/bstmods/bstcamera.ko` from each image's `initramfs.orig.bin`
  (Tiramisu64 copy identical to the live `/boot/bstmods/bstcamera.ko`). Addresses = `.text` offsets.
  Build path in the T13 module: `bst-v5.22.290/app-player/hd/Source/cam/guest/driver/CamDrv.c`.
- HAL13 = `/system/lib64/hw/camera.bst.so` (Tiramisu64), HALP = Pie64 `/system/lib64/hw/camera.x86.so`,
  HAL1 = Rvc64 / Nougat64 `/system/lib64/hw/camera.x86.so`. Function names come from the
  `.gnu_debugdata` MiniDebugInfo symtab (xz) in each `.so`.
- HP = `C:\Program Files\BlueStacks_nxt\HD-Player.exe` 5.21.550, image base 0x140000000, Ghidra
  via REA. Source file `C:\code\app-player\hd\Source\cam\Cam.cpp`.
- Disassembly work files were kept locally (`work/re_camera/`, not in the repo).

## 0. TL;DR

The camera is **not** a bstvmsg service, host call or HST stream. It is its own small PCI device:

- PCI **vendor 0x1002, device 0xB574** (`alias=pci:v00001002d0000B574`; HP registers `0xb5741002`;
  the vendor/device look swapped relative to BlueStacks' usual 0xB574 vendor, but both sides agree).
- BAR0 = 0x40 bytes of MMIO registers, BAR1 = 4 KiB shared RAM (two "frame ready" flags),
  BAR2 = 0x384000 bytes shared RAM (two frame buffers, max 1280x720 YUYV each).
- Guest kernel exposes it as a V4L2 capture device `/dev/video0` (card "bstcamera", videobuf-core,
  MMAP only, **YUYV only**, 2 buffers, 64x48 .. 1280x720). The HAL mmaps BAR2 directly.
- Frames: host writes packed YUYV (BT.601 limited range) into the queued slot, sets the slot flag in
  BAR1, sets status bit 0 and raises INTx.
- Before OpenStacks had the device, `bstcamera.ko` loaded but never bound, there was no
  `/dev/video0`, and `dumpsys media.camera` reported **0 devices**. With `bstcamera` (section 5)
  all four images list two cameras.

## 1. Guest HAL inventory

| image | HAL module | type | cameras | evidence |
|---|---|---|---|---|
| Tiramisu64 (A13) | `/system/lib64/hw/camera.bst.so` (+ `/system/lib/hw/`), loaded by `android.hardware.camera.provider@2.4-service` (`legacy/0`) | NXP i.MX "FslCameraHAL" camera3 HAL with a `BstCamera` sensor class; module API 2.2 (`HWMT` + 0x0202 @file 0x1bee8), device API 3.5 (`movabs $0x30548574454` @0xc4f7) | 2: id 0 back, id 1 front, **both on `/dev/video0`** | `CameraHAL::enumSensorSet` 0xb0c0, `matchDevNodes` 0xbc90, `matchNodeName` 0xbd90 |
| Pie64 (A9) | `/system/lib64/hw/camera.x86.so` via provider 2.4 legacy | same FslCameraHAL/BstCamera code (MiniDebugInfo has 10 `BstCamera` symbols), module 2.2, device 3.5 | 2, as above | `strings`, `nm dbg.elf` |
| Rvc64 (A11) | `/system/lib64/hw/camera.x86.so` via provider 2.4 legacy (HAL1 through `camera.device@1.0-impl`) | android-x86 `CameraFactory`/`CameraHardware`/`V4L2Camera`, camera **HAL1**, module API 1.0 | 2: back + front, both `/dev/video0` (default when `/etc/camera.cfg` is absent; it is absent in the image) | `CameraFactory::parseConfig` 0xe0a0: `access("/dev/video0")` then `newCameraConfig(0,"/dev/video0",0)` @0xe2d7 and `newCameraConfig(1,"/dev/video0",0)` @0xe301 |
| Nougat64 (A7) | `/system/lib64/hw/camera.x86.so` loaded by cameraserver | same android-x86 HAL1 | 2, same | `strings`, ioctl sites |

Common points:
- Only one device node; the kernel allows one IO user ("Only one IO user allowed", KO
  `bstcamera_file_open` 0x690), so only one of the two cameras can be open at a time. Back and front
  are the same host webcam.
- camera3 HAL (A9/A13) static info (`BstCamera::initSensorStaticData` 0x15fd0): sensor formats from
  `VIDIOC_ENUM_FMT` (only YUYV); preview/picture sizes = `1280x720` **only if** the host-reported
  max width >= 1280 (`VIDIOC_ENUM_FRAMESIZES` index 1, see 2.3; `cmpl $0x500,0x20(%rsp)` @0x16251),
  plus `640x480`, `320x240` (constant @0x63f0); fps ranges {15,30},{30,30} (@0x6430); min frame
  duration 33331760 ns; OV5640 sensor constants (2592x1944 array, 3.6288x2.7216 mm, f=3.37 mm,
  max JPEG 0x1fa400). Output streams YUYV -> NV21/NV12/YV12/BLOB(JPEG) are converted on the guest
  CPU (`fsl::ImageProcess`, `YuvToJpegEncoder`).
- HAL1 (A7/A11): `CameraHardware::getMaxWidth` 0xf560 does the same ENUM_FRAMESIZES index-1 query;
  preview size list `1280x720,640x480,320x240,320x180`.
- Orientation: camera3 HAL reads `back_camera_orient` / `front_camera_orient` (default "0"); camera
  names from `back_camera_name`/`front_camera_name` are overwritten with the literal "bstcamera".
- Flip control: both HAL families issue `VIDIOC_S_CTRL(V4L2_CID_VFLIP=0x980915, v)` with **v=1 for
  the back camera, v=0 for the front camera** (HAL13 `MMAPStream::onDeviceConfigureLocked` 0x180c0;
  HAL1 `modifyParameters` 0x11345: `setHostCamVFlip(facing==back)`). In HAL13 a property
  `bst.config.camera_sensor_rotation` with odd `value/1000` forces v=1. The value lands in BAR0+0x38
  and the host mirrors the picture **horizontally** when it is non-zero (4.3) - despite the name.

Live (Android13 under OpenStacks before the device existed, read-only):
```
$ lsmod | grep cam            -> bstcamera 16384 0 ; videobuf_core 24576 1 bstcamera
$ ls /dev/video*              -> No such file or directory
$ lshal | grep camera         -> android.hardware.camera.provider@2.4::ICameraProvider/legacy/0
$ dumpsys media.camera        -> Number of camera devices: 0 ... Camera Provider HAL legacy/0-0 (v2.5) static info: 0 devices
PCI list (sysfs vendor/device): 8086:1237 8086:7000 8086:7010 8086:7113 1af4:1000 b574:1000 1af4:10f2 1af4:10f0 80ee:cafe b574:100d  (no 1002:b574)
```
(vendor tags `demo.wizardry/sorcery/magic` in dumpsys are the AOSP sample vendor tags compiled into
camera.bst.so, harmless.)

## 2. Transport: the bstcamera PCI device

### 2.1 PCI identity and resources
| item | value | evidence |
|---|---|---|
| vendor:device | 0x1002 : 0xB574 | KO `.data` pci table `02100000 74b50000`; HP `local_1a8 = 0xb5741002` in device registration FUN_1401797a0 |
| HP name | "BlueStacks Camera Device", short name "bstcamera" | FUN_1401797a0 |
| BAR0 | MMIO, HP size 0x40, register callbacks camPciRead/camPciWrite | HP BAR table entry {type 0, size 0x40} + `local_90 = FUN_14017a090`, `local_88 = FUN_14017a210` |
| BAR1 | RAM, 0x1000 | HP entry {1, 0x1000} -> `state[0x1c]` |
| BAR2 | RAM, 0x384000 (= 2 x 1280x720x2) | HP entry {2, 0x384000} -> `state[0x1d]` |
| IRQ | MSI tried first, then INTx; host model is a level line = CTRL.bit0 && STATUS.bit0 | KO probe 0x2a0 `pci_alloc_irq_vectors(dev,1,1,PCI_IRQ_MSI)`, fallback `request_threaded_irq(pdev->irq, isr, isr_threaded, IRQF_SHARED)`; HP FUN_14017aef0 |

Guest probe (KO `bstcamera_pci_probe` 0x0): `pci_enable_device`; fails "BAR0 not assigned" if
resource 0 start is 0; `pci_request_regions`; `ioremap` BAR0 (regs), BAR1 (flags), BAR2 (frames,
phys also kept for user mmap); registers v4l2 device + `video_register_device(type VIDEO, nr 0)`
-> `/dev/video0`; requests IRQ; finally `CTRL |= 1` (interrupt enable).

### 2.2 BAR0 registers (u32, little endian)
| off | guest access | meaning | host behaviour (HP) |
|---|---|---|---|
| 0x00 | R/W | CTRL. bit0 = IRQ enable (probe sets). bit1 = streaming: STREAMON sets it and **reads it back**; if the host cleared it the guest logs "Host refused to enable streaming" and STREAMON fails -ENODEV. STREAMOFF clears it. | write: on 0->1 of bit1 calls camBeginCapture(width, height, 30); if that fails the stored value has bit1 cleared. On 1->0 camEndCapture. Read returns stored value (`state+0xcc`). |
| 0x08 | R/W | STATUS. bit0 = frame-complete interrupt pending. INTx ISR (`bstcamera_isr` 0x3c0) reads it, if bit0 clear returns IRQ_NONE, else writes `status & ~1`. | write stores the value and re-evaluates the IRQ level (FUN_14017aef0). Host sets bit0 per completed frame. |
| 0x10 | W | width (S_FMT) | stored (`state+0xd4`), "Capture width set as %u" |
| 0x18 | W | height (S_FMT) | stored (`state+0xd8`) |
| 0x20 | W | QUEUE: buffer slot index 0/1 the guest just queued (`buf_queue` 0x980 first writes BAR1[slot]=0) | camEnqueueBufferBySlot: if slot<2 and CTRL.bit1: flags[slot]=0, push {bar2 + slot*PAGE_ALIGN(w*h*2), PAGE_ALIGN(w*h*2), &flags[slot], slot} on a FIFO. Else "Invalid capture buffer slot". |
| 0x30 | R | max width of the host camera (ENUM_FRAMESIZES with index 1 and pixel_format != 0x6666 returns it in `discrete.height`'s position, +0x10) | widest entry of `QMediaDevices::defaultVideoInput().photoResolutions()` (FUN_1401794f0) - note: the default device, not the selected one |
| 0x38 | W | "VFLIP" value from `VIDIOC_S_CTRL(0x980915)` | stored (`state+0xf0`); non-zero => horizontal mirror of each frame |
| 0x40 | R | (T13 module only) number of discrete frame sizes, for ENUM_FRAMESIZES with pixel_format 0x6666 | **not implemented** in HP 5.21.550 (read -> "Cannot read iomem offset", error) |
| 0x48 | W | (T13 only) frame size index select | not implemented in HP |
| 0x50 / 0x58 | R | (T13 only) width / height of the selected size | not implemented in HP |

Offsets 0x28/0x30 also appear in HP's write callback, but as BAR1/BAR2 mapping notifications from
HP's PCI framework (map guest-physical BAR -> host pointer, sizes 0x1000/0x384000), not guest register
writes. The 0x40..0x58 size enumeration exists only in the Tiramisu64 module (5.22.290 build;
`cmpl $0x6666,0x4(%rdx)` at KO 0x143c) and no shipped HAL uses pixel_format 0x6666, so it can be left
out or implemented as an extension.

### 2.3 Shared memory
- BAR1: `u32 ready[2]` at +0 and +4. Guest clears ready[slot] when it queues the slot; host sets it
  to 1 after the frame is written.
- BAR2: frame slot `i` at `i * PAGE_ALIGN(w*h*2)` (HP camEnqueueBufferBySlot; matches videobuf's
  `boff = i * PAGE_ALIGN(bsize)` used by the guest mmap, KO `bstcamera_qtype_mmap_mapper` 0xc60:
  `remap_pfn_range(vma, start, (bar2_phys>>12) + vm_pgoff, size <= 0x1c2000, ...)`). Userspace (the
  HAL) reads frames straight out of BAR2.
- Frame format: packed YUYV 4:2:2 (`V4L2_PIX_FMT_YUYV` 0x56595559, the only format the driver
  enumerates/accepts), `bytesperline = 2*w`, `sizeimage = 2*w*h`, field NONE.
- Size limits (driver `v4l_bound_align_image`): w 64..1280 (align 2^2), h 48..720.

### 2.4 Buffer/slot protocol and the guest's assumptions
- Driver forces 2 buffers (`reqbufs` sets count=2; `buf_setup` clamps to 1..2).
- Slot index is **not** the videobuf index: `buf_prepare` (0x870) assigns `slot = counter++ % 2`
  (per open file). This only lines up with the BAR2 offset (videobuf index) because the HAL queues
  0,1,0,1... Keep the host strictly "slot from the QUEUE register".
- Completion (`bstcamera_isr_threaded` 0x420): while streaming, take the head of the queued list; if
  `BAR1[slot] != 0`, mark it DONE (size = sizeimage, timestamp = ktime) and wake the reader; repeat.
  So frames must complete in queue order.
- No frame rate control ioctl (S_PARM absent); HP runs at a fixed 30 fps.
- Unimplemented ioctls panic the guest: `read()`, `poll()`, `S_STD`, `ENUM_INPUT`, `G_INPUT`,
  `S_INPUT`, `QUERYCTRL`, `G_CTRL` all call `panic("%s() TODO")`. The shipped HALs never call them;
  any other V4L2 client in the guest (e.g. a test tool doing `poll`) will crash the guest.

### 2.5 Sequence (guest view)
```
open /dev/video0                      (one user max)
S_FMT YUYV WxH        -> BAR0[0x10]=W, BAR0[0x18]=H
S_CTRL VFLIP v        -> BAR0[0x38]=v            (HAL: v = back ? 1 : 0)
REQBUFS 2 MMAP, QUERYBUF, mmap(BAR2 + i*PAGE_ALIGN(2WH))
QBUF slot 0, QBUF slot 1  -> BAR1[s]=0; BAR0[0x20]=s
STREAMON              -> BAR0[0x00] |= 2; read back; bit1 clear => -ENODEV
  host: frame -> BAR2 slot, BAR1[s]=1, STATUS|=1, IRQ
  guest ISR: STATUS &= ~1; threaded ISR completes slot; DQBUF; HAL converts; QBUF again
STREAMOFF             -> BAR0[0x00] &= ~2
```

## 3. Host side in HD-Player.exe (5.21.550)

Global camera state `DAT_140af74d8` (offsets below). Functions (unnamed in the binary, named by their
log strings):

| addr | role |
|---|---|
| 0x1401797a0 | device registration: name "bstcamera"/"BlueStacks Camera Device", id 0xb5741002, BAR table {0x40 regs, 0x1000, 0x384000}, callbacks camPciRead / camPciWrite / reset(FUN_14017aea0 unmaps both BARs); reads the instance setting `camera_device` into `state+0x88` |
| 0x14017a090 | camPciRead (0x00, 0x08, 0x30) |
| 0x14017a210 | camPciWrite / camUpdateControlRegister / camEnqueueBufferBySlot |
| 0x140178d70 | camBeginCapture(w,h,fps=30): fails (-1) if `QMediaDevices::videoInputs()` is empty, else queues the start lambda on the Qt main thread |
| 0x140177c80 | start lambda: pick device, build QCamera + QMediaCaptureSession + QImageCapture, connect `imageAvailable`, call camStartCamera, start a QTimer |
| 0x14017a8e0 | camStartCamera: `QCamera::setActive(true)`; choose the `videoFormats()` entry whose resolution is exactly WxH with the highest max fps; fail "No supported camera settings available for fps %d, resolution %d x %d" if none reaches 30 fps; `setCameraFormat` |
| 0x14017b5c0 | timer slot (every 1000/30 ms): `if (imageCapture->isReadyForCapture()) imageCapture->capture()` |
| 0x140179c50 | camOnImageAvailable(id, QVideoFrame): pop one queued slot; frame -> QImage -> `convertToFormat(ARGB32)`; if BAR0[0x38]!=0 `mirrored(horizontal=true, vertical=false)` (r8b=1, r9b=0 at 0x140179e10); if a global flag (`*(DAT_140af6950+0x1d8)`, FUN_14005b610) is set: crop centre to (h*h/w)xh, rotate 270 deg, scale to wxh; convert BGRA->YUYV (FUN_140178f50) into the slot; `ready[slot]=1`; `STATUS|=1`; set IRQ level |
| 0x140178f50 | BGRA -> YUYV, BT.601 limited range, 16.16 fixed point: Y = (0x1910 B + 0x810f G + 0x41bd R + 0x8000)>>16 + 16; U = (0x7070 B - 0x4a7e G - 0x25f2 R + 0x8000)>>16 + 128; V = (0x7070 R - 0x5e27 G - 0x1249 B + 0x8000)>>16 + 128; U/V from the even pixel only; assumes stride = 4w |
| 0x140179270 / 0x14017b310 | camEndCapture / camStopCamera: stop timer, `setActive(false)`, delete camera/session/capture/timer |
| 0x140179680 | "does device support WxH": searches `photoResolutions()` |

Behaviour notes:
- **Capture is still-image polling**: a 33 ms QTimer calls `QImageCapture::capture()`; each
  `imageAvailable` delivers one frame. No QVideoSink. Frames arrive only as fast as the platform's
  still-capture path allows.
- **Device selection** (0x140177c80): the device whose `description()` equals the per-instance
  string `bst.instance.<name>.camera_device` (bluestacks.conf; empty on this box, e.g.
  `bst.instance.Pie64.camera_device=""`), else `defaultVideoInput()`. If that device lacks WxH in
  `photoResolutions()`, the first other device that has it is used. A stats callback reports
  device/resolutions (`/app_player/camera_stats`).
- The requested size must exist **exactly** on the webcam at >= 30 fps, otherwise streaming is refused.
  No scaling except in the rotate path. 320x180 (HAL1 list) or 320x240 often fail on real webcams.
- "Multiple cameras detected" / `bst.show_camera_detection_message` / Settings > Devices > Camera
  (`plrCameraDevicesModel`, `populateCameraDevices`, `selectedCameraIndex`) are the UI that writes
  `camera_device`. No in-use indicator was found in the camera code.
- Without a webcam (this box): max width reads 0 (only 640x480/320x240 advertised) and STREAMON is
  refused, so apps see the camera list but opening fails.

## 4. Unknowns / assumptions
1. `*(DAT_140af6950+0x1d8)` (rotate path) - guessed to be a portrait/rotated-display mode; not traced.
   OpenStacks can skip it initially (the guest rotates via `*_camera_orient`).
2. Whether HP registers the device unconditionally: the registration runs from the player init next
   to "Initializing cam..." (0x1400829c9); no setting gate seen, not fully verified.
3. Whether BAR sizes must be exact: the guest takes sizes from the PCI resources; BAR2 must be
   >= 2*PAGE_ALIGN(2*w*h) for the largest size (0x384000). QEMU needs power-of-two BARs, so 4 MiB.
4. MSI vs INTx: the guest prefers MSI. In MSI mode its hard ISR does not read/clear STATUS.
   OpenStacks offers no MSI capability -> INTx path (HP's level model). [built, works live: dmesg
   "bstcamera: Using IRQ 11" on all four images]
5. BlueStacks itself was not run with a webcam; OpenStacks was (section 6).
6. VFLIP: confirmed live in OpenStacks: the HALs set 1 for the back camera (BAR0+0x38), and the
   back camera's photos come out mirrored, the front camera's not (section 6).
7. [built, new] A refused STREAMON wedges the camera3 HAL (A9/A13): `onDeviceStartLocked
   VIDIOC_STREAMON failed: No such device`, its thread exits with `/dev/video0` still open, the
   app waits forever on a grey placeholder, and every later open fails ("Only one IO user
   allowed" in dmesg, `Illegal argument to HAL module` in the app) until the camera provider
   restarts. So BlueStacks without a webcam leaves the camera HAL in that state too [I], and
   OpenStacks never refuses for "camera off" (section 5.2).

## 5. OpenStacks implementation [built]

### 5.1 QEMU device `bstcamera` (`qemu/hw/misc/bst_camera.c`, helpers `bst_camera_conv.h`)
- PCI 1002:B574, class 0, INTx A, **no MSI** (the driver falls back to INTx, section 4.4).
  Front-end slot 0x0d: its line is shared with bstpgaipc and bstvmsg, never with bstaudio (whose
  ISR logs every foreign IRQ).
- BAR0 0x100 MMIO (HP has 0x40; the Tiramisu64 driver reads up to 0x58). Registers per 2.2:
  CTRL, STATUS (written value stored, IRQ re-evaluated), WIDTH/HEIGHT (stored raw, validated at
  STREAMON), QUEUE, MAXW (always 1280: the front-end scales, so 720p is always offered), MIRROR,
  and the Tiramisu64 table at 0x40..0x58 (3 sizes: 1280x720, 640x480, 320x240; an index out of
  range reads 0).
- BAR1 4 KiB RAM (`ready[2]`), BAR2 4 MiB RAM, **64-bit prefetchable** (above 4 GiB, outside the
  uncachable 32-bit hole, as bstpgaipc's BAR2 in NOTES 10n; the HAL reads whole frames from it;
  `bar2-64=off` for 32-bit kernels).
- STREAMON (CTRL bit1 0->1) is decided inside the MMIO write. Refused (bit1 cleared) only for a
  size the driver never produces (`bstcam_size_ok`: w 64..1280 even, h 48..720, both slots
  inside BAR2); the size is latched. Accepted otherwise, **also with the camera off** [built]:
  refusing wedges the camera3 HAL (section 4.7), so "off" means black frames instead.
- QUEUE: only while streaming, slot 0/1, not already queued, at most 2 queued (anything else is
  logged, five times per stream, and ignored); clears `ready[slot]`. Frames complete in queue
  order: a frame goes into the oldest queued slot at `slot * PAGE_ALIGN(2wh)` (latched size),
  then `ready[slot]=1`, `STATUS|=1`, IRQ level = CTRL.bit0 && STATUS.bit0. No slot queued: the
  frame is dropped.
- Conversion BGRA -> YUYV (HP's BT.601 fixed-point formula, U/V from the even pixel, mirrored
  when MIRROR != 0) in C on the main loop: 1.6 ms per 1280x720 frame (gcc -O2, this box).
- Black frames (Y 16, U/V 128) at 10 fps into queued slots when: the camera is off, the
  front-end is not connected, no host frame came within 500 ms of the start (camera opening),
  or host frames stopped for 3 s (a camera unplugged or blocked; a slow camera in dim light
  never flickers black). Apps keep running instead of waiting forever.
- Properties: `camera` (bool, runtime `qom-set`, default off), `streaming` (read-only: the guest
  streams and the camera is on, i.e. the host camera is wanted; the player's indicator),
  `stream-sessions` (read-only, streams that asked for the host camera; short sessions still
  show), `host-frames` / `black-frames` (read-only counters), `chardev`, `shm`, `bar2-64`.
- Reset (`system_reset`): stream stopped, `stop` to the front-end, registers and BAR1 cleared.
- Hardening [built, after review]: not hot-pluggable (`dc->hotpluggable = false`; a guest
  write to the PIIX4 eject port 0xae08 freed the device with its timer live; the same applied
  to every OpenStacks device and was fixed for all), a real `exit`, unmigratable vmsd, no guest
  memory writes or IRQ while the VM is stopped, front-end lines parsed with strict decimal
  fields, log lines rate-limited (40 per 10 s), `blocked` at most every 5 s.
- IRQ, observed: slot 0x0d's INTx is IRQ 11 on the guests (shared with bstvmsg and bstpgaipc,
  whose ISRs stay quiet); bstaudio is on IRQ 10 with virtio-net and vboxguest.

### 5.2 Host channel
- Lines over the `chardev` (a localhost socket, QEMU the server, port = monitor port + 3000):
  - front-end -> QEMU, first line of every connection: `auth <token>` (with a `tokenfile`
    device property; nothing else is read or sent before it, NOTES 10af.4),
  - QEMU -> front-end: `hello 1 <mapping name>` (on connect, plus `start` again if a stream is
    running),
    `start <w> <h>` (open the host camera for this size), `stop`, `a <k>` (half k consumed),
    `blocked` (an app streams but the camera is off: the player says why it is black).
  - front-end -> QEMU: `f <k> <w> <h>` (a BGRA frame in half k), `e <text>` (logged).
  Lines over 127 bytes are dropped whole; `k` must be 0/1 and `w x h` the latched size.
  The wanted state (`start w h` / `stop`) is sent coalesced (20 ms), again when the socket was
  full (a G_IO_OUT watch), every 2 s while connected, and at once when an unwanted frame
  arrives: a dropped line can not leave the webcam on [built, after review].
- Frames go through a shared mapping (`shm` property; header page + two 1280x720x4 halves,
  7.4 MB): Windows a pagefile-backed mapping `Local\openstacks-cam-<instance>-<nonce>` (no disk
  writes; owner-only DACL plus a medium no-read-up label, so low-integrity processes of the
  same user can't read frames; an existing mapping of that name is refused; the front-end
  opens it with OpenFileMappingW and never creates one), Linux a file `/dev/shm/openstacks-cam-<uid>-<instance>-<nonce>` (RAM; created by QEMU with
  O_EXCL|O_NOFOLLOW 0600 after removing a stale one it owns, every page reserved with
  posix_fallocate (a hole in a full or over-quota tmpfs is SIGBUS for whoever touches it),
  mapped read-only by QEMU, which keeps the fd and checks the size before each frame (a shrunk
  file means no more host frames, never SIGBUS); QEMU unlinks it at exit when its exit
  notifiers run, but on Linux gr_render leaves through `_exit` first, so the front-end removes
  the instance's frame files when it stops the instance, and before each launch; the front-end
  checks owner, type and size before mapping it, and reserves the pages of a sparse one). The nonce is new per launch
  (a front-end still holding the previous QEMU's view never collides); QEMU announces the
  name in `hello`, and the front-end opens only its own instance's names of that shape, never
  an arbitrary path from the socket. A half is rewritten only after its `a <k>`, so QEMU never reads
  a frame being written.
- Why not the frames over the socket: 1280x720 BGRA at 30 fps is 110 MB/s of chardev reads in
  4 KiB pieces on QEMU's main loop. YUYV can't be produced in Python cheaply, so the C side
  converts.

### 5.3 Front-end (`frontend/openstacks/camera.py`, player, manager)
- `CameraBridge` per player tab: connected only while the instance runs (QTcpSocket, retries
  every 2 s), opens the host camera on `start` and closes it on `stop` or disconnect (the camera
  LED follows the guest's use). It enforces the setting itself: `start` counts only after
  `hello 1` and only while the setting is on, switching it off closes the webcam at once, the
  same `start` again is ignored, a reopen releases the old QCamera synchronously. Qt Multimedia: `QCamera` + `QMediaCaptureSession` + `QVideoSink` (a video
  stream, not HD-Player's 33 ms still-capture polling). Backend: Media Foundation on Windows
  (`QT_MEDIA_BACKEND=windows`), FFmpeg/V4L2 on Linux.
- Format choice (`pick_format`): the smallest camera format covering the requested size at
  >= 29 fps, uncompressed first, else the closest. Each frame: `toImage()` (kept off OpenGL
  on Linux with `Qt::AA_ForceRasterWidgets`: Qt's GLX integration aborts the process when GLX
  has no driver; 5 failed conversions in a row close the camera, QEMU sends black), centre crop to the
  guest's aspect (`crop_rect`), smooth scale to exactly w x h, `Format_RGB32` (B,G,R,X bytes),
  copied into a free half, `f <k> w h`. Capped at 32 fps. Any size the guest asks for works
  (HD-Player refuses sizes the webcam lacks). Cost on the GUI thread, measured: 3.8 ms per
  frame at 1280x720 (NV12 source), 2.0 ms at 640x480, 1.2 ms at 320x240.
- Device: per-instance `camera` (bool, default off) and `camera_device` (a
  `QCameraDevice.description()`, "" = system default), like BlueStacks' `camera_device`. A chosen
  device that is not connected is **not** replaced by another camera [built]: the guest gets
  black frames and the player says so (a privacy choice: a picked external camera must not fall
  back to a built-in one). Settings dialog: Camera = Off / System default (name) / each camera,
  plus "(not connected)" for a remembered absent one.
- Applied live: `QemuEngine.set_camera` (the microphone's serialized qom-set worker, generalized
  to one worker per (instance, property) sharing one monitor lock per instance), from the
  settings dialog (with or without a player window) and the player's rail button (slashed
  camera = off, camera = on, camera + red dot = in use). The player polls `camera` /
  `streaming` / `stream-sessions` with the microphone poll every 1.5 s, re-sends a setting the
  device disagrees with, shows the dot for at least 2 s per session and adds `● cam` to the tab;
  the dot also shows whenever the webcam is open in the front-end.
- Errors reach the activity log / status bar: the camera reports an error (Windows privacy hint,
  Linux `video` group hint), no picture 6 s after opening (in use elsewhere: Media Foundation
  just delivers nothing), device not connected, frame mapping unavailable.
- Device presence [built]: `bstcamera` is attached to every instance whose QEMU build has it,
  whatever the setting, and is not part of the `devices` list (existing configs list their
  devices explicitly). With the camera off, apps still list two cameras and get a black
  picture. Chosen over omitting the device when off: the setting applies at run time with no
  restart, the camera list Android caches at boot never changes, and it matches BlueStacks
  (which always registers the device) minus the HAL wedge.
- Packaging: QtMultimedia is no longer excluded. Windows keeps `windowsmediaplugin.dll` +
  `Qt6Multimedia.dll` and drops the FFmpeg plugin and libraries (about 20 MB): +2.3 MB.
  Linux keeps the FFmpeg plugin with its bundled libav* (V4L2 cameras); that plugin links
  Qt6Quick/Qt6Qml (+QmlModels, QmlMeta, QmlWorkerScript), which the spec used to drop (without
  them: "No QtMultimedia backends found"); the GStreamer plugin and the build machine's
  libpulse family stay out (the desktop's libpulse is used, as for QEMU): +41 MB unpacked,
  +16.6 MB gzipped. `--smoke` checks the backend plugin, that a backend
  really loads (decodable formats > 0) and lists the cameras it sees; `build_linux.sh` fails
  when the FFmpeg plugin has an unresolved dependency.

## 6. Verification [L]

Windows 11 dev box, Logitech C920 webcam, Windows camera access for desktop apps on (no
prompt appeared), app from source unless noted.
- Android 13 and Pie64: `/dev/video0` (`bstcamera: Using IRQ 11`), `dumpsys media.camera`
  "Number of camera devices: 2". Camera app (`com.android.camera2`): live preview of the
  webcam, photos 1280x720 pulled. Back camera: HAL writes VFLIP 1, preview and photo mirrored;
  front: VFLIP 0, the photo shows the scene the right way round (the app mirrors its preview).
  The C920 delivers about 15 fps in this room's light (the same with a bare Qt test program),
  and the guest got 2985 of the 2996 frames sent in one session.
- Indicator: tab `Android13 ● cam` and the red-dot camera on the rail while streaming, both gone
  after the app closes.
- Setting off: opening the camera app gives a black preview, the qemu log shows `stream on ...
  (camera off: black frames)` and no `host camera requested`, the activity log the `blocked`
  message and no `opened`. Turning it on mid-stream switches to the webcam picture; turning it
  off mid-stream releases the webcam and the app shows black. Before the black-frame change, a
  refused STREAMON wedged the HAL exactly as in section 4.7.
- Repeated open/close and size switching (`tools/cam_probe` CamStress, camera API 1, both
  cameras x 1280x720 / 640x480 / 320x240, twice): 12/12 opens with real pictures on Android 13
  and Pie64, no panic in dmesg or the serial log. Android 7 (HAL1, plus 320x180): 8/8 at the
  webcam's frame rate. Android 11 (HAL1): the camera app shows the webcam picture; CamStress
  is refused there by camera policy for its `android`/root identity (a test-tool limit).
- Packaged (PyInstaller + assemble, Windows): `--smoke` passes and sees the C920; the packaged
  app streamed the webcam into Pie64's camera app. Linux PyInstaller build (WSL, not the full
  AppImage): the frozen app loads the FFmpeg backend (`qt.multimedia.plugin: Loading media
  backend "ffmpeg"`, no "No QtMultimedia backends found").
- `qemu/tests/camera_qtest.py` (QEMU with `-accel qtest`, the script plays guest driver and
  front-end): register model, protocol, YUYV bytes against the Python reference with and
  without mirror, black frames, hostile slots/sizes/lines; passes on the Windows build and the
  Linux build (WSL), where it also checks the `/dev/shm` file is removed at exit.

- Review round: the guest-side eject, lost-stop, flood, low-integrity and stopped-VM cases are
  covered by `qemu/tests/camera_qtest.py` and small PoCs (NOTES 10ad); after the fixes the
  webcam preview on Android 13 and Pie64 and the indicator were re-checked live, and turning
  the setting off mid-stream closed the webcam within the same second.

## 7. Open points
- Linux capture is live-tested on Fedora 45 (FFmpeg backend, V4L2 UVC webcam; NOTES 10ad for
  the GLX abort it first hit).
- Rotation (HP's `+0x1d8` crop-rotate path) is not reproduced; the guest's `*_camera_orient`
  props stay 0. Portrait instances show the landscape webcam picture.
- Frame conversion runs on the GUI thread (about 4 ms per 720p frame); move it to a worker if
  it shows up with several instances streaming.
- No separate back/front host cameras (both map to one `/dev/video0`, a guest limit).
