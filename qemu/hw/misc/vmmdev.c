/*
 * BlueStacks "vbox-vmmdev" - a VirtualBox-style VMMDev PCI device.
 *
 * Emulates the VMMDev PCI function (vendor 0x80EE, device 0xCAFE) that BlueStacks'
 * Linux guest-additions kernel modules (VBox 6.1.36 vboxguest.ko + vboxsf.ko) match
 * on. Specs: docs/re/storage_spec.md (shared folders, HGCM transport), NOTES 10ab.
 *
 * BAR0: I/O ports, 0x10 bytes. The guest performs every VMMDev request with
 *   out Dx, Eax    (Dx = IOPortBase, EAX = guest phys addr of the request)
 * and reads req.rc (offset 0x0c) right after; HGCM calls also read header.result
 * (+0x1c). Everything is completed synchronously inside the port write, which the
 * guest accepts (it only sleeps when rc == VINF_HGCM_ASYNC_EXECUTE).
 * BAR1: MMIO, 2 MiB, plain RAM (VMMDevMemory left at version 0: no events/IRQs).
 *
 * GET_HOST_VERSION (type 4) reports 6.1.36 r152435 with features 0xF:
 *   PHYS_PAGE_LIST | EMBEDDED_BUFFERS | CONTIGUOUS_PAGE_LIST | NO_BOUNCE_PAGE_LIST.
 * So the guest passes buffers as guest-physical page lists or embedded in the
 * request. LinAddr (guest-virtual) parameters are refused: with these features
 * vboxguest converts every one, kernel or user buffer, to a page list, and reading
 * guest-virtual memory would bypass the RAM-only rule. All buffer kinds go through one
 * accessor (hgcm_buf*), which bounds-checks every offset against the request and the
 * buffer, and only touches guest RAM (never MMIO).
 *
 * HGCM services (one client table, per-client state, cleared on reset):
 *   VBoxGuestPropSvc  - GET/ENUM from a fixed table, SET/DEL ignored (below).
 *   VBoxSharedFolders - vmmdev_shfl.c.inc: shares are the device properties
 *                       sfN-name / sfN-path / sfN-ro (N = 0..3), mounted by the guest's
 *                       mountsf at /mnt/windows/<name> when listed in bst.shared_folders.
 *
 * Guest Property Service protocol (VBox guest side, GuestPropertySvc.h):
 *     GET_PROP (1):     p0 name | p1 reply buffer | p2 u64 timestamp OUT | p3 u32 size OUT
 *                       reply buffer = "value" NUL "flags" NUL
 *     SET_PROP (2), SET_VALUE (3), DEL_PROP (4): accepted, ignored
 *     ENUM_PROPS (5):   p0 patterns ('|'/NUL separated) | p1 buffer | p2 u32 size OUT
 *                       buffer = per property: name NUL value NUL ts-hex NUL flags NUL,
 *                       then one empty string
 *     GET_NOTIFY (6):   VERR_NOT_FOUND at once (nothing ever notifies)
 *   VERR_BUFFER_OVERFLOW + size=needed makes the guest retry with a bigger buffer.
 *   Flags served = "RDONLYGUEST" (the boot-time options reader requires it).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/cutils.h"
#include "qemu/rcu.h"
#include "qemu/thread.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "qom/object.h"
#include "qemu/bswap.h"
#include "system/memory.h"
#include "system/address-spaces.h"


#define TYPE_VMMDEV "vbox-vmmdev"
OBJECT_DECLARE_SIMPLE_TYPE(VMMDevState, VMMDEV)

#define VMMDEV_IO_SIZE     0x10
#define VMMDEV_MMIO_SIZE   (2 * MiB)
#define VMMDEV_REQ_RC_OFF  0x0c

/* ------------------------------------------------------------------ */
/* VBox / VMMDev protocol definitions (include/VBox/VMMDev.h)          */
/* ------------------------------------------------------------------ */

#define VR_OFF_TYPE      0x08

#define VREQ_GET_HOST_VERSION     4
#define VREQ_ACKNOWLEDGE_EVENTS   41
#define VREQ_HGCM_CONNECT         60
#define VREQ_HGCM_DISCONNECT      61
#define VREQ_HGCM_CALL32          62
#define VREQ_HGCM_CALL64          63
#define VREQ_HGCM_CANCEL          64
#define VREQ_HGCM_CANCEL2         65

/* VMMDevReqHostVersion (0x28 bytes) */
#define HV_OFF_MAJOR     0x18
#define HV_OFF_MINOR     0x1a
#define HV_OFF_BUILD     0x1c
#define HV_OFF_REVISION  0x20
#define HV_OFF_FEATURES  0x24
#define HV_SIZE          0x28
#define VMMDEV_HVF_HGCM_PHYS_PAGE_LIST       (1u << 0)
#define VMMDEV_HVF_HGCM_EMBEDDED_BUFFERS     (1u << 1)
#define VMMDEV_HVF_HGCM_CONTIGUOUS_PAGE_LIST (1u << 2)
#define VMMDEV_HVF_HGCM_NO_BOUNCE_PAGE_LIST  (1u << 3)
/* bit 31 FAST_IRQ_ACK stays clear: this device never raises its interrupt */
#define VMMDEV_HOST_FEATURES (VMMDEV_HVF_HGCM_PHYS_PAGE_LIST | VMMDEV_HVF_HGCM_EMBEDDED_BUFFERS | \
                              VMMDEV_HVF_HGCM_CONTIGUOUS_PAGE_LIST | \
                              VMMDEV_HVF_HGCM_NO_BOUNCE_PAGE_LIST)

/* HGCM sub-header. */
#define HG_OFF_FLAGS  0x18           /* u32 fu32Flags */
#define HG_OFF_RESULT 0x1c           /* s32 result (VBox status) */
#define HG_FLAG_REQ_DONE 0x00000001  /* VBOX_HGCM_REQ_DONE */

/* VMMDevHGCMConnect. */
#define HC_OFF_LOCATION 0x20         /* { u32 type; char name[128]; } */
#define HC_OFF_CLIENT   0xa4
/* VMMDevHGCMDisconnect. */
#define HD_OFF_CLIENT 0x20
/* VMMDevHGCMCall. */
#define VC_OFF_CLIENT   0x20
#define VC_OFF_FUNCTION 0x24
#define VC_OFF_CPARMS   0x28
#define VC_OFF_PARMS    0x2c
#define VC_PARM64_SIZE  16
#define VC_PARM32_SIZE  12

