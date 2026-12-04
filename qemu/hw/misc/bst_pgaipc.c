/*
 * BlueStacks "bstpgaipc" virtual PCI device - HST (Hyper-Stream Transport) host
 * side.
 *
 * pci 1AF4:10F0, three regions (matches bstpgaipc.ko probe):
 *   BAR0 (MMIO, 0x1000)
 *     +0x00  WO  doorbell: executes the mailbox command of cid    (guest writes cid)
 *     +0x08  WO  IRQ ack (guest writes the served cid back)
 *   BAR1 (host RAM, 32 MiB)
 *     control/mailbox area: 16-byte record per cid at cid*0x10
 *       +0x00 u32 cmd   (guest)
 *       +0x04 u32 ret   (payload len in from the guest ioctl; result copy-back)
 *       +0x08 u32 status(!=0 -> driver's hypercall() fails immediately)
 *       +0x0c u32 pad
 *     +0x870 u32 served-cid report (device writes, guest ISR clears)
 *     small slots: cid 0x00..0x7e  -> guest window at BAR1 + cid*0x40000 (256 KiB)
 *   BAR2 (host RAM, 32 MiB)
 *     big slots: cid 0x7f..0x86 -> (cid-0x7f)*0x400000 (4 MiB each)
 *
 * Decoded protocol (see REA_HST_PROTOCOL.md / tools/hst_dis.py session notes):
 *   cmd 1 = connect   (connect ioctl 0x7001; no wait in caller apart from IRQ)
 *   cmd 2 = disconnect/fail fast (also .release; no wait)
 *   cmd 3 = read      (ioctl 0x40087003; host fills slot window[0..n), mbox ret=n)
 *   cmd 4 = write     (ioctl 0x40087004; payload already in window[0..len))
 *   cmd 6 = hypercall (ioctl 0x7006, hpp "data io hypercall": fire & forget,
 *                      driver checks status==0 right after the doorbell)
 *   cmd 7 = hpp direct write variant (not used in the non-hpp boot path)
 *
 * The mailbox is answered synchronously inside the BAR0 write, exactly like the
 * HstHost mmap'd control record execution on the real device (guest reads its
 * results straight after the doorbell).  The streamed payload lives in the
 * cid's slot window.
 *
 * Emulation policy (v1, capture build):
 *   - every doorbell is logged with cid/cmd/len (throttled);
 *   - the first payloads of each cid are hex-dumped to qemu stderr
 *     (they hold the 256-byte process-name handshake frame);
 *   - connect/log/disconnect are acknowledged faithfully;
 *   - write: payload captured, ret echoes len;
 *   - read: reply zero-filled n=want so the client keeps making forward
 *     progress instead of a busy-wait spin (the actual GLES stream renderer is
 *     a separate host-side project - see the "next step" notes);
 *   - clients that are NOT the graphics host stream (bstconf etc.) keep the
 *     old failure reply (ret = -1) so boot scripts keep their previous
 *     behaviour.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/main-loop.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "qom/object.h"
#include "system/memory.h"
#include "gr_render.h"
#include "ui/console.h"
#include "ui/surface.h"
#include "qemu/timer.h"

#define TYPE_BST_PGAIPC "bstpgaipc"
OBJECT_DECLARE_SIMPLE_TYPE(BstPgaipcState, BST_PGAIPC)

#define BST_PGAIPC_BAR0_SIZE   0x1000
#define BST_PGAIPC_BAR1_SIZE   (32 * MiB)
#define BST_PGAIPC_BAR2_SIZE   (32 * MiB)
#define BST_PGAIPC_MAX_CID     0x86

#define PGAIPC_MAILBOX_STRIDE  0x10
#define PGAIPC_SERVED_CID_REG  0x870

/* per-cid slot window sizes */
#define PGAIPC_SMALL_WIN       0x40000
#define PGAIPC_BIG_WIN         0x400000

#define PGAIPC_CMD_CONNECT     1
#define PGAIPC_CMD_DISCONNECT  2
#define PGAIPC_CMD_READ        3
#define PGAIPC_CMD_WRITE       4
#define PGAIPC_CMD_HYPERCALL   6
#define PGAIPC_CMD_HDIRECT     7

