/*
 * BlueStacks "bstcamera" PCI camera (1002:B574), NOTES 10ad, docs/re/camera_spec.md.
 *
 * Guest side: bstcamera.ko turns this into a V4L2 capture device /dev/video0 (YUYV only,
 * 2 buffers, 64x48..1280x720); the images' camera HALs mmap BAR2 and read frames from it.
 *
 *   BAR0 (MMIO, 0x100; HD-Player has 0x40, the Tiramisu64 driver also reads 0x40..0x58)
 *     0x00 CTRL    bit0 IRQ enable, bit1 streaming. The guest sets bit1 at STREAMON and
 *                  reads it back at once: cleared = refused (-ENODEV).
 *     0x08 STATUS  bit0 frame ready (the INTx ISR clears it)
 *     0x10 WIDTH, 0x18 HEIGHT (S_FMT)
 *     0x20 QUEUE   slot 0/1 the guest just queued (it cleared BAR1 ready[slot] first)
 *     0x30 MAXW    widest host size (always 1280: the front-end scales)
 *     0x38 MIRROR  non-zero: mirror horizontally (V4L2_CID_VFLIP; HALs: back camera = 1)
 *     0x40 NSIZES, 0x48 SIZESEL, 0x50 SIZEW, 0x58 SIZEH (Tiramisu64 driver only, unused by
 *                  every shipped HAL)
 *   BAR1 (RAM 4 KiB)  u32 ready[2]
 *   BAR2 (RAM 4 MiB)  frame slot i at i * PAGE_ALIGN(w*h*2), packed YUYV
 *   INTx A, level = CTRL.bit0 && STATUS.bit0. No MSI capability (the driver falls back).
 *
 * Host side: the front-end (openstacks/camera.py) captures with Qt Multimedia only while
 * the guest streams and the `camera` property is on. Channel: the `chardev` (a localhost
 * socket) carries lines, frames go through a shared mapping named by `shm` (Windows: a
 * pagefile-backed mapping name; elsewhere: a file path, normally in /dev/shm):
 *     QEMU -> front-end   hello 1 | start <w> <h> | stop | a <k> (half k consumed) | blocked
 *     front-end -> QEMU   f <k> <w> <h>   (BGRA w*h, stride 4w, in half k) | e <text>
 * With `camera` off the front-end is never asked to open the host camera; STREAMON still
 * succeeds and the guest gets black frames (refusing it wedges the camera3 HAL until its
 * provider restarts, see cam_write_ctrl), and the front-end gets "blocked" to tell the user.
 * While streaming without host frames (front-end away, camera opening or failed, setting
 * switched off mid-stream) the guest gets black frames at 10 fps so apps do not hang.
 *
 * Everything the guest writes (sizes, slots) is validated; the guest panics only on V4L2
 * ioctls the shipped HALs never issue (read, poll, S_STD, inputs, QUERYCTRL, G_CTRL),
 * nothing the host can cause.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qapi/visitor.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qemu/atomic.h"
#include "system/system.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "chardev/char-fe.h"
#include "qom/object.h"
#include "system/memory.h"

#ifndef _WIN32
#include <sys/mman.h>
#endif

#include "bst_camera_conv.h"

#define TYPE_BST_CAMERA "bstcamera"
OBJECT_DECLARE_SIMPLE_TYPE(BstCameraState, BST_CAMERA)

#define CAM_BAR0_SIZE   0x100
#define CAM_BAR1_SIZE   0x1000

#define REG_CTRL        0x00
#define REG_STATUS      0x08
#define REG_WIDTH       0x10
#define REG_HEIGHT      0x18
#define REG_QUEUE       0x20
#define REG_MAXW        0x30
#define REG_MIRROR      0x38
#define REG_NSIZES      0x40
#define REG_SIZESEL     0x48
#define REG_SIZEW       0x50
#define REG_SIZEH       0x58

#define CTRL_IRQ        1u
#define CTRL_STREAM     2u

#define BLACK_PERIOD_NS (100 * 1000 * 1000)     /* synthetic frames: 10 fps */
#define BLACK_AFTER_NS  (500 * 1000 * 1000)     /* ... when no host frame came this long */
#define BLACK_STALL_NS  (3000 * 1000 * 1000LL)  /* ... or, after host frames, a stall: a slow
                                                   camera (dim light) never flickers black */