/* HGCM parameter types (VMMDevHGCMParmType). */
#define HP_32BIT          1
#define HP_64BIT          2
#define HP_LINADDR        4     /* guest linear address, in+out */
#define HP_LINADDR_IN     5
#define HP_LINADDR_OUT    6
#define HP_PAGE_LIST      10    /* HGCMPageListInfo inside the request */
#define HP_EMBEDDED       11    /* data inside the request */
#define HP_CONTIG_PAGES   12    /* one physically contiguous range */
#define HP_NO_BOUNCE      13    /* same layout as 10 */

#define VERR_HGCM_INVALID_CLIENT_ID  (-2906)

#define MAX_HGCM_PARMS     32
#define HGCM_MAX_REQ       (1u * MiB)    /* whole request incl. page lists/embedded data */
#define HGCM_MAX_BUF       (16u * MiB)   /* one buffer parameter (vboxsf uses <= 8 MiB) */
#define VMMDEV_MAX_CLIENTS 64
#define VMMDEV_SF_SLOTS    4

enum { SVC_OTHER, SVC_GUESTPROP, SVC_SHFL };

struct ShflClient;

typedef struct VmmClient {
    uint32_t id;                     /* 0 = free slot */
    int svc;
    char name[52];
    struct ShflClient *shfl;
} VmmClient;

typedef struct VMMDevState {
    PCIDevice parent_obj;

    MemoryRegion io;
    MemoryRegion mmio;
    char         io_name[64];
    char         mmio_name[64];

    QemuMutex lock;                  /* requests (port writes come without the BQL) */
    uint32_t  next_client_id;
    VmmClient clients[VMMDEV_MAX_CLIENTS];
    unsigned long nsubmit;

    /* shared folders (device properties) */
    char *sf_name[VMMDEV_SF_SLOTS];
    char *sf_path[VMMDEV_SF_SLOTS];
    bool  sf_ro[VMMDEV_SF_SLOTS];
} VMMDevState;

/* ------------------------------------------------------------------ */
/* Guest memory                                                        */
/* ------------------------------------------------------------------ */

/* little-endian guest-phys accessors; ALL access goes through
 * address_space_memory (bus_master_as reads ZEROS in this build). */
static void gp_write_u32(AddressSpace *as, hwaddr p, uint32_t v)
{
    v = cpu_to_le32(v);
    address_space_write(as, p, MEMTXATTRS_UNSPECIFIED, &v, 4);
}

static void gp_write_u64(AddressSpace *as, hwaddr p, uint64_t v)
{
    v = cpu_to_le64(v);
    address_space_write(as, p, MEMTXATTRS_UNSPECIFIED, &v, 8);
}

static uint32_t gp_read_u32(AddressSpace *as, hwaddr p)
{
    uint32_t v = 0;
    address_space_read(as, p, MEMTXATTRS_UNSPECIFIED, &v, 4);
    return le32_to_cpu(v);
}

/* [pa, pa+len) is guest RAM (not MMIO/ROM), so touching it has no device side effects */
static bool vmmdev_gpa_ok(hwaddr pa, hwaddr len, bool is_write)
{
    MemoryRegion *mr;
    hwaddr xlat, l = len;

    if (len == 0) {
        return true;
    }
    if (pa + len < pa) {
        return false;
    }
    RCU_READ_LOCK_GUARD();
    mr = address_space_translate(&address_space_memory, pa, &xlat, &l, is_write,
                                 MEMTXATTRS_UNSPECIFIED);
    return l >= len && memory_region_is_ram(mr) && !memory_region_is_ram_device(mr) &&
           !(is_write && memory_region_is_rom(mr));
}

/* page-chunked guest-physical copy, RAM only */
static bool vmmdev_phys_rw(hwaddr pa, void *buf, uint32_t n, bool is_write)
{
    uint8_t *p = buf;
    while (n) {
        uint32_t chunk = MIN(n, 4096 - (uint32_t)(pa & 0xfff));
        if (!vmmdev_gpa_ok(pa, chunk, is_write) ||
            address_space_rw(&address_space_memory, pa, MEMTXATTRS_UNSPECIFIED, p, chunk,
                             is_write) != MEMTX_OK) {
            return false;
        }
        pa += chunk;
        p += chunk;
        n -= chunk;
    }
    return true;
}

/*
 * Guest strings in log lines: control characters, DEL and backslashes become \xNN, so a
 * guest cannot forge log lines (notify.py parses "[bstvmsg] notification" lines).
 */
static const char *vmmdev_esc(const char *s, char *buf, size_t n)
{
    size_t o = 0;
    for (; *s && o + 5 < n; s++) {
        unsigned char c = (unsigned char)*s;
        if (c < 0x20 || c == 0x7f || c == '\\') {
            o += (size_t)snprintf(buf + o, n - o, "\\x%02x", c);
        } else {
            buf[o++] = (char)c;
        }
    }
    buf[o] = 0;
    return buf;
}

/* bounded hexdump of guest memory for the log (VMMDEV_DUMP_HGCM=1) */
static void gp_dump(AddressSpace *as, hwaddr gp, uint32_t cb)
{
    uint8_t buf[0xc8];
    uint32_t i, n = cb > sizeof(buf) ? sizeof(buf) : cb;

    address_space_read(as, gp, MEMTXATTRS_UNSPECIFIED, buf, n);
    fprintf(stderr, "[vmmdev]   request bytes:");
    for (i = 0; i < n; i++) {
        if ((i % 16) == 0) {
            fprintf(stderr, "\n  %06llx:", (unsigned long long)i);
        }
        fprintf(stderr, " %02x", buf[i]);
    }
    fprintf(stderr, "\n");
}

/* Mark HGCM request complete: result @+0x1c and REQ_DONE bit @+0x18. */
static void hgcm_complete(AddressSpace *as, hwaddr gp, int32_t result)
{
    uint32_t flags;

    gp_write_u32(as, gp + HG_OFF_RESULT, (uint32_t)result);
    flags = gp_read_u32(as, gp + HG_OFF_FLAGS);
    if ((flags & HG_FLAG_REQ_DONE) == 0) {
        gp_write_u32(as, gp + HG_OFF_FLAGS, flags | HG_FLAG_REQ_DONE);
    }
}

/* ------------------------------------------------------------------ */
/* HGCM call context and the generic parameter / buffer accessor       */
/* ------------------------------------------------------------------ */

typedef struct HgcmCtx {
    AddressSpace *as;
    hwaddr gp;
    uint32_t size;         /* request size (header.size), <= HGCM_MAX_REQ */
    bool f64;
    uint32_t psize;        /* 16 (Call64) or 12 (Call32) */
    uint32_t cparms;
    uint32_t parms_end;    /* offset just past the parameter array */
    uint8_t *req;          /* host snapshot of the whole request */
} HgcmCtx;