/* how many payload hex dumps to emit per cid (no fast-path spam) */
#define PGA_DUMP_MAX           6
#define PGA_DUMP_BYTES         64

/* gr-render cids own their mbox ret/status + IRQ via the worker MIME */
#define GR_MAX_CID_BR          0x87

/* markers which identify the graphics host-stream client in the 256-byte
 * process-name handshake frame */
static const char *gfx_markers[] = {
    "surfaceflinger", "zygote", "app_process", "bootanim",
    "hwcomposer", "gralloc", "renderControl", "egl",
};

struct pgacid_state {
    bool used;          /* connect doorbell seen */
    bool gfx;           /* identified as the graphics host stream */
    bool ident;         /* handshake payload seen */
    unsigned dumps;     /* hex dumps emitted */
    uint32_t wr_first_len;
};

struct BstPgaipcState {
    PCIDevice parent_obj;

    MemoryRegion bar0;
    MemoryRegion bar1;
    MemoryRegion bar2;
    char shm_name[64];
    char mem_name[64];

    uint8_t *shm;   /* BAR1 */
    uint8_t *mem;   /* BAR2 */
    bool irq_asserted;
    /* Phase-65: completions queued while an IRQ is unacked (see pga_complete) */
    uint32_t cq[1024];
    unsigned cq_head, cq_tail, cq_max, cq_drops;

    /* Phase-2 render bridge */
    bool gr;
    bool bar2_64;       /* BAR2 64-bit prefetchable (above 4G); off for non-PAE guests */
    QEMUBH *gr_bh[GR_MAX_CID_BR];
    unsigned gr_complets;
    struct GrBhCtx { BstPgaipcState *dev; uint32_t cid; } grctx[GR_MAX_CID_BR];

    struct pgacid_state cid[BST_PGAIPC_MAX_CID + 1];

    /* Phase-67 live display (renderer frames -> QEMU graphic console) */
    QemuConsole *con;
    QEMUTimer *con_timer;
    unsigned con_seq;
    int con_orient;             /* rotation the console was last drawn with */
};

/* ------------------------------------------------------------------ */
static uint8_t *pga_mbox(BstPgaipcState *s, uint32_t cid)
{
    return s->shm + cid * PGAIPC_MAILBOX_STRIDE;
}

/* Phase-63 (dev/NOTES.md §7): the guest maps channel c's small window at
 * BAR1 + (c+1)*0x40000, not c*0x40000. Slot 0 is the control page
 * (mailboxes at cid*0x10, served-cid at +0x870). Proof (p62B recscan):
 * channel 1's goldfish records ({0x2710,8}, {0x2711,16,4,4}, and
 * {0x2713,20,0x1F03,0x400} after the 0x100-B handshake) all sit in our
 * slot 2. PGA_SLOTSHIFT=1 applies the +1; default 0 = legacy layout. */
static unsigned pga_slotshift(void)
{
    static int cached = -1;
    if (cached < 0) {
        const char *v = getenv("PGA_SLOTSHIFT");
        cached = (v && v[0] == '1') ? 1 : 0;
        fprintf(stderr, "[bstpgaipc] PGA_SLOTSHIFT=%d\n", cached);
    }
    return (unsigned)cached;
}

static uint8_t *pga_window(BstPgaipcState *s, uint32_t cid)
{
    if (cid < 0x7f) {
        return s->shm + (cid + pga_slotshift()) * PGAIPC_SMALL_WIN;
    }
    return s->mem + (cid - 0x7f) * PGAIPC_BIG_WIN;
}

static size_t pga_window_size(uint32_t cid)
{
    return (cid < 0x7f) ? PGAIPC_SMALL_WIN : PGAIPC_BIG_WIN;
}

static void pga_deliver(BstPgaipcState *s, uint32_t cid)
{
    stl_le_p(s->shm + PGAIPC_SERVED_CID_REG, cid);
    s->irq_asserted = true;
    pci_irq_assert(PCI_DEVICE(s));
}

