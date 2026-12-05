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
 *     QEMU -> front-end   hello 1 [<mapping name>] | start <w> <h> | stop | a <k> (half k
 *                         consumed) | blocked
 *     front-end -> QEMU   f <k> <w> <h>   (BGRA w*h, stride 4w, in half k) | e <text>
 *     With `tokenfile`, the front-end's first line must be `auth <token>` and nothing
 *     else flows until it is (ost_chan_auth.h, NOTES 10af.4).
 * The wanted state (start w h / stop) is sent coalesced (20 ms), again whenever the socket
 * was full, every 2 s while connected, and at once when a frame arrives that is not wanted,
 * so a lost line never leaves the webcam on.
 * With `camera` off the front-end is never asked to open the host camera; STREAMON still
 * succeeds and the guest gets black frames (refusing it wedges the camera3 HAL until its
 * provider restarts, see cam_write_ctrl), and the front-end gets "blocked" to tell the user.
 * While streaming without host frames (front-end away, camera opening or failed, setting
 * switched off mid-stream) the guest gets black frames at 10 fps so apps do not hang.
 *
 * Everything the guest writes (sizes, slots) is validated; the guest panics only on V4L2
 * ioctls the shipped HALs never issue (read, poll, S_STD, inputs, QUERYCTRL, G_CTRL),
 * nothing the host can cause. Not hot-pluggable (a guest-side ACPI eject is ignored),
 * not migratable, quiet while the VM is stopped, log lines rate-limited.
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
#include "system/runstate.h"
#include "migration/vmstate.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "chardev/char-fe.h"
#include "qom/object.h"
#include "system/memory.h"

#ifdef _WIN32
#include <sddl.h>
#else
#include <sys/mman.h>
#endif

#include "bst_camera_conv.h"
#include "ost_chan_auth.h"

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

#define MS              (1000 * 1000LL)
#define BLACK_PERIOD_NS (100 * MS)              /* synthetic frames: 10 fps */
#define BLACK_AFTER_NS  (500 * MS)              /* ... when no host frame came this long */
#define BLACK_STALL_NS  (3000 * MS)             /* ... or, after host frames, a stall: a slow
                                                   camera (dim light) never flickers black */
#define SYNC_DELAY_NS   (20 * MS)               /* start/stop coalescing */
#define SYNC_PERIOD_NS  (2000 * MS)             /* resend the wanted state while connected */
#define BLOCKED_GAP_NS  (5000 * MS)             /* "blocked" at most this often */
#define LOG_WINDOW_NS   (10000 * MS)            /* log lines: LOG_BURST per window */
#define LOG_BURST       40

static const uint16_t cam_sizes[][2] = { {1280, 720}, {640, 480}, {320, 240} };

enum { SENT_UNKNOWN, SENT_STOP, SENT_START };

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
    bool host_started;          /* the host camera is wanted (the state the front-end gets) */
    uint32_t sessions;          /* streams that asked for the host camera */
    uint32_t frames_host, frames_black;
    int64_t last_host_ns;
    bool host_seen;             /* a host frame arrived since the host camera was started */
    QEMUTimer *black_timer;

    /* front-end state sync (a dropped line must not leave the webcam on) */
    QEMUTimer *sync_timer;
    int sent;                   /* SENT_* the front-end was last told completely */
    uint32_t sent_w, sent_h;
    int64_t sent_ns;
    guint watch;                /* G_IO_OUT watch while the socket was full */
    int64_t blocked_ns;

    /* log rate limit */
    int64_t log_t0;
    unsigned log_n, log_dropped;

    CharFrontend chr;
    bool fe_open;               /* connected AND authenticated */
    bool fe_conn;               /* connected, waiting for "auth <token>" (NOTES 10af.4) */
    char *tokenfile;
    char *token;                /* NULL: no tokenfile, the channel is open to all */
    QEMUTimer *auth_timer;
    char line[128];
    unsigned linelen;
    bool line_drop;
    bool partial;               /* the last write stopped mid-line: start the next with \n */

    char *shm_name;
    const uint8_t *shm;         /* read-only view of the front-end's frames */
#ifdef _WIN32
    HANDLE shm_handle;
#endif
    char *shm_path;             /* POSIX: file to unlink at exit */
    int shm_fd;                 /* POSIX: open while shm_path is set (size checks) */
    bool shm_bad;               /* POSIX: the file shrank: no more host frames */
    Notifier exit_notifier;
    bool exit_notifier_added;
};