static const uint16_t cam_sizes[][2] = { {1280, 720}, {640, 480}, {320, 240} };

struct BstCameraState {
    PCIDevice parent_obj;

    MemoryRegion bar0, bar1, bar2;
    uint8_t *flags;             /* BAR1 */
    uint8_t *frames;            /* BAR2 */
    bool bar2_64;

    uint32_t ctrl, status, w, h, mirror, sizesel;
    uint32_t sw, sh;            /* size latched at STREAMON (validated) */
    uint8_t fifo[2];            /* queued slots, oldest first */
    unsigned nq;
    bool streaming;             /* the guest streams (accepted STREAMON) */
    bool camera;                /* host camera allowed (qom-set ... camera on|off) */
    bool host_started;          /* "start" sent to the front-end */
    uint32_t sessions;          /* streams that asked for the host camera */
    uint32_t frames_host, frames_black;
    int64_t last_host_ns;
    bool host_seen;             /* a host frame arrived since the host camera was started */
    QEMUTimer *black_timer;
    unsigned warn_queue, warn_frame;

    CharFrontend chr;
    bool fe_open;
    char line[128];
    unsigned linelen;
    bool line_drop;

    char *shm_name;
    const uint8_t *shm;         /* read-only view of the front-end's frames */
    char *shm_path;             /* POSIX: file to unlink at exit */
    Notifier exit_notifier;
};

/* ------------------------------------------------------------- front-end channel */

static void cam_send(BstCameraState *s, const char *fmt, ...) G_GNUC_PRINTF(2, 3);