/* Phase-65 (dev/NOTES.md §10): there is ONE served-cid register. Writing it
 * while the previous completion's IRQ is still unacked overwrote that cid,
 * and its waiter slept forever (surfaceflinger stuck in the .ko, then the
 * system_server Watchdog kill). HD-Player's hstRaiseInterruptAcked
 * (0x1402aa750) waits for the ack before reporting the next cid: queue
 * completions and deliver the next one on the guest's BAR0+8 ack.     */
static void pga_complete(BstPgaipcState *s, uint32_t cid)
{
    if (!s->irq_asserted) {
        pga_deliver(s, cid);
        return;
    }
    unsigned depth = s->cq_tail - s->cq_head;
    if (depth >= ARRAY_SIZE(s->cq)) {
        s->cq_drops++;
        fprintf(stderr, "[bstpgaipc] completion queue FULL, cid=%u dropped\n", cid);
        return;
    }
    s->cq[s->cq_tail++ % ARRAY_SIZE(s->cq)] = cid;
    if (depth + 1 > s->cq_max) {
        s->cq_max = depth + 1;
        fprintf(stderr, "[bstpgaipc] completion queue depth %u\n", s->cq_max);
    }
}

static void pga_hexline(const uint8_t *p, unsigned n, uint32_t cid,
                        int wr)
{
    char b[PGA_DUMP_BYTES * 3 + 8];
    char a[PGA_DUMP_BYTES + 1];
    unsigned i;
    size_t o = 0;

    if (n > PGA_DUMP_BYTES) {
        n = PGA_DUMP_BYTES;
    }
    for (i = 0; i < n; i++) {
        o += (size_t)snprintf(b + o, sizeof(b) - o, "%02x ", p[i]);
        a[i] = (p[i] >= 0x20 && p[i] < 0x7f) ? (char)p[i] : '.';
    }
    a[n] = 0;
    fprintf(stderr, "[bstpgaipc] cid=%u %s payload: %s%s raw: %s\n",
            cid, wr ? "write" : "read", a, n < PGA_DUMP_BYTES ? "" : "...",
            b);
}

static bool pga_is_gfx(const uint8_t *p, size_t len)
{
    size_t i, j;
    size_t n = len > PGA_DUMP_BYTES ? PGA_DUMP_BYTES : len;

    for (i = 0; i < n; i++) {
        size_t avail = n - i;
        for (j = 0; j < ARRAY_SIZE(gfx_markers); j++) {
            size_t mk = strlen(gfx_markers[j]);
            if (avail >= mk && p[i + mk] == 0 &&
                memcmp(p + i, gfx_markers[j], mk) == 0) {
                fprintf(stderr, "[bstpgaipc] cid gfx marker '%s' matched\n",
                        gfx_markers[j]);
                return true;
            }
        }
    }
    return false;
}

/* ------------------------------------------------------------------ */
/* Phase-2 render-bridge host callbacks (gr_render -> device)         */

struct GrRenderHostOps;   /* via gr_render.h */

static uint8_t *gr_host_mbox(void *dev, uint32_t cid)
{
    BstPgaipcState *s = dev;
    if (cid > BST_PGAIPC_MAX_CID) return NULL;
    return pga_mbox(s, cid);
}

static void pga_con_tick(void *opaque);          /* Phase-67 live display */
static const GraphicHwOps pga_con_ops;

static uint8_t *gr_host_window(void *dev, uint32_t cid)
{
    BstPgaipcState *s = dev;
    if (cid > BST_PGAIPC_MAX_CID) return NULL;
    return pga_window(s, cid);
}

static size_t gr_host_windowsize(uint32_t cid)
{
    return pga_window_size(cid);
}

/* main-loop BH: served-cid report + INTx assert (async completion)   */
static void gr_bh_complete(void *opaque)
{
    struct GrBhCtx *c = opaque;
    static int verbose = -1;
    pga_complete(c->dev, c->cid);
    if (verbose < 0) {
        const char *v = getenv("GR_VERBOSE");
        verbose = v && v[0] == '1';
    }
    if (verbose) {
        fprintf(stderr, "[bstpgaipc] gr ack cid=%u\n", c->cid);
    }
}