enum { HB_EMB, HB_PAGES, HB_CONTIG };

typedef struct HgcmBuf {
    int kind;
    uint32_t size;         /* bytes the guest offers */
    uint32_t emb_off;      /* HB_EMB: offset in the request */
    hwaddr base;           /* HB_CONTIG: page-aligned first page */
    uint32_t first;        /* page lists: offset in the first page */
    uint32_t npages;
    uint32_t pl_off;       /* HB_PAGES: offset of HGCMPageListInfo in the request */
} HgcmBuf;

static uint32_t hgcm_poff(HgcmCtx *c, uint32_t i)
{
    return VC_OFF_PARMS + i * c->psize;
}

static uint32_t hgcm_ptype(HgcmCtx *c, uint32_t i)
{
    return i < c->cparms ? ldl_le_p(c->req + hgcm_poff(c, i)) : 0;
}

static bool hgcm_u32(HgcmCtx *c, uint32_t i, uint32_t *v)
{
    if (hgcm_ptype(c, i) != HP_32BIT) {
        return false;
    }
    *v = ldl_le_p(c->req + hgcm_poff(c, i) + 4);
    return true;
}

static bool hgcm_u64(HgcmCtx *c, uint32_t i, uint64_t *v)
{
    if (hgcm_ptype(c, i) != HP_64BIT) {
        return false;
    }
    *v = ldq_le_p(c->req + hgcm_poff(c, i) + 4);
    return true;
}

/* out values: only into parameters of the matching type */
static void hgcm_set_u32(HgcmCtx *c, uint32_t i, uint32_t v)
{
    if (hgcm_ptype(c, i) == HP_32BIT) {
        stl_le_p(c->req + hgcm_poff(c, i) + 4, v);
        gp_write_u32(c->as, c->gp + hgcm_poff(c, i) + 4, v);
    }
}

static void hgcm_set_u64(HgcmCtx *c, uint32_t i, uint64_t v)
{
    if (hgcm_ptype(c, i) == HP_64BIT) {
        stq_le_p(c->req + hgcm_poff(c, i) + 4, v);
        gp_write_u64(c->as, c->gp + hgcm_poff(c, i) + 4, v);
    }
}

/* Describe buffer parameter i; returns 0 or VERR_INVALID_PARAMETER (-2). Everything
 * the guest controls (offsets, sizes, page counts) is validated against the request. */
static int hgcm_buf(HgcmCtx *c, uint32_t i, HgcmBuf *b)
{
    uint32_t t = hgcm_ptype(c, i);
    const uint8_t *p;

    memset(b, 0, sizeof(*b));
    if (i >= c->cparms) {
        return -2;
    }
    p = c->req + hgcm_poff(c, i);
    switch (t) {
    case HP_LINADDR:
    case HP_LINADDR_IN:
    case HP_LINADDR_OUT: {
        static bool warned;
        if (!warned) {
            warned = true;
            fprintf(stderr, "[vmmdev] LinAddr (guest-virtual) parameter refused\n");
        }
        return -2;
    }
    case HP_EMBEDDED: {
        uint32_t w = ldl_le_p(p + 4), off = w >> 8, cb = ldl_le_p(p + 8);
        if (cb == 0) {                    /* nothing to transfer: offset irrelevant */
            b->kind = HB_EMB;
            b->emb_off = 0;
            b->size = 0;
            break;
        }
        if (off < c->parms_end || (uint64_t)off + cb > c->size) {
            return -2;
        }
        b->kind = HB_EMB;
        b->emb_off = off;
        b->size = cb;
        break;
    }
    case HP_PAGE_LIST:
    case HP_CONTIG_PAGES:
    case HP_NO_BOUNCE: {
        uint32_t size = ldl_le_p(p + 4), off = ldl_le_p(p + 8), first, np;
        if (size == 0) {                  /* VBox's guest library sends offset 0 then */
            b->kind = HB_PAGES;
            break;
        }
        if (off < c->parms_end || (uint64_t)off + 8 > c->size) {
            return -2;
        }
        first = lduw_le_p(c->req + off + 4);
        np = lduw_le_p(c->req + off + 6);
        if ((uint64_t)off + 8 + (uint64_t)np * 8 > c->size || first >= 4096) {
            return -2;
        }
        if (size) {
            if (np == 0) {
                return -2;
            }
            if (t != HP_CONTIG_PAGES && (uint64_t)first + size > (uint64_t)np * 4096) {
                return -2;
            }
        }
        b->kind = t == HP_CONTIG_PAGES ? HB_CONTIG : HB_PAGES;
        b->size = size;
        b->first = first;
        b->npages = np;
        b->pl_off = off;
        b->base = np ? (ldq_le_p(c->req + off + 8) & ~(uint64_t)0xfff) : 0;
        break;
    }
    default:
        return -2;
    }
    if (b->size > HGCM_MAX_BUF) {
        return -2;
    }
    return 0;
}

static bool hgcm_buf_rw(HgcmCtx *c, const HgcmBuf *b, uint32_t off, void *data, uint32_t n,
                        bool is_write)
{
    uint8_t *d = data;

    if (off > b->size || n > b->size - off) {
        return false;
    }
    if (n == 0) {
        return true;
    }
    switch (b->kind) {
    case HB_EMB:
        if (!is_write) {     /* from the snapshot: the guest cannot change it under us */
            memcpy(d, c->req + b->emb_off + off, n);
            return true;
        }
        memcpy(c->req + b->emb_off + off, d, n);
        return vmmdev_phys_rw(c->gp + b->emb_off + off, d, n, true);
    case HB_CONTIG:
        return vmmdev_phys_rw(b->base + b->first + off, d, n, is_write);
    case HB_PAGES: {
        uint64_t pos = (uint64_t)b->first + off;
        while (n) {
            uint32_t pi = (uint32_t)(pos >> 12), po = (uint32_t)(pos & 0xfff);
            uint32_t chunk = MIN(n, 4096 - po);
            hwaddr pa;
            if (pi >= b->npages) {
                return false;
            }
            pa = (ldq_le_p(c->req + b->pl_off + 8 + 8 * pi) & ~(uint64_t)0xfff) + po;
            if (!vmmdev_phys_rw(pa, d, chunk, is_write)) {
                return false;
            }
            pos += chunk;
            d += chunk;
            n -= chunk;
        }
        return true;
    }
    }
    return false;
}

static bool hgcm_buf_read(HgcmCtx *c, const HgcmBuf *b, uint32_t off, void *dst, uint32_t n)
{
    return hgcm_buf_rw(c, b, off, dst, n, false);
}