/* ------------------------------------------------------------------- logging */

static void cam_log(BstCameraState *s, const char *fmt, ...) G_GNUC_PRINTF(2, 3);

/* At most LOG_BURST lines per 10 s: a guest toggling CTRL/MIRROR in a loop (or a chatty
 * front-end) must not flood the qemu log. */
static void cam_log(BstCameraState *s, const char *fmt, ...)
{
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    va_list ap;

    if (now - s->log_t0 >= LOG_WINDOW_NS) {
        if (s->log_dropped) {
            fprintf(stderr, "[bstcamera] (%u log lines suppressed)\n", s->log_dropped);
        }
        s->log_t0 = now;
        s->log_n = s->log_dropped = 0;
    }
    if (s->log_n >= LOG_BURST) {
        s->log_dropped++;
        return;
    }
    s->log_n++;
    fputs("[bstcamera] ", stderr);
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

/* ------------------------------------------------------------- front-end channel */

static void cam_sync(BstCameraState *s, bool force);

static gboolean cam_writable(void *do_not_use, GIOCondition cond, void *opaque)
{
    BstCameraState *s = opaque;

    s->watch = 0;
    cam_sync(s, true);
    return G_SOURCE_REMOVE;
}

/* One whole line, or false (socket full or closed: the caller resyncs). */
static bool cam_send(BstCameraState *s, const char *fmt, ...) G_GNUC_PRINTF(2, 3);

static bool cam_send(BstCameraState *s, const char *fmt, ...)
{
    char buf[320];              /* hello carries the mapping name (an instance name inside) */
    va_list ap;
    int n;

    if (!s->fe_open) {
        return false;
    }
    va_start(ap, fmt);
    n = vsnprintf(buf, sizeof(buf) - 1, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return false;
    }
    n = MIN(n, (int)sizeof(buf) - 2);
    buf[n++] = '\n';
    if (s->partial) {
        /* the previous line was cut: end it first so the fragment can't eat this one */
        if (qemu_chr_fe_write(&s->chr, (const uint8_t *)"\n", 1) == 1) {
            s->partial = false;
        }
    }
    if (!s->partial) {
        /* non-blocking; a partial line is ended by the next send */
        int w = qemu_chr_fe_write(&s->chr, (const uint8_t *)buf, n);
        if (w == n) {
            return true;
        }
        s->partial = w > 0;
    }
    if (!s->watch) {
        s->watch = qemu_chr_fe_add_watch(&s->chr, G_IO_OUT | G_IO_HUP, cam_writable, s);
    }
    return false;
}

/* Tell the front-end the wanted state if it may not know it (force: also when it should). */
static void cam_sync(BstCameraState *s, bool force)
{
    int want = s->host_started ? SENT_START : SENT_STOP;
    bool ok;

    if (!s->fe_open) {
        return;
    }
    if (!force && s->sent == want &&
        (want == SENT_STOP || (s->sent_w == s->sw && s->sent_h == s->sh))) {
        return;
    }
    ok = want == SENT_START ? cam_send(s, "start %u %u", s->sw, s->sh)
                            : cam_send(s, "stop");
    s->sent = ok ? want : SENT_UNKNOWN;
    s->sent_w = s->sw;
    s->sent_h = s->sh;
    s->sent_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
}

static void cam_sync_soon(BstCameraState *s)
{
    int64_t at = qemu_clock_get_ns(QEMU_CLOCK_REALTIME) + SYNC_DELAY_NS;

    if (!timer_pending(s->sync_timer) || timer_expire_time_ns(s->sync_timer) > at) {
        timer_mod(s->sync_timer, at);
    }
}

static void cam_sync_tick(void *opaque)
{
    BstCameraState *s = opaque;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);

    /* (tick and send times are both ~SYNC_PERIOD_NS apart: allow timer jitter) */
    cam_sync(s, now - s->sent_ns >= SYNC_PERIOD_NS - 200 * MS);
    if (s->fe_open) {
        timer_mod(s->sync_timer, now + SYNC_PERIOD_NS);
    }
}