static void gr_host_complete(void *dev, uint32_t cid)
{
    BstPgaipcState *s = dev;
    if (cid > BST_PGAIPC_MAX_CID) return;
    qemu_bh_schedule(s->gr_bh[cid]);
}

static const GrRenderHostOps gr_host_ops = {
    .mbox = gr_host_mbox,
    .window = gr_host_window,
    .windowSize = gr_host_windowsize,
    .complete = gr_host_complete,
};

/* ------------------------------------------------------------------ */
static void pga_doorbell(BstPgaipcState *s, uint32_t cid)
{
    uint8_t *mb;
    uint8_t *win;
    size_t winlen;
    uint32_t cmd, len, ret;

    if (cid > BST_PGAIPC_MAX_CID) {
        return;
    }
    mb = pga_mbox(s, cid);
    win = pga_window(s, cid);
    winlen = pga_window_size(cid);

    cmd = ldl_le_p(mb + 0x00);
    len = ldl_le_p(mb + 0x04);
    ret = len;

    if (s->gr && gr_render_enabled()) {
        switch (cmd) {
        case PGAIPC_CMD_CONNECT:
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=1 connect -> gr bridge\n",
                    cid);
            s->cid[cid].used = true;
            if (gr_render_op_connect(cid)) {
                return;    /* mbox ret/status + IRQ lands from the worker */
            }
            /* fall through to the legacy connect reply on bridge failure */
            stl_le_p(mb + 0x04, 0);
            stl_le_p(mb + 0x08, 0);
            pga_complete(s, cid);
            return;
        case PGAIPC_CMD_DISCONNECT:
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=2 disconnect -> gr bridge\n",
                    cid);
            if (gr_render_op_disconnect(cid)) {
                return;
            }
            s->cid[cid].used = false;
            s->cid[cid].gfx = false;
            s->cid[cid].ident = false;
            s->cid[cid].dumps = 0;
            stl_le_p(mb + 0x04, 0);
            stl_le_p(mb + 0x08, 0);
            pga_complete(s, cid);
            return;
        case PGAIPC_CMD_WRITE:
            if (gr_render_op_request(cid, cmd, len)) {
                return;
            }
            break;         /* legacy write path below */
        case PGAIPC_CMD_READ:
            if (gr_render_op_request(cid, cmd, len)) {
                return;
            }
            break;         /* legacy read path below */
        case PGAIPC_CMD_HYPERCALL:
            /* Phase-73: HPP kick. HD-Player 0x1402ab270 only signals the
             * sock (S_RUN + cond); the .ko does not wait for an IRQ and a
             * spurious one breaks the guest's HPP state machine. */
            stl_le_p(mb + 0x08, 0);
            gr_render_kick(cid);
            return;
        case PGAIPC_CMD_HDIRECT:
            if (gr_render_op_request(cid, cmd, len)) {
                return;
            }
            break;
        default:
            break;
        }
    }

    switch (cmd) {
    case PGAIPC_CMD_CONNECT:
        /* HstHost: create the connection record; result = 0 */
        fprintf(stderr, "[bstpgaipc] cid=%u cmd=1 connect\n", cid);
        s->cid[cid].used = true;
        stl_le_p(mb + 0x04, 0);
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;

    case PGAIPC_CMD_DISCONNECT:
        fprintf(stderr, "[bstpgaipc] cid=%u cmd=2 disconnect\n", cid);
        s->cid[cid].used = false;
        s->cid[cid].gfx = false;
        s->cid[cid].ident = false;
        s->cid[cid].dumps = 0;
        stl_le_p(mb + 0x04, 0);
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;

    case PGAIPC_CMD_WRITE:
        if (!s->cid[cid].ident && len && len <= winlen) {
            s->cid[cid].ident = true;
            s->cid[cid].wr_first_len = len;
            s->cid[cid].gfx = pga_is_gfx(win, len);
            if (s->cid[cid].dumps < PGA_DUMP_MAX) {
                s->cid[cid].dumps++;
                pga_hexline(win, len, cid, 1);
            }
        } else if (s->cid[cid].dumps < PGA_DUMP_MAX) {
            s->cid[cid].dumps++;
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=4 wo len=%u "
                    "(gfx=%d last=%u)\n", cid, len, s->cid[cid].gfx,
                    s->cid[cid].wr_first_len);
        }
        if (!s->cid[cid].gfx) {
            /* keep non-graphics clients (bstconf etc.) on the old
             * failure reply so bstsetconf.sh keeps working */
            stl_le_p(mb + 0x04, 0xffffffffu);
        }
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;

    case PGAIPC_CMD_READ:
        if (!s->cid[cid].gfx) {
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=3 read want=%u "
                    "(not gfx -> failing)\n", cid, len);
            stl_le_p(mb + 0x04, 0xffffffffu);
            stl_le_p(mb + 0x08, 0);
            pga_complete(s, cid);
            return;
        }
        if (s->cid[cid].dumps < PGA_DUMP_MAX) {
            s->cid[cid].dumps++;
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=3 read want=%u -> "
                    "zero-fill reply\n", cid, len);
        }
        if (len && len <= winlen) {
            memset(win, 0, len);
            stl_le_p(mb + 0x04, len);
        } else {
            stl_le_p(mb + 0x04, 0);
        }
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;

    case PGAIPC_CMD_HYPERCALL:
    case PGAIPC_CMD_HDIRECT:
        /* hpp doorbells: fire & forget, driver only checks status==0 */
        if (s->cid[cid].dumps < PGA_DUMP_MAX) {
            s->cid[cid].dumps++;
            fprintf(stderr, "[bstpgaipc] cid=%u cmd=%u hyp len=%u\n", cid,
                    cmd, len);
        }
        stl_le_p(mb + 0x04, cmd == PGAIPC_CMD_HYPERCALL ? 0 : ret);
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;

    default:
        fprintf(stderr, "[bstpgaipc] cid=%u UNKNOWN cmd=%u len=%u\n", cid,
                cmd, len);
        stl_le_p(mb + 0x08, 0);
        pga_complete(s, cid);
        return;
    }
}