static bool hgcm_buf_write(HgcmCtx *c, const HgcmBuf *b, uint32_t off, const void *src,
                           uint32_t n)
{
    return hgcm_buf_rw(c, b, off, (void *)src, n, true);
}

/* ================================================================== */
/* Guest Property Service ("VBoxGuestPropSvc")                        */
/* ================================================================== */

#define GPROP_FN_GET_PROP         1
#define GPROP_FN_SET_PROP         2
#define GPROP_FN_SET_PROP_VALUE   3
#define GPROP_FN_DEL_PROP         4
#define GPROP_FN_ENUM_PROPS       5
#define GPROP_FN_GET_NOTIFICATION 6

#define GP_VINF_SUCCESS           0
#define GP_VERR_INVALID_PARAMETER (-2)
#define GP_VERR_NOT_IMPLEMENTED   (-12)
#define GP_VERR_BUFFER_OVERFLOW   (-41)
#define GP_VERR_NOT_FOUND         (-78)

/* Flags served for every property.  The boot-time options reader in the
 * guest driver (VGDrvCommonProcessOptionsFromHost) only accepts properties
 * whose flags contain RDONLYGUEST ("Ignoring '%s' as it does not have
 * RDONLYGUEST set"). */
#define GPROP_FLAGS_STR "RDONLYGUEST"

/* Fixed base timestamp (ns-scale like the real service); bumped per call. */
static uint64_t g_gprop_ts = 1725302500000000000ULL; /* 0x17e9... hex string */

/* GUEST_PROP_MAX_NAME_LEN is 64 including the terminator; bound reads. */
#define GPROP_NAME_MAX  64
#define GPROP_PAT_MAX   256
#define GPROP_OUT_MAX   (16 * KiB)

typedef struct GPropEntry {
    const char *name;
    const char *value;
} GPropEntry;

/*
 * Property table.  Values mirror what a real BlueStacks 5.21.550Pie64
 * instance feeds its guest:
 *  - graphics engine/renderer: this machine's own bluestacks.conf
 *    (bst.instance.Pie64.graphics_engine="aga", graphics_renderer="vlcn").
 *  - identity/serial/imsi/...: REA_BSTCONF.md section 6 (identical to the
 *    'hcal' props text served by bst_vmsg.c).
 *  - mem pcd/pcr: bst.instance.Pie64.mem_pcd_* / mem_pcr_* values.
 * Anything the guest asks for that is not in this table answers
 * VERR_NOT_FOUND, which the guest treats as "property not set".
 */
static const GPropEntry g_gprop_table[] = {
    { "bst.graphics_engine",   "aga" },
    { "bst.graphics_renderer", "vlcn" },
    { "bst.android.id",        "bfd0e87474aa4028" },
    { "bst.serialno",          "cge1f98585bb" },
    { "bst.imei_id",           "531090189194022" },
    { "bst.device_hash",       "0503010A090A0108090B090E0A0C0209" },
    { "bst.sim_issuer_id",     "221" },
    { "bst.sim_suffix",        "134261319" },
    { "bst.subscriber_id",     "410134261319" },
    { "bst.wifi_mac_addr",     "31:A9:A1:89:B9:EA" },
    { "bst.bssid_mac_addr",    "1A:9A:18:9B:9E:AC" },
    { "bst.bluetooth_addr",    "64:2B:0B:29:0C:0F" },
    { "bst.device_carrier_code", "310_260" },
    { "bst.mem_pcd_enabled",   "0" },
    { "bst.mem_pcd_pclimit",   "40" },
    { "bst.mem_pcr_enabled",   "0" },
    { "bst.mem_pcr_pclimit",   "48" },
};
#define GPROP_TABLE_N (sizeof(g_gprop_table) / sizeof(g_gprop_table[0]))


/* Single-'*' / '?' glob (VBox guest property pattern subset). */
static bool gprop_glob_match(const char *pat, const char *name)
{
    while (*pat) {
        if (*pat == '*') {
            pat++;
            if (*pat == '\0')
                return true;
            while (*name) {
                if (gprop_glob_match(pat, name))
                    return true;
                name++;
            }
            return false;
        }
        if (*name == '\0')
            return false;
        if (*pat != '?' && *pat != *name)
            return false;
        pat++;
        name++;
    }
    return *name == '\0';
}

/*
 * Match a property name against the patterns buffer.  The buffer is a
 * '|' separated pattern list; NUL is accepted as a separator too, and the
 * list conventionally ends with a double NUL ("szz" - as in the observed
 * boot call: "/VirtualBox/GuestAdd/VBoxGuest/" plus "\0\0").  We therefore
 * stop at the first EMPTY separator once at least one pattern was seen, so
 * whatever bytes follow the terminator (guest .rodata neighbors) are never
 * parsed as patterns.  Zero patterns => match everything.
 */
static bool gprop_name_matches(const char *pats, uint32_t cbpats,
                               const char *name)
{
    char tok[GPROP_PAT_MAX + 1];
    bool any_pat = false;
    uint32_t i, start = 0;

    if (cbpats == 0)
        return true;
    for (i = 0; i <= cbpats; i++) {
        bool brk = (i == cbpats) || pats[i] == '|' || pats[i] == '\0';
        if (brk) {
            uint32_t len = i - start;
            if (len > 0 && len < sizeof(tok)) {
                memcpy(tok, pats + start, len);
                tok[len] = '\0';
                any_pat = true;
                if (gprop_glob_match(tok, name))
                    return true;
            } else if (len == 0 && any_pat) {
                break;  /* double-NUL terminator */
            }
            start = i + 1;
        }
    }
    /* no (non-empty) patterns at all means match everything */
    return !any_pat;
}

static const GPropEntry *gprop_find(const char *name)
{
    unsigned i;

    if (name[0] == '\0')
        return NULL;
    for (i = 0; i < GPROP_TABLE_N; i++) {
        if (strcmp(g_gprop_table[i].name, name) == 0)
            return &g_gprop_table[i];
    }
    return NULL;
}

/* Build one enum entry "name\0value\0ts-hex\0flags\0" into out. */
static uint32_t gprop_enum_entry(char *out, uint32_t outcap, uint32_t opos,
                                 const GPropEntry *e, uint64_t ts,
                                 unsigned *pnmatched)
{
    char tsbuf[24];
    const char *pieces[6];
    uint32_t lens[6];
    uint32_t need = 0;
    unsigned j, k;

    snprintf(tsbuf, sizeof(tsbuf), "%llx", (unsigned long long)ts);
    pieces[0] = e->name;      pieces[1] = e->value;
    pieces[2] = tsbuf;        pieces[3] = GPROP_FLAGS_STR;
    for (j = 0; j < 4; j++)
        lens[j] = (uint32_t)strlen(pieces[j]) + 1;
    for (j = 0; j < 4; j++)
        need += lens[j];
    if (opos + need > outcap)
        return opos;
    for (k = 0; k < 4; k++) {
        memcpy(out + opos, pieces[k], lens[k]);
        opos += lens[k];
    }
    (*pnmatched)++;
    return opos;
}