static void cam_send(BstCameraState *s, const char *fmt, ...)
{
    char buf[96];
    va_list ap;
    int n;

    if (!s->fe_open) {
        return;
    }
    va_start(ap, fmt);
    n = vsnprintf(buf, sizeof(buf) - 1, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    n = MIN(n, (int)sizeof(buf) - 2);
    buf[n++] = '\n';
    qemu_chr_fe_write(&s->chr, (const uint8_t *)buf, n);   /* non-blocking */
}

/* The host camera is wanted while the guest streams and the setting allows it. */
static void cam_host_update(BstCameraState *s)
{
    bool want = s->streaming && s->camera;

    if (want && !s->host_started) {
        s->host_started = true;
        s->host_seen = false;
        s->last_host_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        cam_send(s, "start %u %u", s->sw, s->sh);
        fprintf(stderr, "[bstcamera] host camera requested %ux%u (front-end %s)\n",
                s->sw, s->sh, s->fe_open ? "connected" : "not connected");
    } else if (!want && s->host_started) {
        s->host_started = false;
        cam_send(s, "stop");
        fprintf(stderr, "[bstcamera] host camera released\n");
    }
}

/* ------------------------------------------------------------------ frames */

static void cam_update_irq(BstCameraState *s)
{
    pci_set_irq(PCI_DEVICE(s), (s->ctrl & CTRL_IRQ) && (s->status & 1));
}

/* Oldest queued slot's YUYV buffer, or NULL when the guest has none queued. */
static uint8_t *cam_next_slot(BstCameraState *s, unsigned *slot)
{
    if (!s->streaming || !s->nq) {
        return NULL;
    }
    *slot = s->fifo[0];
    return s->frames + bstcam_slot_offset(*slot, s->sw, s->sh);
}

static void cam_complete(BstCameraState *s)
{
    unsigned slot = s->fifo[0];

    s->fifo[0] = s->fifo[1];
    s->nq--;
    smp_wmb();                              /* frame bytes before the ready flag */
    stl_le_p(s->flags + 4 * slot, 1);
    s->status |= 1;
    cam_update_irq(s);
}

static void cam_host_frame(BstCameraState *s, unsigned k, uint32_t w, uint32_t h)
{
    unsigned slot;
    uint8_t *dst;

    if (!s->shm || !s->streaming || !s->camera) {
        return;
    }
    if (w != s->sw || h != s->sh) {         /* from before a size change: drop */
        if (s->warn_frame++ < 5) {
            fprintf(stderr, "[bstcamera] frame %ux%u dropped (stream is %ux%u)\n",
                    w, h, s->sw, s->sh);
        }
        return;
    }
    s->last_host_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    s->host_seen = true;
    dst = cam_next_slot(s, &slot);
    if (!dst) {
        return;                             /* the guest has no buffer free: drop */
    }
    smp_rmb();
    bstcam_bgra_to_yuyv(s->shm + BSTCAM_SHM_HDR + (size_t)k * BSTCAM_SHM_HALF,
                        (size_t)w * 4u, dst, w, h, s->mirror != 0);
    if (s->frames_host++ == 0) {
        fprintf(stderr, "[bstcamera] first host frame %ux%u%s\n", w, h,
                s->mirror ? " (mirrored)" : "");
    }
    cam_complete(s);
}

static void cam_black_tick(void *opaque)
{
    BstCameraState *s = opaque;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    unsigned slot;
    uint8_t *dst;

    if (!s->streaming) {
        return;
    }
    if (!s->camera || !s->fe_open ||
        now - s->last_host_ns >= (s->host_seen ? BLACK_STALL_NS : BLACK_AFTER_NS)) {
        dst = cam_next_slot(s, &slot);
        if (dst) {
            bstcam_fill_black(dst, s->sw, s->sh);
            if (s->frames_black++ == 0) {
                fprintf(stderr, "[bstcamera] no host frames: black frames\n");
            }
            cam_complete(s);
        }
    }
    timer_mod(s->black_timer, now + BLACK_PERIOD_NS);
}

static void cam_stream_stop(BstCameraState *s)
{
    s->streaming = false;
    s->nq = 0;
    timer_del(s->black_timer);
    cam_host_update(s);
}

/* ------------------------------------------------------------------ BAR0 */

static void cam_write_ctrl(BstCameraState *s, uint32_t val)
{
    bool was = s->ctrl & CTRL_STREAM, want = val & CTRL_STREAM;

    if (want && !was) {
        /* Decided here: the guest reads CTRL back right after this write. A refusal is
         * only for sizes the driver never produces: the shipped camera3 HAL does not
         * recover from a failed STREAMON (its thread exits with /dev/video0 still open,
         * every later open fails "Only one IO user allowed" until the provider restarts).
         * So with the camera off the stream is accepted and gets black frames. */
        if (!bstcam_size_ok(s->w, s->h)) {
            val &= ~CTRL_STREAM;
            fprintf(stderr, "[bstcamera] streaming refused: bad size %ux%u\n", s->w, s->h);
        } else {
            s->sw = s->w;
            s->sh = s->h;
            s->nq = 0;
            s->streaming = true;
            if (s->camera) {
                s->sessions++;
            } else {
                cam_send(s, "blocked");     /* the front-end tells the user why it is black */
            }
            s->warn_queue = s->warn_frame = 0;
            fprintf(stderr, "[bstcamera] stream on %ux%u mirror=%u%s\n", s->sw, s->sh,
                    s->mirror, s->camera ? "" : " (camera off: black frames)");
            cam_host_update(s);
            timer_mod(s->black_timer,
                      qemu_clock_get_ns(QEMU_CLOCK_REALTIME) + BLACK_PERIOD_NS);
        }
    } else if (!want && was) {
        fprintf(stderr, "[bstcamera] stream off (%u host / %u black frames so far)\n",
                s->frames_host, s->frames_black);
        cam_stream_stop(s);
    }
    s->ctrl = val;
    cam_update_irq(s);
}

static void cam_write_queue(BstCameraState *s, uint32_t slot)
{
    if (!s->streaming || slot > 1 || s->nq >= 2 || (s->nq == 1 && s->fifo[0] == slot)) {
        if (s->warn_queue++ < 5) {
            fprintf(stderr, "[bstcamera] invalid capture buffer slot %u (streaming=%d, "
                    "queued=%u)\n", slot, s->streaming, s->nq);
        }
        return;
    }
    stl_le_p(s->flags + 4 * slot, 0);
    s->fifo[s->nq++] = (uint8_t)slot;
}

static uint64_t cam_bar0_read(void *opaque, hwaddr addr, unsigned size)
{
    BstCameraState *s = opaque;

    switch (addr & ~3) {
    case REG_CTRL:    return s->ctrl;
    case REG_STATUS:  return s->status;
    case REG_WIDTH:   return s->w;
    case REG_HEIGHT:  return s->h;
    case REG_MAXW:    return BSTCAM_MAX_W;
    case REG_MIRROR:  return s->mirror;
    case REG_NSIZES:  return ARRAY_SIZE(cam_sizes);
    case REG_SIZESEL: return s->sizesel;
    case REG_SIZEW:
        return s->sizesel < ARRAY_SIZE(cam_sizes) ? cam_sizes[s->sizesel][0] : 0;
    case REG_SIZEH:
        return s->sizesel < ARRAY_SIZE(cam_sizes) ? cam_sizes[s->sizesel][1] : 0;
    default:          return 0;
    }
}

static void cam_bar0_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    BstCameraState *s = opaque;
    uint32_t v = (uint32_t)val;

    switch (addr & ~3) {
    case REG_CTRL:
        cam_write_ctrl(s, v);
        break;
    case REG_STATUS:
        s->status = v;
        cam_update_irq(s);
        break;
    case REG_WIDTH:
        s->w = v;
        break;
    case REG_HEIGHT:
        s->h = v;
        break;
    case REG_QUEUE:
        cam_write_queue(s, v);
        break;
    case REG_MIRROR:
        if ((v != 0) != (s->mirror != 0)) {
            fprintf(stderr, "[bstcamera] mirror %s\n", v ? "on" : "off");
        }
        s->mirror = v != 0;
        break;
    case REG_SIZESEL:
        s->sizesel = v;
        break;
    default:
        break;
    }
}