static uint64_t bst_pgaipc_bar0_read(void *opaque, hwaddr addr, unsigned size)
{
    return 0;
}

static void bst_pgaipc_bar0_write(void *opaque, hwaddr addr, uint64_t val,
                                  unsigned size)
{
    BstPgaipcState *s = opaque;

    switch (addr) {
    case 0x00:
        pga_doorbell(s, (uint32_t)val);
        break;
    case 0x08:
        /*
         * IRQ ack.  Level-triggered INTx stays asserted until the guest has
         * serviced the doorbell, so drop the line here.
         */
        s->irq_asserted = false;
        pci_irq_deassert(PCI_DEVICE(s));
        if (s->cq_head != s->cq_tail) {      /* Phase-65: next queued completion */
            pga_deliver(s, s->cq[s->cq_head++ % ARRAY_SIZE(s->cq)]);
        }
        break;
    default:
        break;
    }
}

static const MemoryRegionOps bst_pgaipc_bar0_ops = {
    .read = bst_pgaipc_bar0_read,
    .write = bst_pgaipc_bar0_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .impl.min_access_size = 4,
    .impl.max_access_size = 4,
};

static void bst_pgaipc_realize(PCIDevice *pdev, Error **errp)
{
    BstPgaipcState *s = BST_PGAIPC(pdev);
    static unsigned instance;
    uint8_t *pci_conf = pdev->config;

    pci_config_set_interrupt_pin(pci_conf, 1);

    memory_region_init_io(&s->bar0, OBJECT(s), &bst_pgaipc_bar0_ops, s,
                          "bstpgaipc-bar0", BST_PGAIPC_BAR0_SIZE);
    pci_register_bar(pdev, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);

    snprintf(s->shm_name, sizeof(s->shm_name), "bstpgaipc-shm-%u", instance);
    if (!memory_region_init_ram(&s->bar1, OBJECT(s), s->shm_name,
                                BST_PGAIPC_BAR1_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar1);

    snprintf(s->mem_name, sizeof(s->mem_name), "bstpgaipc-mem-%u",
             instance++);
    if (!memory_region_init_ram(&s->bar2, OBJECT(s), s->mem_name,
                                BST_PGAIPC_BAR2_SIZE, errp)) {
        return;
    }
    /* Phase-76: 64-bit prefetchable so the firmware maps it above 4 GiB.
     * In the 32-bit PCI hole SeaBIOS' MTRR makes it uncachable, and the
     * guest's mmap of the big-slot windows became UC-: every store of the
     * HPP ring copy (~120 MB/s for a Unity game) was an uncached write,
     * pinning the game's main thread in memcpy. Above 4 GiB the default
     * MTRR type (WB) applies. Resource index 2 is unchanged for the .ko
     * (a 64-bit BAR at 2 also occupies register 3, which it never reads).
     * bar2-64=off: a non-PAE 32-bit guest (Nougat32) can't assign a BAR above
     * 4 GiB at all ("BAR 2 not assigned" -> no renderer), so it gets a plain
     * 32-bit BAR in the PCI hole (uncached, slower big-slot path, but works). */
    pci_register_bar(pdev, 2, s->bar2_64 ? (PCI_BASE_ADDRESS_SPACE_MEMORY |
                     PCI_BASE_ADDRESS_MEM_TYPE_64 | PCI_BASE_ADDRESS_MEM_PREFETCH)
                     : PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar2);

    s->shm = memory_region_get_ram_ptr(&s->bar1);
    s->mem = memory_region_get_ram_ptr(&s->bar2);
    memset(s->shm, 0, BST_PGAIPC_BAR1_SIZE);
    memset(s->mem, 0, BST_PGAIPC_BAR2_SIZE);

    /* "no cid served" marker; the guest ISR only accepts values <= 0x86. */
    stl_le_p(s->shm + PGAIPC_SERVED_CID_REG, 0xffffffffu);

    /* Phase-2 render bridge hookups */
    for (unsigned i = 0; i <= BST_PGAIPC_MAX_CID; i++) {
        s->grctx[i].dev = s;
        s->grctx[i].cid = (uint32_t)i;
        s->gr_bh[i] = qemu_bh_new(gr_bh_complete, &s->grctx[i]);
    }
    gr_render_set_device_enabled(s->gr);
    gr_render_attach(s, &gr_host_ops);
    if (s->gr) {
        /* Phase-67: expose renderer frames as a QEMU graphic console
         * (VNC/any display shows it; run with -vga none -parallel none
         * so it is the default console).                                */
        s->con = qemu_graphic_console_create(DEVICE(s), 0, &pga_con_ops, s);
        qemu_console_set_surface(s->con, qemu_create_displaysurface(1600, 900));
        s->con_timer = timer_new_ms(QEMU_CLOCK_REALTIME, pga_con_tick, s);
        timer_mod(s->con_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 500);
    }
    fprintf(stderr, "[bstpgaipc] gr render bridge %s\n",
            s->gr ? "ENABLED (prop gr=on)" : "off (prop gr=off; env may enable)");
}

/* Phase-67: copy each new renderer frame (RGBA) into the console surface
 * (x8r8g8b8 = B,G,R,X in memory) at <= 30 Hz on the main loop.
 * NOTES 10ag.5: turned by the guest's display rotation like the native window shows it
 * (the readback is the unrotated panel), so VNC clients see an upright picture; the
 * console then is h x w for rotations 1 and 3. Pointer input from a console UI comes in
 * these turned coordinates and bstvmsg maps it back (gr_view_to_panel).               */
static void pga_con_tick(void *opaque)
{
    BstPgaipcState *s = opaque;
    unsigned seq;
    int w, h;
    const uint8_t *src = gr_render_frame(&seq, &w, &h);
    int o = gr_render_orientation() & 3;

    if (src && (seq != s->con_seq || o != s->con_orient)) {
        int cw = (o & 1) ? h : w, ch = (o & 1) ? w : h;
        DisplaySurface *ds = qemu_console_surface(s->con);
        if (!ds || surface_width(ds) != cw || surface_height(ds) != ch) {
            qemu_console_set_surface(s->con, qemu_create_displaysurface(cw, ch));
            ds = qemu_console_surface(s->con);
        }
        uint8_t *dst = surface_data(ds);
        int stride = surface_stride(ds);
        /* console pixel (x, y) -> panel pixel (px, py): the inverse of the turn, the same map
         * gr_view_to_panel applies to pointer coordinates. The rotation is chosen once, outside
         * the pixel loops; 1 and 3 read the panel column-wise, so they go in tiles. */
        #define PGA_PX(dp, sp) do { (dp)[0] = (sp)[2]; (dp)[1] = (sp)[1]; \
                                    (dp)[2] = (sp)[0]; (dp)[3] = 0xff; } while (0)
        if (o == 0 || o == 2) {
            for (int y = 0; y < ch; y++) {
                uint8_t *dp = dst + (size_t)y * stride;
                if (o == 0) {
                    const uint8_t *sp = src + (size_t)y * w * 4;
                    for (int x = 0; x < cw; x++, dp += 4, sp += 4) {
                        PGA_PX(dp, sp);
                    }
                } else {
                    const uint8_t *sp = src + ((size_t)(h - 1 - y) * w + (w - 1)) * 4;
                    for (int x = 0; x < cw; x++, dp += 4, sp -= 4) {
                        PGA_PX(dp, sp);
                    }
                }
            }
        } else {
            const int T = 32;
            for (int ty = 0; ty < ch; ty += T) {
                int ye = ty + T < ch ? ty + T : ch;
                for (int tx = 0; tx < cw; tx += T) {
                    int xe = tx + T < cw ? tx + T : cw;
                    for (int y = ty; y < ye; y++) {
                        uint8_t *dp = dst + (size_t)y * stride + (size_t)tx * 4;
                        for (int x = tx; x < xe; x++, dp += 4) {
                            int px = (o == 1) ? w - 1 - y : y;
                            int py = (o == 1) ? x : h - 1 - x;
                            const uint8_t *sp = src + ((size_t)py * w + px) * 4;
                            PGA_PX(dp, sp);
                        }
                    }
                }
            }
        }
        #undef PGA_PX
        s->con_seq = seq;
        s->con_orient = o;
        qemu_console_update_full(s->con);
    }
    timer_mod(s->con_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + 33);
}