/* The host camera is wanted while the guest streams and the setting allows it. */
static void cam_host_update(BstCameraState *s)
{
    bool want = s->streaming && s->camera;

    if (want && !s->host_started) {
        s->host_started = true;
        s->host_seen = false;
        s->last_host_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        cam_log(s, "host camera requested %ux%u (front-end %s)", s->sw, s->sh,
                s->fe_open ? "connected" : "not connected");
    } else if (!want && s->host_started) {
        s->host_started = false;
        cam_log(s, "host camera released");
    } else {
        return;
    }
    cam_sync_soon(s);       /* coalesced: a burst of toggles sends only the final state */
}

/* ------------------------------------------------------------------ frames */

static void cam_update_irq(BstCameraState *s)
{
    pci_set_irq(PCI_DEVICE(s), (s->ctrl & CTRL_IRQ) && (s->status & 1));
}

/* Oldest queued slot's YUYV buffer, or NULL when the guest has none queued (or the VM is
 * stopped: guest memory and the IRQ line are left alone then). */
static uint8_t *cam_next_slot(BstCameraState *s, unsigned *slot)
{
    if (!s->streaming || !s->nq || !runstate_is_running()) {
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

/* POSIX: reading a page of a MAP_SHARED file beyond its end raises SIGBUS. The file is this
 * user's (0600, O_EXCL) and nothing of ours shrinks it, but anything running as the user could:
 * check the size before each frame (one fstat at <= 30 fps) and stop using it for good. */
static bool cam_shm_intact(BstCameraState *s)
{
#ifndef _WIN32
    struct stat st;

    if (s->shm_bad) {
        return false;
    }
    if (s->shm_path && (fstat(s->shm_fd, &st) != 0 || st.st_size < (off_t)BSTCAM_SHM_SIZE)) {
        s->shm_bad = true;
        cam_log(s, "frame file %s shrank or vanished: no host frames", s->shm_path);
        return false;
    }
#endif
    return true;
}

static void cam_host_frame(BstCameraState *s, unsigned k, uint32_t w, uint32_t h)
{
    unsigned slot;
    uint8_t *dst;

    if (!s->host_started) {
        /* the front-end streams although it should not (it missed a stop): say it again */
        s->sent = SENT_UNKNOWN;
        cam_sync_soon(s);
        return;
    }
    if (!s->shm || !s->streaming || !s->camera || !cam_shm_intact(s)) {
        return;                             /* (a shrunk file: QEMU's black frames) */
    }
    if (w != s->sw || h != s->sh) {         /* from before a size change: drop */
        cam_log(s, "frame %ux%u dropped (stream is %ux%u)", w, h, s->sw, s->sh);
        s->sent = SENT_UNKNOWN;
        cam_sync_soon(s);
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
        cam_log(s, "first host frame %ux%u%s", w, h, s->mirror ? " (mirrored)" : "");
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
                cam_log(s, "no host frames: black frames");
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
    int64_t now;

    if (want && !was) {
        /* Decided here: the guest reads CTRL back right after this write. A refusal is
         * only for sizes the driver never produces: the shipped camera3 HAL does not
         * recover from a failed STREAMON (its thread exits with /dev/video0 still open,
         * every later open fails "Only one IO user allowed" until the provider restarts).
         * So with the camera off the stream is accepted and gets black frames. */
        if (!bstcam_size_ok(s->w, s->h)) {
            val &= ~CTRL_STREAM;
            cam_log(s, "streaming refused: bad size %ux%u", s->w, s->h);
        } else {
            now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            s->sw = s->w;
            s->sh = s->h;
            s->nq = 0;
            s->streaming = true;
            if (s->camera) {
                s->sessions++;
            } else if (!s->blocked_ns || now - s->blocked_ns >= BLOCKED_GAP_NS) {
                s->blocked_ns = now;
                cam_send(s, "blocked");     /* the front-end tells the user why it is black */
            }
            cam_log(s, "stream on %ux%u mirror=%u%s", s->sw, s->sh, s->mirror,
                    s->camera ? "" : " (camera off: black frames)");
            cam_host_update(s);
            timer_mod(s->black_timer, now + BLACK_PERIOD_NS);
        }
    } else if (!want && was) {
        cam_log(s, "stream off (%u host / %u black frames so far)", s->frames_host,
                s->frames_black);
        cam_stream_stop(s);
    }
    s->ctrl = val;
    cam_update_irq(s);
}

static void cam_write_queue(BstCameraState *s, uint32_t slot)
{
    if (!s->streaming || slot > 1 || s->nq >= 2 || (s->nq == 1 && s->fifo[0] == slot)) {
        cam_log(s, "invalid capture buffer slot %u (streaming=%d, queued=%u)", slot,
                s->streaming, s->nq);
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
            cam_log(s, "mirror %s", v ? "on" : "off");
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

/* Unsigned decimal field: digits only, below `max`; advances *p past one space. */
static bool cam_field(const char **p, unsigned long max, unsigned *out)
{
    const char *q = *p;
    char *end;
    unsigned long v;

    if (!g_ascii_isdigit(*q)) {
        return false;
    }
    errno = 0;
    v = strtoul(q, &end, 10);
    if (errno || v > max || end - q > 6) {
        return false;
    }
    *out = (unsigned)v;
    *p = *end == ' ' ? end + 1 : end;
    return true;
}

static void cam_line(BstCameraState *s, const char *l)
{
    unsigned k, w, h;
    const char *p = l + 2;
    char text[104];
    size_t i;

    if (l[0] == 'f' && l[1] == ' ') {
        if (cam_field(&p, 1, &k) && cam_field(&p, BSTCAM_MAX_W, &w) &&
            cam_field(&p, BSTCAM_MAX_H, &h) && *p == 0) {
            cam_host_frame(s, k, w, h);
            cam_send(s, "a %u", k);         /* the front-end may reuse half k */
        }
    } else if (l[0] == 'e' && l[1] == ' ') {
        for (i = 0; l[2 + i] && i < sizeof(text) - 1; i++) {   /* printable ASCII only */
            unsigned char c = l[2 + i];
            text[i] = c >= 0x20 && c < 0x7f ? c : '?';
        }
        text[i] = 0;
        cam_log(s, "front-end: %s", text);
    }
}

static int cam_can_read(void *opaque)
{
    return 1024;
}

static void cam_opened(BstCameraState *s);

static void cam_auth_reject(BstCameraState *s, const char *why)
{
    s->fe_conn = false;
    cam_log(s, "front-end connection refused: %s", why);
    timer_mod(s->auth_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME));
}

static void cam_auth_expire(void *opaque)
{
    BstCameraState *s = opaque;

    if (s->fe_open) {
        return;
    }
    if (s->fe_conn) {
        s->fe_conn = false;
        cam_log(s, "front-end connection refused: no auth within %d ms", OST_AUTH_TIMEOUT_MS);
    }
    qemu_chr_fe_disconnect(&s->chr);
}

static void cam_read(void *opaque, const uint8_t *buf, int size)
{
    BstCameraState *s = opaque;

    for (int i = 0; i < size; i++) {
        char c = (char)buf[i];
        if (!s->fe_open) {                  /* the first line must be "auth <token>" */
            if (!s->fe_conn) {
                return;
            }
            if (c == '\n') {
                s->line[s->linelen] = 0;
                if (ost_auth_check(s->token, s->line)) {
                    timer_del(s->auth_timer);
                    s->linelen = 0;
                    cam_opened(s);
                } else {
                    cam_auth_reject(s, "wrong first line");
                    return;
                }
            } else if (c != '\r') {
                if (!ost_auth_byte_ok((unsigned char)c)) {
                    cam_auth_reject(s, "control character in the first line");
                    return;
                }
                if (s->linelen >= sizeof(s->line) - 1) {
                    cam_auth_reject(s, "overlong first line");
                    return;
                }
                s->line[s->linelen++] = c;
            }
            continue;
        }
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
        s->linelen = 0;
        s->line_drop = false;
        if (s->token) {                     /* nothing in or out until it authenticates */
            s->fe_open = false;
            s->fe_conn = true;
            timer_mod(s->auth_timer,
                      qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + OST_AUTH_TIMEOUT_MS);
            return;
        }
        cam_opened(s);
    } else if (ev == CHR_EVENT_CLOSED) {
        s->fe_conn = false;
        timer_del(s->auth_timer);
        if (!s->fe_open) {
            return;                         /* never authenticated */
        }
        s->fe_open = false;
        s->sent = SENT_UNKNOWN;
        if (s->watch) {
            g_source_remove(s->watch);
            s->watch = 0;
        }
        cam_log(s, "front-end disconnected");
    }
}

static void cam_opened(BstCameraState *s)
{
    s->fe_open = true;
    s->fe_conn = false;
    s->linelen = 0;
    s->line_drop = false;
    s->sent = SENT_UNKNOWN;
    cam_log(s, "front-end connected%s", s->token ? " (authenticated)" : "");
    s->partial = false;
    /* the mapping's name is per launch (a nonce in it): the front-end opens what is
     * announced here, never a stale view of the previous QEMU's mapping */
    if (s->shm && s->shm_name) {
        cam_send(s, "hello 1 %s", s->shm_name);
    } else {
        cam_send(s, "hello 1");
    }
    cam_sync(s, true);                  /* start (it missed it while away) or stop */
    timer_mod(s->sync_timer, qemu_clock_get_ns(QEMU_CLOCK_REALTIME) + SYNC_PERIOD_NS);
}

/* ------------------------------------------------------------ frame mapping */

#ifndef _WIN32
static void cam_exit_notify(Notifier *n, void *data)
{
    BstCameraState *s = container_of(n, BstCameraState, exit_notifier);

    if (s->shm_path) {
        unlink(s->shm_path);
    }
}
#endif

#ifdef _WIN32
/* Owner-only DACL (this user + SYSTEM) and a medium mandatory label with no-read-up and
 * no-write-up: a low-integrity process of the same user can neither read nor write frames. */
static bool cam_win_sa(SECURITY_ATTRIBUTES *sa)
{
    HANDLE tok = NULL;
    union { TOKEN_USER tu; char buf[256]; } u;
    DWORD len = 0;
    char *sid = NULL;
    char sddl[256];
    PSECURITY_DESCRIPTOR sd = NULL;
    bool ok = false;

    if (OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &tok) &&
        GetTokenInformation(tok, TokenUser, &u, sizeof(u), &len) &&
        ConvertSidToStringSidA(u.tu.User.Sid, &sid)) {
        snprintf(sddl, sizeof(sddl), "D:P(A;;GA;;;%s)(A;;GA;;;SY)S:(ML;;NWNR;;;ME)", sid);
        ok = ConvertStringSecurityDescriptorToSecurityDescriptorA(sddl, SDDL_REVISION_1,
                                                                   &sd, NULL);
    }
    if (sid) {
        LocalFree(sid);
    }
    if (tok) {
        CloseHandle(tok);
    }
    sa->nLength = sizeof(*sa);
    sa->lpSecurityDescriptor = ok ? sd : NULL;
    sa->bInheritHandle = FALSE;
    return ok;
}
#endif

static bool cam_map_shm(BstCameraState *s)
{
#ifdef _WIN32
    SECURITY_ATTRIBUTES sa;
    HANDLE h;

    if (!cam_win_sa(&sa)) {
        cam_log(s, "no security descriptor for the frame mapping (%lu): no host frames",
                GetLastError());
        return false;
    }
    h = CreateFileMappingA(INVALID_HANDLE_VALUE, &sa, PAGE_READWRITE, 0, BSTCAM_SHM_SIZE,
                           s->shm_name);
    LocalFree(sa.lpSecurityDescriptor);
    if (!h) {
        cam_log(s, "CreateFileMapping(%s) failed: %lu", s->shm_name, GetLastError());
        return false;
    }
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        /* someone else made it (with their own security): not ours to use */
        cam_log(s, "frame mapping %s already exists: no host frames", s->shm_name);
        CloseHandle(h);
        return false;
    }
    s->shm = MapViewOfFile(h, FILE_MAP_READ, 0, 0, BSTCAM_SHM_SIZE);
    if (!s->shm) {
        cam_log(s, "MapViewOfFile(%s) failed: %lu", s->shm_name, GetLastError());
        CloseHandle(h);
        return false;
    }
    s->shm_handle = h;
    return true;
#else
    struct stat st;
    void *p;
    int fd;

    if (lstat(s->shm_name, &st) == 0) {     /* left by a QEMU that was killed */
        if (!S_ISREG(st.st_mode) || st.st_uid != getuid()) {
            cam_log(s, "%s exists and is not ours: no host frames", s->shm_name);
            return false;
        }
        unlink(s->shm_name);
    }
    fd = open(s->shm_name, O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0) {
        cam_log(s, "cannot create %s: %s", s->shm_name, strerror(errno));
        return false;
    }
    /* every page reserved now, not a sparse ftruncate: on a full or over-quota tmpfs (Fedora
     * mounts /dev/shm with usrquota) touching a hole of a shared mapping is SIGBUS for
     * whoever touches it; here it is an error with no host frames instead */
    errno = posix_fallocate(fd, 0, BSTCAM_SHM_SIZE);
    if (errno != 0 || fstat(fd, &st) != 0 || !S_ISREG(st.st_mode)
        || st.st_size != (off_t)BSTCAM_SHM_SIZE) {
        cam_log(s, "cannot allocate %s (%u bytes): %s: no host frames", s->shm_name,
                (unsigned)BSTCAM_SHM_SIZE, errno ? strerror(errno) : "wrong size");
        close(fd);
        unlink(s->shm_name);
        return false;
    }
    p = mmap(NULL, BSTCAM_SHM_SIZE, PROT_READ, MAP_SHARED, fd, 0);
    if (p == MAP_FAILED) {
        cam_log(s, "mmap %s: %s", s->shm_name, strerror(errno));
        close(fd);
        unlink(s->shm_name);
        return false;
    }
    s->shm = p;
    s->shm_fd = fd;
    s->shm_bad = false;
    s->shm_path = g_strdup(s->shm_name);
    s->exit_notifier.notify = cam_exit_notify;
    qemu_add_exit_notifier(&s->exit_notifier);
    s->exit_notifier_added = true;
    return true;
#endif
}

static void cam_unmap_shm(BstCameraState *s)
{
#ifdef _WIN32
    if (s->shm) {
        UnmapViewOfFile(s->shm);
    }
    if (s->shm_handle) {
        CloseHandle(s->shm_handle);
        s->shm_handle = NULL;
    }
#else
    if (s->shm) {
        munmap((void *)s->shm, BSTCAM_SHM_SIZE);
    }
#endif
    s->shm = NULL;
    if (s->exit_notifier_added) {
        qemu_remove_exit_notifier(&s->exit_notifier);
        s->exit_notifier_added = false;
    }
    if (s->shm_path) {
        unlink(s->shm_path);
        close(s->shm_fd);
        g_free(s->shm_path);
        s->shm_path = NULL;
    }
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
        cam_log(s, "camera %s", val ? "enabled" : "disabled");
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
    s->sync_timer = timer_new_ns(QEMU_CLOCK_REALTIME, cam_sync_tick, s);
    s->auth_timer = timer_new_ms(QEMU_CLOCK_REALTIME, cam_auth_expire, s);
    if (s->tokenfile && *s->tokenfile) {
        s->token = ost_auth_load(s->tokenfile, "bstcamera", errp);
        if (!s->token) {
            return;
        }
    }

    if (s->shm_name && *s->shm_name) {
        cam_map_shm(s);
    }
    if (qemu_chr_fe_backend_connected(&s->chr)) {
        qemu_chr_fe_set_handlers(&s->chr, cam_can_read, cam_read, cam_event, NULL, s,
                                 NULL, true);
    }
    cam_log(s, "realized (camera %s, front-end channel %s, frames %s)",
            s->camera ? "on" : "off", qemu_chr_fe_backend_connected(&s->chr) ? "yes" : "no",
            s->shm ? "mapped" : "none");
}

/* Only reached if the device is ever removed (it is not hot-pluggable): nothing may run
 * on freed state afterwards. */
static void cam_exit(PCIDevice *pdev)
{
    BstCameraState *s = BST_CAMERA(pdev);

    if (s->watch) {
        g_source_remove(s->watch);
        s->watch = 0;
    }
    qemu_chr_fe_deinit(&s->chr, false);
    if (s->black_timer) {
        timer_free(s->black_timer);
        s->black_timer = NULL;
    }
    if (s->sync_timer) {
        timer_free(s->sync_timer);
        s->sync_timer = NULL;
    }
    if (s->auth_timer) {
        timer_free(s->auth_timer);
        s->auth_timer = NULL;
    }
    cam_unmap_shm(s);
}

static const VMStateDescription vmstate_bst_camera = {
    .name = TYPE_BST_CAMERA,
    .unmigratable = 1,          /* host camera state and a shared mapping: no migration */
};

static const Property cam_props[] = {
    DEFINE_PROP_CHR("chardev", BstCameraState, chr),
    DEFINE_PROP_STRING("shm", BstCameraState, shm_name),
    DEFINE_PROP_STRING("tokenfile", BstCameraState, tokenfile),
    DEFINE_PROP_BOOL("bar2-64", BstCameraState, bar2_64, true),
};

static void cam_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = cam_realize;
    k->exit = cam_exit;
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
    dc->hotpluggable = false;   /* a guest ACPI eject (port 0xae08) must not free it */
    dc->vmsd = &vmstate_bst_camera;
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