static const MemoryRegionOps cam_bar0_ops = {
    .read = cam_bar0_read,
    .write = cam_bar0_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .impl.min_access_size = 4,
    .impl.max_access_size = 4,
};

/* ------------------------------------------------------------- channel input */

static void cam_line(BstCameraState *s, const char *l)
{
    unsigned k, w, h;

    if (l[0] == 'f' && sscanf(l + 1, "%u %u %u", &k, &w, &h) == 3) {
        if (k < 2) {
            if (w <= BSTCAM_MAX_W && h <= BSTCAM_MAX_H) {
                cam_host_frame(s, k, w, h);
            }
            cam_send(s, "a %u", k);         /* the front-end may reuse half k */
        }
    } else if (l[0] == 'e' && l[1] == ' ') {
        fprintf(stderr, "[bstcamera] front-end: %.100s\n", l + 2);
    }
}

static int cam_can_read(void *opaque)
{
    return 1024;
}

static void cam_read(void *opaque, const uint8_t *buf, int size)
{
    BstCameraState *s = opaque;

    for (int i = 0; i < size; i++) {
        char c = (char)buf[i];
        if (c == '\n') {
            s->line[s->linelen] = 0;
            if (!s->line_drop) {
                cam_line(s, s->line);
            }
            s->linelen = 0;
            s->line_drop = false;
        } else if (c != '\r') {
            if (s->linelen < sizeof(s->line) - 1) {
                s->line[s->linelen++] = c;
            } else {
                s->line_drop = true;        /* overlong: ignore the whole line */
            }
        }
    }
}

static void cam_event(void *opaque, QEMUChrEvent ev)
{
    BstCameraState *s = opaque;

    if (ev == CHR_EVENT_OPENED) {
        s->fe_open = true;
        s->linelen = 0;
        s->line_drop = false;
        fprintf(stderr, "[bstcamera] front-end connected\n");
        cam_send(s, "hello 1");
        if (s->host_started) {              /* it missed the start while away */
            cam_send(s, "start %u %u", s->sw, s->sh);
        }
    } else if (ev == CHR_EVENT_CLOSED) {
        s->fe_open = false;
        fprintf(stderr, "[bstcamera] front-end disconnected\n");
    }
}