static const GraphicHwOps pga_con_ops = {
    .gfx_update = NULL,
};

static const Property bst_pgaipc_props[] = {
    DEFINE_PROP_BOOL("gr", BstPgaipcState, gr, false),
    DEFINE_PROP_BOOL("bar2-64", BstPgaipcState, bar2_64, true),
};

static void bst_pgaipc_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = bst_pgaipc_realize;
    k->vendor_id = 0x1af4;
    k->device_id = 0x10f0;
    k->revision = 0;
    k->class_id = 0x0000;
    dc->desc = "BlueStacks bstpgaipc hypercall channel";
    /* not hot-pluggable: a guest-side ACPI eject (PIIX4 port 0xae08) would free it with
     * its timers/BHs/threads still live (NOTES 10ad) */
    dc->hotpluggable = false;
    set_bit(DEVICE_CATEGORY_MISC, dc->categories);
    device_class_set_props(dc, bst_pgaipc_props);
}

static const TypeInfo bst_pgaipc_types[] = {
    {
        .name          = TYPE_BST_PGAIPC,
        .parent        = TYPE_PCI_DEVICE,
        .instance_size = sizeof(BstPgaipcState),
        .class_init    = bst_pgaipc_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_CONVENTIONAL_PCI_DEVICE },
            { },
        },
    },
};

DEFINE_TYPES(bst_pgaipc_types)