static const char *gprop_func_name(uint32_t func)
{
    switch (func) {
    case GPROP_FN_GET_PROP:         return "GET";
    case GPROP_FN_SET_PROP:         return "SET";
    case GPROP_FN_SET_PROP_VALUE:   return "SET_VALUE";
    case GPROP_FN_DEL_PROP:         return "DEL";
    case GPROP_FN_ENUM_PROPS:       return "ENUM";
    case GPROP_FN_GET_NOTIFICATION: return "GET_NOTIFY";
    default:                        return "?";
    }
}

static const char *hgcm_ptype_name(uint32_t t)
{
    switch (t) {
    case HP_32BIT:        return "u32";
    case HP_64BIT:        return "u64";
    case HP_LINADDR:
    case HP_LINADDR_IN:
    case HP_LINADDR_OUT:  return "linaddr";
    case HP_PAGE_LIST:    return "pagelist";
    case HP_EMBEDDED:     return "embedded";
    case HP_CONTIG_PAGES: return "contig";
    case HP_NO_BOUNCE:    return "nobounce";
    default:              return "?";
    }
}

/*
 * One guest property call. Every buffer goes through hgcm_buf (LinAddr before the
 * host features are known, page lists once PHYS_PAGE_LIST is reported).
 */
static int hgcm_do_guestprop(HgcmCtx *c, uint32_t client, uint32_t func)
{
    static uint8_t gprop_seen;
    char esc[GPROP_PAT_MAX * 4 + 8];
    uint8_t seen_bit = (uint8_t)(c->f64 ? 0x20 : 0x10) | (uint8_t)(func & 0x0f);
    bool detail = (gprop_seen & seen_bit) == 0;

    if (detail) {
        gprop_seen |= seen_bit;
    }
    fprintf(stderr, "[vmmdev] gprop %s func=%u (%s) cparms=%u client=%u%s\n",
            c->f64 ? "call64" : "call32", func, gprop_func_name(func), c->cparms,
            client, detail ? " (first call, full detail below)" : "");
    if (detail) {
        for (uint32_t i = 0; i < c->cparms; i++) {
            uint32_t t = hgcm_ptype(c, i);
            HgcmBuf b;
            if (t == HP_32BIT || t == HP_64BIT) {
                fprintf(stderr, "[vmmdev]   parm[%u] %s\n", i, hgcm_ptype_name(t));
            } else if (hgcm_buf(c, i, &b) == 0) {
                fprintf(stderr, "[vmmdev]   parm[%u] %s cb=%u\n", i, hgcm_ptype_name(t),
                        b.size);
            } else {
                fprintf(stderr, "[vmmdev]   parm[%u] t=%u (invalid)\n", i, t);
            }
        }
    }

    switch (func) {
    case GPROP_FN_GET_PROP: {
        char name[GPROP_NAME_MAX + 1];
        const GPropEntry *e;
        uint32_t need, n;
        HgcmBuf bn, bo;
        char rep[256];

        if (c->cparms < 4 || hgcm_buf(c, 0, &bn) || hgcm_buf(c, 1, &bo)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        memset(name, 0, sizeof(name));
        n = MIN(bn.size, (uint32_t)GPROP_NAME_MAX);
        if (!hgcm_buf_read(c, &bn, 0, name, n)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        e = gprop_find(name);
        if (e == NULL) {
            fprintf(stderr, "[vmmdev] gprop GET '%s' -> NOT_FOUND\n",
                    vmmdev_esc(name, esc, sizeof(esc)));
            return GP_VERR_NOT_FOUND;
        }
        need = (uint32_t)strlen(e->value) + 1 + (uint32_t)strlen(GPROP_FLAGS_STR) + 1;
        if (bo.size < need) {
            hgcm_set_u32(c, 3, need);
            fprintf(stderr, "[vmmdev] gprop GET '%s' -> OVERFLOW (need=%u have=%u)\n",
                    vmmdev_esc(name, esc, sizeof(esc)), need, bo.size);
            return GP_VERR_BUFFER_OVERFLOW;
        }
        memset(rep, 0, sizeof(rep));
        memcpy(rep, e->value, strlen(e->value));
        memcpy(rep + strlen(e->value) + 1, GPROP_FLAGS_STR, strlen(GPROP_FLAGS_STR));
        if (!hgcm_buf_write(c, &bo, 0, rep, need)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        hgcm_set_u64(c, 2, g_gprop_ts);
        hgcm_set_u32(c, 3, need);
        fprintf(stderr, "[vmmdev] gprop GET '%s' -> '%s' (%u B written, rc=0)\n",
                vmmdev_esc(name, esc, sizeof(esc)), e->value, need);
        return GP_VINF_SUCCESS;
    }

    case GPROP_FN_SET_PROP:
    case GPROP_FN_SET_PROP_VALUE:
        fprintf(stderr, "[vmmdev] gprop SET noop (rc=0)\n");
        return GP_VINF_SUCCESS;

    case GPROP_FN_DEL_PROP:
        fprintf(stderr, "[vmmdev] gprop DEL noop (rc=0)\n");
        return GP_VINF_SUCCESS;

    case GPROP_FN_ENUM_PROPS: {
        char pats[GPROP_PAT_MAX + 8];
        static char out[GPROP_OUT_MAX];
        uint32_t cbp, opos = 0, nm = 0, total;
        int32_t rc = GP_VINF_SUCCESS;
        HgcmBuf bp, bo;

        if (c->cparms < 3 || hgcm_buf(c, 0, &bp) || hgcm_buf(c, 1, &bo)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        cbp = MIN(bp.size, (uint32_t)GPROP_PAT_MAX);
        memset(pats, 0, sizeof(pats));
        if (!hgcm_buf_read(c, &bp, 0, pats, cbp)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        memset(out, 0, sizeof(out));
        for (unsigned i = 0; i < GPROP_TABLE_N; i++) {
            if (!gprop_name_matches(pats, cbp, g_gprop_table[i].name)) {
                continue;
            }
            opos = gprop_enum_entry(out, sizeof(out) - 2, opos, &g_gprop_table[i],
                                    ++g_gprop_ts, &nm);
        }
        out[opos++] = '\0';            /* terminating empty string */
        total = opos;
        hgcm_set_u32(c, 2, total);
        if (bo.size < total) {
            rc = GP_VERR_BUFFER_OVERFLOW;
        } else if (!hgcm_buf_write(c, &bo, 0, out, total)) {
            return GP_VERR_INVALID_PARAMETER;
        }
        fprintf(stderr, "[vmmdev] gprop ENUM '%s' -> matched=%u total=%u B rc=%d\n",
                vmmdev_esc(pats, esc, sizeof(esc)), nm, total, rc);
        return rc;
    }

    case GPROP_FN_GET_NOTIFICATION:
        /* Nobody ever produces notifications here; fail the wait at once so the guest
         * never blocks on it. */
        fprintf(stderr, "[vmmdev] gprop GET_NOTIFY -> NOT_FOUND\n");
        return GP_VERR_NOT_FOUND;

    default:
        fprintf(stderr, "[vmmdev] gprop func=%u -> NOT_IMPLEMENTED\n", func);
        return GP_VERR_NOT_IMPLEMENTED;
    }
}

/* ================================================================== */
/* Shared folders                                                     */
/* ================================================================== */

#include "vmmdev_shfl_host.c.inc"
#include "vmmdev_shfl.c.inc"

/* ================================================================== */
/* HGCM connect / disconnect / call                                    */
/* ================================================================== */

static VmmClient *vmmdev_client(VMMDevState *s, uint32_t id)
{
    for (int i = 0; id && i < VMMDEV_MAX_CLIENTS; i++) {
        if (s->clients[i].id == id) {
            return &s->clients[i];
        }
    }
    return NULL;
}

static void vmmdev_client_release(VmmClient *cl)
{
    shfl_client_free(cl->shfl);
    memset(cl, 0, sizeof(*cl));
}

/* { hdr 0x18 | flags/result | loc{type;name[128]} @+0x20 | client @+0xa4 } */
static void hgcm_do_connect(VMMDevState *s, AddressSpace *as, hwaddr gp, uint32_t size)
{
    char name[130];
    uint32_t loc_type, client;
    VmmClient *slot = NULL;

    if (size < HC_OFF_CLIENT + 4) {
        hgcm_complete(as, gp, -2);
        return;
    }
    loc_type = gp_read_u32(as, gp + HC_OFF_LOCATION);
    memset(name, 0, sizeof(name));
    address_space_read(as, gp + HC_OFF_LOCATION + 4, MEMTXATTRS_UNSPECIFIED, name, 128);
    for (size_t i = 0; i < sizeof(name) - 1; i++) {
        if (name[i] != 0 && name[i] < 0x20) {
            name[i] = '.';
        }
    }
    if (!name[0]) {
        snprintf(name, sizeof(name), "(unnamed)");
    }
    for (int i = 0; i < VMMDEV_MAX_CLIENTS; i++) {
        if (s->clients[i].id == 0) {
            slot = &s->clients[i];
            break;
        }
    }
    if (!slot) {
        fprintf(stderr, "[vmmdev] HGCMConnect svc='%s': client table full\n", name);
        hgcm_complete(as, gp, -8 /* VERR_NO_MEMORY */);
        return;
    }
    do {
        client = s->next_client_id++;
        if (client == 0 || client == 0xffffffffu) {
            client = 1;
            s->next_client_id = 2;
        }
    } while (vmmdev_client(s, client));
    slot->id = client;
    pstrcpy(slot->name, sizeof(slot->name), name);
    if (!strcmp(name, "VBoxGuestPropSvc")) {
        slot->svc = SVC_GUESTPROP;
    } else if (!strcmp(name, "VBoxSharedFolders")) {
        int n = 0;
        for (int i = 0; i < VMMDEV_MAX_CLIENTS; i++) {
            n += s->clients[i].id && s->clients[i].svc == SVC_SHFL;
        }
        if (n >= SHFL_MAX_CLIENTS) {
            memset(slot, 0, sizeof(*slot));
            fprintf(stderr, "[vmmdev] HGCMConnect VBoxSharedFolders: %d clients already\n", n);
            hgcm_complete(as, gp, -8 /* VERR_NO_MEMORY */);
            return;
        }
        slot->svc = SVC_SHFL;
        slot->shfl = shfl_client_new();
    } else {
        slot->svc = SVC_OTHER;
    }
    hgcm_complete(as, gp, 0);
    gp_write_u32(as, gp + HC_OFF_CLIENT, client);
    fprintf(stderr, "[vmmdev] HGCMConnect loc=%u svc='%s' size=%u -> client=%u\n",
            loc_type, name, size, client);
}

static void hgcm_do_disconnect(VMMDevState *s, AddressSpace *as, hwaddr gp)
{
    uint32_t client = gp_read_u32(as, gp + HD_OFF_CLIENT);
    VmmClient *cl = vmmdev_client(s, client);

    if (cl) {
        vmmdev_client_release(cl);
    }
    hgcm_complete(as, gp, 0);
    fprintf(stderr, "[vmmdev] HGCMDisconnect client=%u (%s)\n", client,
            cl ? "ok" : "unknown");
}

static void hgcm_do_call(VMMDevState *s, AddressSpace *as, hwaddr gp, uint32_t size,
                         bool f64)
{
    HgcmCtx c;
    VmmClient *cl;
    uint32_t client, func;
    int rc;

    memset(&c, 0, sizeof(c));
    c.as = as;
    c.gp = gp;
    c.size = size;
    c.f64 = f64;
    c.psize = f64 ? VC_PARM64_SIZE : VC_PARM32_SIZE;
    if (size < VC_OFF_PARMS || size > HGCM_MAX_REQ) {
        hgcm_complete(as, gp, -2);
        return;
    }
    c.req = g_malloc(size);
    if (!vmmdev_phys_rw(gp, c.req, size, false)) {      /* the request must be RAM */
        g_free(c.req);
        hgcm_complete(as, gp, -2);
        return;
    }
    client = ldl_le_p(c.req + VC_OFF_CLIENT);
    func = ldl_le_p(c.req + VC_OFF_FUNCTION);
    c.cparms = ldl_le_p(c.req + VC_OFF_CPARMS);
    if (c.cparms > MAX_HGCM_PARMS || VC_OFF_PARMS + c.cparms * c.psize > size) {
        g_free(c.req);
        hgcm_complete(as, gp, -2);
        return;
    }
    c.parms_end = VC_OFF_PARMS + c.cparms * c.psize;
    if (getenv("VMMDEV_DUMP_HGCM")) {
        gp_dump(as, gp, MIN(size, 0xc8u));
    }
    cl = vmmdev_client(s, client);
    if (!cl) {
        rc = VERR_HGCM_INVALID_CLIENT_ID;
    } else if (cl->svc == SVC_GUESTPROP) {
        rc = hgcm_do_guestprop(&c, client, func);
    } else if (cl->svc == SVC_SHFL) {
        rc = shfl_call(s, cl->shfl, &c, func);
    } else {
        rc = SHFL_VERR_NOT_SUPPORTED;
        fprintf(stderr, "[vmmdev] HGCMCall svc='%s' func=%u: no such service -> %d\n",
                cl->name, func, rc);
    }
    hgcm_complete(as, gp, rc);
    g_free(c.req);
}

/* smallest request of each type whose fields we read or write (VMMDev.h) */
static uint32_t vmmdev_min_size(uint32_t type)
{
    switch (type) {
    case VREQ_GET_HOST_VERSION:   return HV_SIZE;
    case VREQ_ACKNOWLEDGE_EVENTS: return 0x1c;            /* + u32 events */
    case VREQ_HGCM_CONNECT:       return HC_OFF_CLIENT + 4;
    case VREQ_HGCM_DISCONNECT:    return HD_OFF_CLIENT + 4;
    case VREQ_HGCM_CALL32:
    case VREQ_HGCM_CALL64:        return VC_OFF_PARMS;
    default:                      return 0x18;            /* the generic header */
    }
}

/* ---------------------- generic request submit -------------------- */
static void vmmdev_submit(VMMDevState *s, hwaddr gp)
{
    AddressSpace *as = &address_space_memory;
    uint32_t size, type;
    bool quiet;

    if (!vmmdev_gpa_ok(gp, 0x18, true)) {
        fprintf(stderr, "[vmmdev] submit gp=0x%llx: not guest RAM, ignored\n",
                (unsigned long long)gp);
        return;
    }
    size = gp_read_u32(as, gp);
    type = gp_read_u32(as, gp + VR_OFF_TYPE);
    s->nsubmit++;
    /* HGCM calls are logged by their service (shared-folder I/O is frequent) */
    quiet = (type == VREQ_HGCM_CALL32 || type == VREQ_HGCM_CALL64) && s->nsubmit > 64;
    if (size < vmmdev_min_size(type) || size > HGCM_MAX_REQ ||
        !vmmdev_gpa_ok(gp, size, true)) {
        fprintf(stderr, "[vmmdev] submit #%lu gp=0x%llx: bad size=%u type=%u "
                "(not touching payload)\n", s->nsubmit, (unsigned long long)gp, size, type);
        gp_write_u32(as, gp + VMMDEV_REQ_RC_OFF, (uint32_t)-2);
        return;
    }
    if (!quiet) {
        fprintf(stderr, "[vmmdev] submit #%lu gp=0x%llx type=%u size=0x%x\n",
                s->nsubmit, (unsigned long long)gp, type, size);
    }

    /* rc = VINF_SUCCESS for every request type (an HGCM call's status is separate). */
    gp_write_u32(as, gp + VMMDEV_REQ_RC_OFF, 0);

    switch (type) {
    case VREQ_GET_HOST_VERSION:
        if (size >= HV_SIZE) {
            uint16_t v16;
            v16 = cpu_to_le16(6);
            address_space_write(as, gp + HV_OFF_MAJOR, MEMTXATTRS_UNSPECIFIED, &v16, 2);
            v16 = cpu_to_le16(1);
            address_space_write(as, gp + HV_OFF_MINOR, MEMTXATTRS_UNSPECIFIED, &v16, 2);
            gp_write_u32(as, gp + HV_OFF_BUILD, 36);
            gp_write_u32(as, gp + HV_OFF_REVISION, 152435);
            gp_write_u32(as, gp + HV_OFF_FEATURES, VMMDEV_HOST_FEATURES);
            fprintf(stderr, "[vmmdev] GetHostVersion -> 6.1.36r152435 features=%#x\n",
                    VMMDEV_HOST_FEATURES);
        }
        break;

    case VREQ_ACKNOWLEDGE_EVENTS:
        gp_write_u32(as, gp + 0x18, 0);   /* nothing pending */
        break;

    case VREQ_HGCM_CONNECT:
        hgcm_do_connect(s, as, gp, size);
        break;

    case VREQ_HGCM_DISCONNECT:
        hgcm_do_disconnect(s, as, gp);
        break;

    case VREQ_HGCM_CALL32:
    case VREQ_HGCM_CALL64:
        hgcm_do_call(s, as, gp, size, type == VREQ_HGCM_CALL64);
        break;

    case VREQ_HGCM_CANCEL:
    case VREQ_HGCM_CANCEL2:
        fprintf(stderr, "[vmmdev] HGCMCancel suppressed (no pending async calls, rc=0)\n");
        break;

    default:
        /* vboxguest.ko load path (ReportGuestInfo2, GuestCapabilities, filter mask,
         * mouse status, hypervisor info, heartbeat, status ...): rc=0 only */
        break;
    }
}

static void vmmdev_port_write(void *opaque, hwaddr addr, uint64_t val,
                              unsigned size)
{
    VMMDevState *s = opaque;

    if (addr == 0x00) {
        qemu_mutex_lock(&s->lock);
        vmmdev_submit(s, val & 0xffffffffu);
        qemu_mutex_unlock(&s->lock);
    }
}

static uint64_t vmmdev_port_read(void *opaque, hwaddr addr, unsigned size)
{
    fprintf(stderr, "[vmmdev] port_read 0x%llx\n", (unsigned long long)addr);
    return 0xffffffff;
}

static const MemoryRegionOps vmmdev_io_ops = {
    .read  = vmmdev_port_read,
    .write = vmmdev_port_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = {
        .min_access_size = 4,
        .max_access_size = 4,
    },
};

static void vmmdev_drop_clients(VMMDevState *s)
{
    for (int i = 0; i < VMMDEV_MAX_CLIENTS; i++) {
        if (s->clients[i].id) {
            vmmdev_client_release(&s->clients[i]);
        }
    }
    s->next_client_id = 1;
}

/* A guest reboot reconnects; host handles from the old session are closed. */
static void vmmdev_reset(DeviceState *dev)
{
    VMMDevState *s = VMMDEV(dev);
    qemu_mutex_lock(&s->lock);
    vmmdev_drop_clients(s);
    s->nsubmit = 0;
    qemu_mutex_unlock(&s->lock);
}

static bool vmmdev_share_name_ok(const char *n)
{
    size_t l = strlen(n);
    if (l == 0 || l > 63) {
        return false;
    }
    for (size_t i = 0; i < l; i++) {
        if (!g_ascii_isalnum(n[i]) && n[i] != '_' && n[i] != '-' && n[i] != '.') {
            return false;
        }
    }
    return true;
}

static void vmmdev_realize(PCIDevice *pdev, Error **errp)
{
    VMMDevState *s = VMMDEV(pdev);
    uint8_t *pci_conf = pdev->config;
    static unsigned instance;

    for (int i = 0; i < VMMDEV_SF_SLOTS; i++) {
        if (!s->sf_name[i] || !s->sf_name[i][0]) {
            continue;
        }
        if (!vmmdev_share_name_ok(s->sf_name[i])) {
            error_setg(errp, "vbox-vmmdev: sf%d-name '%s': use 1-63 of A-Z a-z 0-9 _ - .",
                       i, s->sf_name[i]);
            return;
        }
        if (!s->sf_path[i] || !s->sf_path[i][0]) {
            error_setg(errp, "vbox-vmmdev: sf%d-name '%s' needs sf%d-path", i,
                       s->sf_name[i], i);
            return;
        }
        for (int j = 0; j < i; j++) {
            if (s->sf_name[j] && !g_ascii_strcasecmp(s->sf_name[j], s->sf_name[i])) {
                error_setg(errp, "vbox-vmmdev: share name '%s' used twice", s->sf_name[i]);
                return;
            }
        }
        fprintf(stderr, "[vmmdev] shared folder %d: '%s' -> host '%s' (%s)%s\n", i,
                s->sf_name[i], s->sf_path[i], s->sf_ro[i] ? "read-only" : "read/write",
                shfl_root_ok(s->sf_path[i]) ? "" : " [host folder missing now]");
    }
    shfl_limits_init();         /* any share slot, or one added later: cheap, always */

    pci_config_set_interrupt_pin(pci_conf, 1);
    /* The vboxguest.ko id table requires subsystem vendor/device == 0/0
     * (it was built with sub=0/0, not PCI_ANY_ID).  QEMU's default
     * subsystem (1af4:1100) makes the PCI match fail. */
    pci_set_word(pdev->config + PCI_SUBSYSTEM_VENDOR_ID, 0x0000);
    pci_set_word(pdev->config + PCI_SUBSYSTEM_ID, 0x0000);

    snprintf(s->io_name, sizeof(s->io_name), "vbox-vmmdev-io-%u", instance);
    qemu_mutex_init(&s->lock);
    memory_region_init_io(&s->io, OBJECT(s), &vmmdev_io_ops, s,
                          s->io_name, VMMDEV_IO_SIZE);
    memory_region_enable_lockless_io(&s->io);
    pci_register_bar(pdev, 0, PCI_BASE_ADDRESS_SPACE_IO, &s->io);

    snprintf(s->mmio_name, sizeof(s->mmio_name), "vbox-vmmdev-mem-%u",
             instance++);
    if (!memory_region_init_ram(&s->mmio, OBJECT(s), s->mmio_name,
                                VMMDEV_MMIO_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->mmio);

    s->next_client_id = 1;
}

static void vmmdev_exit(PCIDevice *pdev)
{
    VMMDevState *s = VMMDEV(pdev);
    qemu_mutex_lock(&s->lock);
    vmmdev_drop_clients(s);
    qemu_mutex_unlock(&s->lock);
    qemu_mutex_destroy(&s->lock);
}

/* read-only "shfl-stats": calls, errors, bytes moved, slowest READ/WRITE (ms) */
static char *vmmdev_get_shfl_stats(Object *obj, Error **errp)
{
    /* plain counters, read without the device lock (a torn read only skews a number) */
    return g_strdup_printf("calls=%" PRIu64 " errors=%" PRIu64 " read=%" PRIu64
                           " written=%" PRIu64 " max_read_ms=%" PRId64
                           " max_write_ms=%" PRId64,
                           g_shfl_stats.calls, g_shfl_stats.errors, g_shfl_stats.bytes_read,
                           g_shfl_stats.bytes_written,
                           g_shfl_stats.max_us[SHFL_FN_READ] / 1000,
                           g_shfl_stats.max_us[SHFL_FN_WRITE] / 1000);
}

static const Property vmmdev_props[] = {
    DEFINE_PROP_STRING("sf0-name", VMMDevState, sf_name[0]),
    DEFINE_PROP_STRING("sf0-path", VMMDevState, sf_path[0]),
    DEFINE_PROP_BOOL("sf0-ro", VMMDevState, sf_ro[0], false),
    DEFINE_PROP_STRING("sf1-name", VMMDevState, sf_name[1]),
    DEFINE_PROP_STRING("sf1-path", VMMDevState, sf_path[1]),
    DEFINE_PROP_BOOL("sf1-ro", VMMDevState, sf_ro[1], false),
    DEFINE_PROP_STRING("sf2-name", VMMDevState, sf_name[2]),
    DEFINE_PROP_STRING("sf2-path", VMMDevState, sf_path[2]),
    DEFINE_PROP_BOOL("sf2-ro", VMMDevState, sf_ro[2], false),
    DEFINE_PROP_STRING("sf3-name", VMMDevState, sf_name[3]),
    DEFINE_PROP_STRING("sf3-path", VMMDevState, sf_path[3]),
    DEFINE_PROP_BOOL("sf3-ro", VMMDevState, sf_ro[3], false),
};

static void vmmdev_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = vmmdev_realize;
    k->exit = vmmdev_exit;
    k->vendor_id = 0x80EE;
    k->device_id = 0xCAFE;
    k->revision = 0;
    k->class_id = 0xff00;
    dc->desc = "VirtualBox VMMDev (BlueStacks vboxguest; HGCM guest props + shared folders)";
    /* not hot-pluggable: a guest-side ACPI eject (PIIX4 port 0xae08) would free it with
     * its timers/BHs/threads still live (NOTES 10ad) */
    dc->hotpluggable = false;
    device_class_set_legacy_reset(dc, vmmdev_reset);
    device_class_set_props(dc, vmmdev_props);
    object_class_property_add_str(klass, "shfl-stats", vmmdev_get_shfl_stats, NULL);
    set_bit(DEVICE_CATEGORY_MISC, dc->categories);
}

static const TypeInfo vmmdev_types[] = {
    {
        .name          = TYPE_VMMDEV,
        .parent        = TYPE_PCI_DEVICE,
        .instance_size = sizeof(VMMDevState),
        .class_init    = vmmdev_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_CONVENTIONAL_PCI_DEVICE },
            { },
        },
    },
};

DEFINE_TYPES(vmmdev_types)