/* ------------------------------------------------------------ frame mapping */

static void G_GNUC_UNUSED cam_exit_notify(Notifier *n, void *data)
{
    BstCameraState *s = container_of(n, BstCameraState, exit_notifier);

    if (s->shm_path) {
        unlink(s->shm_path);
    }
}

static bool cam_map_shm(BstCameraState *s)
{
#ifdef _WIN32
    HANDLE h = CreateFileMappingA(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE, 0,
                                  BSTCAM_SHM_SIZE, s->shm_name);
    if (!h) {
        fprintf(stderr, "[bstcamera] CreateFileMapping(%s) failed: %lu\n", s->shm_name,
                GetLastError());
        return false;
    }
    /* an existing mapping smaller than this fails here */
    s->shm = MapViewOfFile(h, FILE_MAP_READ, 0, 0, BSTCAM_SHM_SIZE);
    if (!s->shm) {
        fprintf(stderr, "[bstcamera] MapViewOfFile(%s) failed: %lu\n", s->shm_name,
                GetLastError());
        CloseHandle(h);
        return false;
    }
    /* the handle stays open for QEMU's lifetime: it keeps the mapping alive */
    return true;
#else
    struct stat st;
    void *p;
    int fd;

    if (lstat(s->shm_name, &st) == 0) {     /* left by a QEMU that was killed */
        if (!S_ISREG(st.st_mode) || st.st_uid != getuid()) {
            fprintf(stderr, "[bstcamera] %s exists and is not ours: no host frames\n",
                    s->shm_name);
            return false;
        }
        unlink(s->shm_name);
    }
    fd = open(s->shm_name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        fprintf(stderr, "[bstcamera] cannot create %s: %s\n", s->shm_name, strerror(errno));
        return false;
    }
    if (ftruncate(fd, BSTCAM_SHM_SIZE) != 0) {
        fprintf(stderr, "[bstcamera] ftruncate %s: %s\n", s->shm_name, strerror(errno));
        close(fd);
        unlink(s->shm_name);
        return false;
    }
    p = mmap(NULL, BSTCAM_SHM_SIZE, PROT_READ, MAP_SHARED, fd, 0);
    close(fd);
    if (p == MAP_FAILED) {
        fprintf(stderr, "[bstcamera] mmap %s: %s\n", s->shm_name, strerror(errno));
        unlink(s->shm_name);
        return false;
    }
    s->shm = p;
    s->shm_path = g_strdup(s->shm_name);
    s->exit_notifier.notify = cam_exit_notify;
    qemu_add_exit_notifier(&s->exit_notifier);
    return true;
#endif
}

/* ------------------------------------------------------------- properties */

static bool cam_get_camera(Object *obj, Error **errp)
{
    return BST_CAMERA(obj)->camera;
}

static void cam_set_camera(Object *obj, bool val, Error **errp)
{
    BstCameraState *s = BST_CAMERA(obj);

    if (s->camera != val) {
        s->camera = val;
        fprintf(stderr, "[bstcamera] camera %s\n", val ? "enabled" : "disabled");
        if (val && s->streaming) {
            s->sessions++;                  /* the host camera opens for this stream now */
        }
        cam_host_update(s);
    }
}

static bool cam_get_streaming(Object *obj, Error **errp)
{
    BstCameraState *s = BST_CAMERA(obj);
    return s->streaming && s->camera;
}

static void cam_get_u32(Object *obj, Visitor *v, const char *name, void *opaque,
                        Error **errp)
{
    uint32_t val = *(uint32_t *)((uint8_t *)obj + (uintptr_t)opaque);
    visit_type_uint32(v, name, &val, errp);
}

/* ------------------------------------------------------------------ device */

static void cam_reset(DeviceState *dev)
{
    BstCameraState *s = BST_CAMERA(dev);

    cam_stream_stop(s);
    s->ctrl = s->status = 0;
    s->w = s->h = s->mirror = s->sizesel = 0;
    if (s->flags) {
        memset(s->flags, 0, CAM_BAR1_SIZE);
    }
    pci_set_irq(PCI_DEVICE(s), 0);
}

static void cam_realize(PCIDevice *pdev, Error **errp)
{
    BstCameraState *s = BST_CAMERA(pdev);
    static unsigned instance;
    char name[48];

    pci_config_set_interrupt_pin(pdev->config, 1);

    memory_region_init_io(&s->bar0, OBJECT(s), &cam_bar0_ops, s, "bstcamera-regs",
                          CAM_BAR0_SIZE);
    pci_register_bar(pdev, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);

    snprintf(name, sizeof(name), "bstcamera-flags-%u", instance);
    if (!memory_region_init_ram(&s->bar1, OBJECT(s), name, CAM_BAR1_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar1);
    s->flags = memory_region_get_ram_ptr(&s->bar1);
    memset(s->flags, 0, CAM_BAR1_SIZE);

    /* 64-bit prefetchable: above 4 GiB, outside the 32-bit hole SeaBIOS' MTRR makes
     * uncachable, so the HAL's reads of whole frames are not uncached (NOTES 10n) */
    snprintf(name, sizeof(name), "bstcamera-frames-%u", instance++);
    if (!memory_region_init_ram(&s->bar2, OBJECT(s), name, BSTCAM_BAR2_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 2, s->bar2_64 ?
                     PCI_BASE_ADDRESS_SPACE_MEMORY | PCI_BASE_ADDRESS_MEM_TYPE_64 |
                     PCI_BASE_ADDRESS_MEM_PREFETCH : PCI_BASE_ADDRESS_SPACE_MEMORY,
                     &s->bar2);
    s->frames = memory_region_get_ram_ptr(&s->bar2);
    memset(s->frames, 0, BSTCAM_BAR2_SIZE);

    s->black_timer = timer_new_ns(QEMU_CLOCK_REALTIME, cam_black_tick, s);

    if (s->shm_name && *s->shm_name) {
        cam_map_shm(s);
    }
    if (qemu_chr_fe_backend_connected(&s->chr)) {
        qemu_chr_fe_set_handlers(&s->chr, cam_can_read, cam_read, cam_event, NULL, s,
                                 NULL, true);
    }
    fprintf(stderr, "[bstcamera] realized (camera %s, front-end channel %s, frames %s)\n",
            s->camera ? "on" : "off",
            qemu_chr_fe_backend_connected(&s->chr) ? "yes" : "no",
            s->shm ? "mapped" : "none");
}

static const Property cam_props[] = {
    DEFINE_PROP_CHR("chardev", BstCameraState, chr),
    DEFINE_PROP_STRING("shm", BstCameraState, shm_name),
    DEFINE_PROP_BOOL("bar2-64", BstCameraState, bar2_64, true),
};

static void cam_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = cam_realize;
    device_class_set_legacy_reset(dc, cam_reset);
    object_class_property_add_bool(klass, "camera", cam_get_camera, cam_set_camera);
    object_class_property_add_bool(klass, "streaming", cam_get_streaming, NULL);
    object_class_property_add(klass, "stream-sessions", "uint32", cam_get_u32, NULL, NULL,
                              (void *)offsetof(BstCameraState, sessions));
    object_class_property_add(klass, "host-frames", "uint32", cam_get_u32, NULL, NULL,
                              (void *)offsetof(BstCameraState, frames_host));
    object_class_property_add(klass, "black-frames", "uint32", cam_get_u32, NULL, NULL,
                              (void *)offsetof(BstCameraState, frames_black));
    k->vendor_id = 0x1002;
    k->device_id = 0xb574;
    k->revision = 0;
    k->class_id = 0x0000;
    dc->desc = "BlueStacks bstcamera PCI camera";
    device_class_set_props(dc, cam_props);
    set_bit(DEVICE_CATEGORY_MISC, dc->categories);
}

static const TypeInfo cam_types[] = {
    {
        .name          = TYPE_BST_CAMERA,
        .parent        = TYPE_PCI_DEVICE,
        .instance_size = sizeof(BstCameraState),
        .class_init    = cam_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_CONVENTIONAL_PCI_DEVICE },
            { },
        },
    },
};

DEFINE_TYPES(cam_types)
