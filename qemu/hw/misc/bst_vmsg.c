/*
 * SPDX-License-Identifier: GPL-2.0-or-later
 *
 * bstvmsg - BlueStacks HvA virtual 'vmessage' PCI device.
 *
 * Guest kernel driver: initramfs_x/boot/bstmods/bstvmsg.ko
 *   PCI vendor 0xB574, device 0x1000, class 0x0000, INTx, shared IRQ.
 * Guest userspace client: /boot/bin/bstconf opens /dev/bstvmsg with the
 * service token 'hcal' (see REA_BSTCONF.md - full protocol from disassembly).
 *
 * Register map (BAR0, MMIO, 0x1000 bytes, dword file):
 *   +0x00  RO  maxConnections (probe reads it from BAR1+0x00 actually)
 *   +0x10  WO  channel reset (probe writes 0)                    - ignored
 *   +0x18  WO  service attach: 4CC 'hcal'/'inp'/...; the device allocates
 *              a cid and latches the per-cid shm header fields synchronously
 *   +0x20  WO  disconnect(cid)
 *   +0x28  WO  guest ISR "pending clear"                        - ignored
 *   +0x30  WO  process-request(cid); handled synchronously
 *
 * Shared memory (BAR1, RAM-backed, 0x100000):
 *  header dword fields (rewritten at every attach):
 *   +0x00  u32 maxConnections    (8)
 *   +0x04  u32 assigned cid      (0 <= cid < max, kernel panics otherwise)
 *   +0x08  u32 guestOff - in-area absolute bar1 offset
 *   +0x0c  u32 hostOff  - out-area absolute bar1 offset
 *   +0x10  u32 inSize   (0x1000; the guest->host request window)
 *   +0x14  u32 outSize  (0x10000; the host->guest response window)
 *   +0x18  u32 pollOff  - absolute bar1 offset of the per-cid poll word
 *   +0x1c  u32 served-cid (ISR push path; unused for bstconf)
 *  slots: slot_base(cid) = 0x1000 + cid * 0x11100
 *     in area   [slot_base, slot_base+0x1000)
 *     out area  [slot_base+0x1000, slot_base+0x11000)
 *     poll word [slot_base+0x11000)
 *  BAR1 total: 0x1000 header slot 0 base = 0x1000, last slot ends at
 *  0x1000 + 8*0x11100 = 0x89800 <= 0x100000 OK.
 *
 * Request/response wire format (all little-endian; no bswap anywhere):
 *  request  (guest writes at slot guestOff): u32 method; u32 msglen;
 *            u32 bufLen; u32 bufLen2; u32 tail  (method 1 = GetProps)
 *  response (host writes at slot hostOff):   bufLen bytes of payload, then
 *            u32 outWritten at out + bufLen, u32 result at out + bufLen + 4.
 *  poll word must be 0 by the time the process-request ioctl reads it.
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "qom/object.h"
#include "system/memory.h"
#include "ui/input.h"
#include "system/system.h"
#include "hw/misc/gr_render.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/qdev-properties-system.h"
#include "chardev/char-fe.h"
#include "qemu/timer.h"
#include "qemu/main-loop.h"
#include "ost_chan_auth.h"
#include "ost_gcal_typed.h"

#define TYPE_BST_VMSG "bstvmsg"
OBJECT_DECLARE_SIMPLE_TYPE(BstVmsgState, BST_VMSG)

#define BST_VMSG_BAR0_SIZE      0x1000
#define BST_VMSG_BAR1_SIZE      0x800000  /* p72: 8 slots x 0x81000 */

#define VMSG_SHM_MAX            0x00
#define VMSG_SHM_CID            0x04
#define VMSG_SHM_GUEST_OFF      0x08
#define VMSG_SHM_HOST_OFF       0x0c
#define VMSG_SHM_PARA1          0x10
#define VMSG_SHM_PARA2          0x14
#define VMSG_SHM_PENDING_OFF    0x18
#define VMSG_SHM_IRQ_PENDING    0x1c

#define VMSG_MAX_CONNECTIONS    8
#define VMSG_IN_SIZE            0x40000u  /* p72: was 4K; installed-apps sync (hcallSyncInstalledAppsRpc) needs more, xdbgBreak otherwise */
#define VMSG_OUT_SIZE           0x40000u
#define VMSG_IN_ALIGN           VMSG_IN_SIZE
/* Every slot offset (guest_off/host_off/poll_off) MUST be page-aligned:
 * the guest kernel's remap_pfn_range() uses (bar1_phys + guest_off) >> 12,
 * which truncates non-aligned offsets and shifts the guest's window.
 * stride = 0x1000 (in) + 0x10000 (out) + 0x1000 (poll page) = 0x12000. */
#define VMSG_SLOT_STRIDE        (VMSG_IN_ALIGN + VMSG_OUT_SIZE + 0x1000u)
#define VMSG_SLOT_BASE(cid)     (0x1000u + (cid) * VMSG_SLOT_STRIDE)

typedef struct BstVmsgConn {
    uint32_t guest_off;
    uint32_t host_off;
    uint32_t poll_off;
    uint32_t in_size;
    uint32_t out_size;
    uint32_t service_id;
    uint8_t in_use;
} BstVmsgConn;

/* Phase-68 host->guest push (bstinput "inp" session), dev/NOTES.md 10e:
 * guest ISR reads the cid at shm+0x1c, clears the line via BAR0+0x28,
 * runs cb(cid, shm+host_off) and acks with BAR0+0x38 = cid. One message
 * in flight at a time (a second IRQ before the ack corrupts its list). */
#define VMSG_INP_SID            0x00706e69u     /* "inp" */
#define VMSG_GCAL_SID           0x6c616367u     /* "gcal": host->guest calls */
#define VMSG_PUSH_SLOTS         64
#define VMSG_PUSH_MAX           132             /* touch frame = largest */
#define VMSG_TOUCH_SLOTS        16
#define VMSG_HOTKEYS            32      /* player shortcuts the front-end may register */
#define VMSG_GCAL_SLOTS         32
#define VMSG_TZ_MAX             64      /* IANA zone id, with NUL */
#define VMSG_GCAL_WORDS         16      /* opcode, length, up to 14 arguments */
#define VMSG_GCAL_MAX           0x1000  /* the guest copies exactly 4 KiB of a gcal message */

/* Shared clipboard (docs/re/clipboard_spec.md): gcall 0x3f9 SetClipboardText host->guest,
 * hcall 18 SetClipboardText guest->host. clip_mode bits, set by the front-end ("clipmode"). */
#define VMSG_CLIP_TO_GUEST      1
#define VMSG_CLIP_TO_HOST       2
#define VMSG_CLIP_GUEST_MAX     4000u           /* HD-Player's cut; message = 13 + len <= 0x1000 */
#define VMSG_CLIP_HOST_MAX      0x100000u       /* longest guest text forwarded (modified UTF-8) */
#define VMSG_OUTQ_MAX           0x100000u       /* pending control-line bytes to the front-end before drops */
#define VMSG_INBUF_SIZE         8192            /* one controls line; longer ones are dropped */
#define VMSG_TOUCH_NONE         0x7fffffffu

/* Gamepad passthrough (docs/re/gamepad_spec.md): bstinput type 3, 20 bytes
 * {3, kind, code, value, slot}. The guest creates a "BlueStacks Virtual Gamepad[N]"
 * input device per slot; a slot above 3 is out of bounds in the guest and a second
 * create for a live slot leaks a device, so both are guarded here. */
#define VMSG_GP_SLOTS           4
#define VMSG_GP_LEN             20
#define VMSG_GP_KEY             0
#define VMSG_GP_ABS             1
#define VMSG_GP_DEV             2
#define VMSG_GP_VALS            24      /* 16 keys 0x130..0x13f, then 8 axes (bst_vmsg_gp_idx) */
#define VMSG_GP_SETTLE_MS       1000    /* after "inp" attaches: let bstinput register its callback */
#define VMSG_PUSH_AXIS_LIMIT    48      /* axis updates leave room in the queue for keys */

typedef struct BstVmsgState {
    PCIDevice parent_obj;

    MemoryRegion bar0;
    MemoryRegion bar1;
    char shm_name[64];

    uint32_t max_connections;
    BstVmsgConn conn[VMSG_MAX_CONNECTIONS];
    uint8_t *shm;

    /* Phase-68 push queue + touch state */
    uint8_t pushq[VMSG_PUSH_SLOTS][VMSG_PUSH_MAX];
    uint32_t pushlen[VMSG_PUSH_SLOTS];
    bool pushmove[VMSG_PUSH_SLOTS];
    uint32_t pushaxis[VMSG_PUSH_SLOTS];  /* gamepad axis tag (slot, code) or 0 */
    unsigned qh, qt, pushes, drops;
    bool push_busy;
    /* the IRQ slot (shm+0x1c) is shared by pushes and gcal completions: busy from
     * raising the line until the guest's hard ISR clears it (BAR0+0x28) */
    bool irq_busy;
    /* gcal (host->guest calls, HD-Player gcall/Gcall.cpp): the guest parks a method-0
     * request; a host call completes it with the message in the out window. Calls come
     * from the controls channel (Tilt: accelerometer 0x3fc, NativeCursor: mouse 0x3fd). */
    int gcal_wait;                  /* cid of the parked request, -1 = none */
    uint8_t gq[VMSG_GCAL_SLOTS][VMSG_GCAL_MAX];     /* little-endian message bytes */
    uint32_t gq_len[VMSG_GCAL_SLOTS];
    unsigned gq_h, gq_t;
    QemuInputHandlerState *ihs;
    Notifier init_done;
    int tx, ty;
    int vx, vy;                     /* the last absolute point as the UI sent it */
    bool tdown, tdirty;

    /* game controls (docs/keymapping_plan.md): contacts 1..15 injected by the
     * front-end's key mapping engine over the "input" chardev; contact 0 stays the
     * host pointer. Frames carry every contact (type 2) or every active slot (type 5). */
    CharFrontend input;
    bool input_open;                /* connected AND authenticated: lines flow both ways */
    bool input_conn;                /* connected, waiting for "auth <token>" (NOTES 10af.4) */
    char *tokenfile;
    char *token;                    /* NULL: no tokenfile given, the channel is open to all */
    QEMUTimer *auth_timer;          /* drops a connection that does not authenticate */
    char inbuf[VMSG_INBUF_SIZE];
    unsigned inlen;
    bool inover;                    /* the current line outgrew inbuf: dropped at its newline */
    unsigned clip_mode;             /* VMSG_CLIP_*; 0 until the front-end says (and when it leaves) */
    /* output to the front-end: lines are queued whole and written as the socket takes them
     * (a non-blocking write may be short; the clipboard's lines are far above a packet) */
    GString *outq;                  /* control lines, then at most one "C" line in flight */
    size_t outq_pos;
    size_t clip_end;                /* outq offset where the in-flight "C" line ends (0 = none) */
    char *clip_pend;                /* the newest unsent "C <base64>\n" line, one at most */
    size_t clip_pend_len;
    guint outq_tag;
    int64_t clip_log_ns;            /* rate limit of the hcall 18 log line */
    struct { bool down; uint32_t x, y; } syn[VMSG_TOUCH_SLOTS];
    bool syn_dirty;
    bool prev_down[VMSG_TOUCH_SLOTS];
    /* gamepad passthrough: slots the front-end wants / that exist in the guest */
    uint8_t gp_want, gp_live;       /* gp_live: the create is queued/delivered (and no destroy is) */
    int32_t gp_val[VMSG_GP_SLOTS][VMSG_GP_VALS];    /* last value the front-end asked for */
    int32_t gp_sent[VMSG_GP_SLOTS][VMSG_GP_VALS];   /* last value queued for the guest */
    uint32_t gp_dirty[VMSG_GP_SLOTS];               /* val != sent: a drop to retry from the flush */
    bool gp_flushing;
    bool gp_ready;                  /* "inp" attached and settled: devices may be created */
    QEMUTimer *gp_timer;
    bool gp_native;                 /* last hcall 22 SetAppConfigDbParams, for the front-end */
    char gp_native_pkg[160];
    uint64_t capkeys[12];           /* evdev codes 0..767 the front-end maps */
    unsigned capbtn;                /* OST_BTN_* */
    uint16_t hotkeys[VMSG_HOTKEYS];  /* player shortcuts: mods << 10 | evdev ("hot" line) */
    unsigned nhot;

    /* host props served to the guest's bstconf (GetProps) */
    char *props;            /* extra 'k=v;k=v' (later lines win) */
    char *propsfile;        /* extra props file, one k=v per line */
    bool touch_mt;          /* Phase-80: bstinput type-5 multi-touch (kernel 5.x images) */
    GString *props_text;
    unsigned reqlog;
    bool gcal_parked_logged;
    bool devmode_logged;
    /* host time zone (front-end line "zone <IANA id>"), for hcall 5 GetTimeInfo and gcall 0x3fe */
    char host_tz[VMSG_TZ_MAX];
    bool tz_unanswered;             /* hcall 5 came before the front-end sent a zone */
    uint32_t gcal_max;              /* highest gcallDecode opcode of this image ("gmax") */
    uint64_t hc_logged[2];          /* methods already named once in the log (default answer) */
} BstVmsgState;

/* identity/config text bstconf serves (REA_BSTCONF.md 6). No spaces around
 * '=': bstsetconf.awk maps 'bst.android.id' -> exported BST_ANDROID_ID
 * (toupper + gsub dots->underscore, spaces in names would break it). */
static const char bst_vmsg_props_text[] =
    "bst.android.id=bfd0e87474aa4028\n"
    "bst.serialno=cge1f98585bb\n"
    "bst.imei_id=531090189194022\n"
    "bst.device_hash=0503010A090A0108090B090E0A0C0209\n"
    "bst.sim_issuer_id=221\n"
    "bst.sim_suffix=134261319\n"
    "bst.subscriber_id=410134261319\n"
    "bst.wifi_mac_addr=31:A9:A1:89:B9:EA\n"
    "bst.bssid_mac_addr=1A:9A:18:9B:9E:AC\n"
    "bst.bluetooth_addr=64:2B:0B:29:0C:0F\n"
    "bst.device_carrier_code=310_260\n"
    /* adbd gate (_bst_allow_adb_cmd): >0 allows every shell/sync/exec service;
     * real BlueStacks gets it from bluestacks.conf (Settings > Enable ADB). */
    "bst.enable_adb_access=1\n"
    /* BstFilterAppsService rejects every /data/downloads/.config.db rule
     * (NumberFormatException) without these; abi_list enables ARM translation.
     * Full HD-Player set: propsfile= from dev/tools/bstprops.py. */
    "bst.oem=nxt\n"
    "bst.version=5.21.550.1031\n"
    "bst.country=US\n"
    "bst.locale=en-US\n"
    "bst.abi_list=x86,x64,arm,arm64\n"
    "bst.instance=Pie64\n";

/* hcal method names (docs/re/hcalls_spec.md): logged instead of payloads */
static const char *const bst_hcall_names[72] = {
    [1] = "GetProps", "InitInputDebuggingStatus", "InitImeStatus", "InitVolume", "GetTimeInfo",
    "SyncInstalledApps", "OnOrientationChanged", "OnImeChanged", "OnTextEditModeChanged",
    "OnActivityDisplayed", "OnScreenshotSaved", "OnLocaleChanged", "OnAppInstalled",
    "OnAppUninstalled", "ExportFiles", "StartImportFiles", "StartExportFiles", "SetClipboardText",
    "OnVolumeChanged", "OnGoogleLoginCompleted", "OnBluestacksLoginCompleted",
    "SetAppConfigDbParams", "GoogleAccountListUpdated", "IsAppLaunchAllowed",
    "OnCursorLocationChanged", "OpenUrl", "CreateDesktopShortcut", "SetGoogleAdId", "LaunchBsx",
    "OnVibrate", "AvailableNowggAccounts", "OnNowggAccountAdded", "OnNowggAccountRemoved",
    "OnSetDeviceProfileCompleted", "OnSetLocaleCompleted", "OnRootDeviceCompleted",
    "OnEnableInputDebuggingCompleted", "OnInstallApkCompleted", "OnUninstallAppCompleted",
    "OnLaunchActivityCompleted", "OnEnableAdbCompleted", "OnClearAppDataCompleted",
    "OnImportFilesCompleted", "OnAppNotificationReceived", "SetUsageStatsUpdateInterval",
    "OnConsoleModeStateChanged", "CreatorsStudioEffectControl", "OnAffiliateTrackingCompleted",
    "OnStopAppCompleted", "SetMouseAction", "UpdateQuestRules", "OnDifferentImagePkgClicked",
    "OnWalletMessage", "OnCustomAppOrientationCompleted", "ScreenRecordingStarted",
    "ConfigVDNoFlush", "OnAdsInfoClick", "HandleCustomIAP", "RemoveBootLoadingScreen",
    "InterstitialAdCompleted", "OnNowbuxUpdated", "CommonCommand", "OnIAPCompleted", "UnzipFile",
    "AllowInstallApkGameCenter", "OnNowggSigninClicked", "OnDataCheck", "GetDeveloperMode",
    "OnUiDumpCompleted", "AgentFileTransferCompleted", "OnReLaunchActivityCompleted",
};

/* OST_HCALL_DEBUG_PAYLOADS=1 logs guest payload bytes (the first words of every hcall and a
 * printable dump of the unhandled ones). SENSITIVE: payloads carry the signed-in Google
 * account, installed apps, notification text... Off by default; never for hcall 18/28
 * (clipboard, ad id). */
static bool bst_hcall_debug_payloads(void)
{
    static int on = -1;
    if (on < 0) {
        const char *v = getenv("OST_HCALL_DEBUG_PAYLOADS");
        on = v && v[0] && strcmp(v, "0") != 0;
    }
    return on;
}

/* hcalls whose payload is never printed, debug switch or not: clipboard, ad id, account e-mails */
static bool bst_hcall_secret(uint32_t m)
{
    return m == 18 || m == 20 || m == 23 || m == 28 || m == 32 || m == 33;
}

static const char *bst_hcall_name(uint32_t m)
{
    return (m < ARRAY_SIZE(bst_hcall_names) && bst_hcall_names[m]) ? bst_hcall_names[m] : "?";
}

static BstVmsgConn *bst_vmsg_get_conn(BstVmsgState *s, uint32_t cid)
{
    if (cid >= s->max_connections || !s->conn[cid].in_use) {
        return NULL;
    }
    return &s->conn[cid];
}

/* write the next host call into a gcal out window; false = nothing to send.
 * A message is {u32 opcode, u32 length in bytes (header included), ...}, as HD-Player's
 * GcallEnc.cpp writes them and libgcall_jni gcallDecode reads them. The guest copies the
 * first 0x1000 bytes of the window, so no message is longer. */
static bool bst_vmsg_gcal_fill(BstVmsgState *s, uint8_t *out, uint32_t out_size)
{
    if (s->gq_h == s->gq_t) {
        return false;
    }
    unsigned i = s->gq_h++ % VMSG_GCAL_SLOTS;
    assert(s->gq_len[i] <= VMSG_GCAL_MAX && s->gq_len[i] <= out_size);
    memcpy(out, s->gq[i], s->gq_len[i]);
    return true;
}

static bool gcal_is_move(const uint8_t *m, uint32_t len)
{
    /* gcallSendMouseDataRpc, action 0 = move */
    return len >= 12 && ldl_le_p(m) == 0x3fd && ldl_le_p(m + 8) == 0;
}

/* queue a host call message; the latest accelerometer value, the latest clipboard text and
 * consecutive mouse moves replace the queued ones */
static bool bst_vmsg_gcal_queue_msg(BstVmsgState *s, const uint8_t *m, uint32_t len)
{
    if (len < 8 || len > VMSG_GCAL_MAX) {
        return false;
    }
    uint32_t op = ldl_le_p(m);
    for (unsigned i = s->gq_h; i != s->gq_t; i++) {
        unsigned k = i % VMSG_GCAL_SLOTS;
        uint32_t qop = ldl_le_p(s->gq[k]);
        if ((op == 0x3fc && qop == 0x3fc) || (op == 0x3f9 && qop == 0x3f9) ||
            (op == 0x3ed && qop == 0x3ed) || (op == 0x3fe && qop == 0x3fe) ||
            (gcal_is_move(m, len) && gcal_is_move(s->gq[k], s->gq_len[k]) &&
             i + 1 == s->gq_t)) {
            memcpy(s->gq[k], m, len);
            s->gq_len[k] = len;
            return true;
        }
    }
    if (s->gq_t - s->gq_h >= VMSG_GCAL_SLOTS) {
        /* full: drop the oldest call of a kind that is a state or a stream (mouse, accelerometer,
         * rotation, time sync, pointer flags). Never the clipboard text (the front-end believes
         * the guest has it) and never a request with a completion (install, launch, locale,
         * agent...): when only those are queued the new one is refused instead. The same
         * holds the other way round: a state call (rotation, mouse button, accelerometer) can be
         * refused while the queue is full of requests, and when nothing but button calls is
         * queued the oldest one goes, which can drop a mouse press or release (pre-existing). */
        unsigned d = s->gq_h;
        /* motion first (accelerometer values, mouse moves: the next one replaces them anyway),
         * so a queued button press/release or rotation survives; then any other state call */
        while (d != s->gq_t &&
               !(ldl_le_p(s->gq[d % VMSG_GCAL_SLOTS]) == 0x3fc ||
                 gcal_is_move(s->gq[d % VMSG_GCAL_SLOTS], s->gq_len[d % VMSG_GCAL_SLOTS]))) {
            d++;
        }
        if (d == s->gq_t) {
            d = s->gq_h;
            while (d != s->gq_t && !ost_g_op_allowed(ldl_le_p(s->gq[d % VMSG_GCAL_SLOTS]))) {
                d++;
            }
        }
        if (d == s->gq_t) {
            return false;
        }
        for (unsigned k = d - s->gq_h; k > 0; k--, d--) {   /* wrap-safe count */
            /* keep order: move the kept head up one */
            memcpy(s->gq[d % VMSG_GCAL_SLOTS], s->gq[(d - 1) % VMSG_GCAL_SLOTS],
                   VMSG_GCAL_MAX);
            s->gq_len[d % VMSG_GCAL_SLOTS] = s->gq_len[(d - 1) % VMSG_GCAL_SLOTS];
        }
        s->gq_h++;
    }
    unsigned k = s->gq_t++ % VMSG_GCAL_SLOTS;
    memcpy(s->gq[k], m, len);
    s->gq_len[k] = len;
    return true;
}

/* queue a call made of integers: {opcode, 4 * (n + 1), args...} */
static void bst_vmsg_gcal_queue(BstVmsgState *s, const uint32_t *args, unsigned n)
{
    uint8_t m[4 * VMSG_GCAL_WORDS];

    stl_le_p(m, args[0]);
    stl_le_p(m + 4, 4 * (n + 1));
    for (unsigned i = 1; i < n; i++) {
        stl_le_p(m + 4 * (i + 1), args[i]);
    }
    bst_vmsg_gcal_queue_msg(s, m, 4 * (n + 1));
}

/* gcallSetClipboardTextRpc: {0x3f9, 13 + len, len + 1, text, NUL}; false = too long */
static bool bst_vmsg_gcal_queue_clip(BstVmsgState *s, const uint8_t *txt, size_t len)
{
    if (len == 0 || len > VMSG_CLIP_GUEST_MAX || 13 + len > VMSG_GCAL_MAX) {
        return false;
    }
    uint8_t m[VMSG_GCAL_MAX];
    stl_le_p(m, 0x3f9);
    stl_le_p(m + 4, (uint32_t)(13 + len));
    stl_le_p(m + 8, (uint32_t)(len + 1));
    memcpy(m + 12, txt, len);
    m[12 + len] = 0;
    return bst_vmsg_gcal_queue_msg(s, m, (uint32_t)(13 + len));
}

/* complete the parked gcal request if there is a call to send and the IRQ slot is free
 * (vmsgCompleteRequest: status 0 in the poll word, then the IRQ names the cid; the guest
 * ISR wakes that connection's waitqueue, there is no 0x38 ack) */
static void bst_vmsg_gcal_kick(BstVmsgState *s)
{
    int cid = s->gcal_wait;
    if (cid < 0 || s->irq_busy || s->gq_h == s->gq_t) {
        return;
    }
    BstVmsgConn *c = &s->conn[cid];
    s->gcal_wait = -1;
    if (!c->in_use || c->service_id != VMSG_GCAL_SID) {
        return;
    }
    bst_vmsg_gcal_fill(s, s->shm + c->host_off, c->out_size);
    stl_le_p(s->shm + c->poll_off, 0);
    stl_le_p(s->shm + VMSG_SHM_IRQ_PENDING, (uint32_t)cid);
    s->irq_busy = true;
    pci_set_irq(PCI_DEVICE(s), 1);
}

static void ost_out_clip(BstVmsgState *s, const uint8_t *txt, size_t len);
static void ost_out_line(BstVmsgState *s, const char *a, const char *b);

/* gcall 0x3fe SynchronizeTime (docs/re/gcal_commands_spec.md 3.3): Nougat/Pie/Rvc take no
 * arguments and the guest asks back with hcall 5; Tiramisu takes {u64 msecs UTC, zone} and
 * needs a zone (nothing is sent before the front-end gave one) */
static void bst_vmsg_sync_time(BstVmsgState *s)
{
    if (s->gcal_max >= 0x41b) {
        uint8_t m[0x14 + VMSG_TZ_MAX];
        size_t n = strlen(s->host_tz) + 1;

        if (n < 2) {
            return;
        }
        stl_le_p(m, 0x3fe);
        stl_le_p(m + 4, (uint32_t)(0x14 + n));
        stq_le_p(m + 8, (uint64_t)(g_get_real_time() / 1000));
        stl_le_p(m + 0x10, (uint32_t)n);
        memcpy(m + 0x14, s->host_tz, n);
        bst_vmsg_gcal_queue_msg(s, m, (uint32_t)(0x14 + n));
    } else {
        uint32_t w[2] = { 0x3fe, 0 };
        bst_vmsg_gcal_queue(s, w, 1);
    }
    bst_vmsg_gcal_kick(s);
}

/* Guest calls whose result or request the front-end wants, forwarded as "H <id> <base64 of
 * the message after its 8-byte header>" (a longer one goes as "H <id> -", 4 KiB cap). The front-end parses them; they are
 * never logged here. 26 OpenUrl (the front-end asks the user first), the completions of the
 * gcalls it sends: 30 OnVibrate (pad rumble, NOTES 10ai.2), 35 locale, 38 install, 39 uninstall, 40 launch, 42 clear data, 49 stop,
 * 54 custom orientation, 62 CommonCommand (code 10 only), 69 UI dump, 70 agent file
 * transfer, 71 relaunch. */
static bool bst_hcall_forwarded(uint32_t method)
{
    switch (method) {
    case 26: case 30: case 35: case 38: case 39: case 40: case 42: case 49: case 54:
    case 62: case 69: case 70: case 71:
        return true;
    }
    return false;
}

static void bst_hcall_forward(BstVmsgState *s, uint32_t method, const uint8_t *in)
{
    uint8_t m[4096];
    uint32_t ml = ldl_le_p(in + 4);                 /* the window is guest memory: read once */
    uint32_t n;
    gchar *b64, *head;

    if (!s->input_open || ml < 8 || ml > VMSG_IN_SIZE) {
        return;
    }
    n = MIN(ml - 8, (uint32_t)sizeof(m));
    memcpy(m, in + 8, n);
    if (ml - 8 > n) {                   /* too long to forward whole: the front-end fails fast */
        gchar *h = g_strdup_printf("H %u -", method);
        ost_out_line(s, h, NULL);
        g_free(h);
        return;
    }
    if (method == 62 && (n < 4 || ldl_le_p(m) != 10)) {
        return;
    }
    b64 = g_base64_encode(m, n);
    head = g_strdup_printf("H %u ", method);
    ost_out_line(s, head, b64);
    g_free(head);
    g_free(b64);
}

static void bst_vmsg_process_request(BstVmsgState *s, BstVmsgConn *c)
{
    uint8_t *in;
    uint8_t *out;
    uint32_t method;
    uint32_t buf_len;
    uint32_t resp_len;
    size_t props_len = s->props_text->len;

    if (c->guest_off + VMSG_IN_SIZE > BST_VMSG_BAR1_SIZE ||
        c->host_off + c->out_size > BST_VMSG_BAR1_SIZE) {
        return;
    }

    in = s->shm + c->guest_off;
    out = s->shm + c->host_off;
    method = ldl_le_p(in + 0x00);
    buf_len = ldl_le_p(in + 0x08);

    /* Phase-76: on 'gcal' (BstCommandProcessor's host->guest call channel)
     * method 0 = "wait for the next host call". HD-Player keeps it pending
     * until it has a call; answering at once made the guest spin (about two
     * vCPUs in BstCommandProcessor + logd: "gcallDecode: invalid opcode: 0").
     * Poll word 1 = pending: bstvmsg.ko vmsgIoctlProcessRequest sleeps on the
     * connection's waitqueue until an IRQ names this cid (vmsgIsr). We have
     * no host calls to deliver, so it simply stays parked.              */
    if (method == 0 && c->service_id == VMSG_GCAL_SID) {
        if (!s->gcal_parked_logged) {
            s->gcal_parked_logged = true;
            fprintf(stderr, "[bstvmsg] gcal cid=%u: wait-for-host-call parked\n",
                    (unsigned)(c - s->conn));
        }
        if (bst_vmsg_gcal_fill(s, out, c->out_size)) {
            stl_le_p(s->shm + c->poll_off, 0);  /* the ioctl returns without sleeping */
        } else {
            s->gcal_wait = (int)(c - s->conn);
            stl_le_p(s->shm + c->poll_off, 1);
        }
        return;
    }

    /* Privacy: only the method id, its name and the lengths are logged. The payload words
     * (the generic line used to print in+0x0c / in+0x10) can carry an e-mail address, an ad
     * id or the first bytes of the clipboard; they are printed only with
     * OST_HCALL_DEBUG_PAYLOADS=1, and never for 18, 20, 23, 28, 32, 33 (clipboard, ad id, account e-mails). */
    if (method != 18 && (method != 0 || s->reqlog < 20)) {
        s->reqlog += (method == 0);
        fprintf(stderr, "[bstvmsg] processRequest cid=%u goff=0x%x hoff=0x%x "
            "method=%u (%s) msglen=%u bufLen=%u", c - s->conn,
            c->guest_off, c->host_off, method, bst_hcall_name(method),
            ldl_le_p(in + 0x04), buf_len);
        if (bst_hcall_debug_payloads() && !bst_hcall_secret(method)) {
            fprintf(stderr, " d3=%u tail=%u", ldl_le_p(in + 0x0c), ldl_le_p(in + 0x10));
        }
        fputc(0x0a, stderr);
    }

    if (method == 24) {
        /* hcallIsAppLaunchAllowedRpc (libhostcall_jni 0x15ea0): request
         * [24][msglen][strlen+1][package\0][u8 flag]; the guest reads the
         * FIRST BYTE of the out window, non-zero = allowed. Unhandled, the
         * answer was whatever byte 0 held from an earlier reply, so launches
         * from the launcher broke once hcal 7 wrote 0 there (Phase 77). */
        stl_le_p(out + 0, 1);
    } else if (method == 22) {
        /* hcallSetAppConfigDbParamsRpc: the guest's per-app config.db rules for the app that
         * just came to the front (docs/re/gamepad_spec.md 4.1):
         * [22][msglen][P][package, P bytes with NUL][macrosDisabled][showFeedbackPopup]
         * [S][mouseCursorStyle, S bytes][nativeGamepad], every flag a u32. HD-Player's
         * handler returns normally; the answer is u32 0 at the start of the out window
         * (also at +bufLen like 44) instead of the old reject, which left a stale word
         * there. The window is guest memory that can change under us: the message is copied
         * once and only the copy is validated and used. */
        uint8_t m[0x100];
        uint32_t ml, P, S;
        bool ok;

        memcpy(m, in, sizeof(m));
        ml = ldl_le_p(m + 0x04);
        P = ldl_le_p(m + 0x08);
        ok = P >= 2 && P <= 150 && ml <= sizeof(m) && 0x18 + P + 4 <= ml;
        if (ok) {
            S = ldl_le_p(m + 0x14 + P);
            ok = S <= 64 && (uint64_t)0x18 + P + S + 4 <= (uint64_t)ml;
            if (ok) {
                char pkg[152];
                bool native = (ldl_le_p(m + 0x18 + P + S) & 0xff) != 0;
                bool valid = m[0x0c + P - 1] == 0;

                memcpy(pkg, m + 0x0c, P);
                valid = valid && strlen(pkg) == P - 1;
                for (uint32_t i = 0; valid && i + 1 < P; i++) {
                    valid = g_ascii_isalnum(pkg[i]) || pkg[i] == '.' || pkg[i] == '_';
                }
                if (valid && (native != s->gp_native ||
                              strcmp(pkg, s->gp_native_pkg))) {
                    s->gp_native = native;
                    g_strlcpy(s->gp_native_pkg, pkg, sizeof(s->gp_native_pkg));
                    fprintf(stderr, "[bstvmsg] hcal 22 SetAppConfigDbParams package=%s "
                            "nativeGamepad=%d\n", s->gp_native_pkg, native);
                    ost_input_printf("N %d %s", native, s->gp_native_pkg);
                }
            }
        }
        stl_le_p(out + 0, 0);
        if (c->out_size >= 8 && buf_len <= c->out_size - 8) {
            stl_le_p(out + buf_len, 0);
            stl_le_p(out + buf_len + 4, 0);
        }
    } else if (method == 18) {
        /* hcallSetClipboardTextRpc, from system_server's ClipboardService hook for a clip
         * whose label isn't "simpleText": [18][13+len][len+1][text, NUL] in modified UTF-8
         * (docs/re/clipboard_spec.md 2). The window is guest memory that can change under us:
         * the lengths are read once, the text is copied once, and only the copy is used. The
         * text is never logged. Reply: u32 0 at out+0, like hcall 22/44. */
        uint32_t ml = MIN(ldl_le_p(in + 0x04), VMSG_IN_SIZE);
        uint32_t n = ldl_le_p(in + 0x08);
        size_t len = 0;

        if (n >= 2 && n <= VMSG_CLIP_HOST_MAX + 1 && n <= VMSG_IN_SIZE - 12 &&
            ml >= 12 && n <= ml - 12) {
            uint8_t *t = g_malloc(n);
            memcpy(t, in + 0x0c, n);
            len = strnlen((char *)t, n);
            int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            if (now - s->clip_log_ns >= 1000000000LL) {      /* at most one line a second */
                s->clip_log_ns = now;
                fprintf(stderr, "[bstvmsg] hcal 18 SetClipboardText len=%zu%s\n", len,
                        (len && (s->clip_mode & VMSG_CLIP_TO_HOST)) ? "" : " (not forwarded)");
            }
            if (len && (s->clip_mode & VMSG_CLIP_TO_HOST)) {
                ost_out_clip(s, t, len);
            }
            g_free(t);
        } else {
            int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
            if (now - s->clip_log_ns >= 1000000000LL) {
                s->clip_log_ns = now;
                fprintf(stderr, "[bstvmsg] hcal 18 SetClipboardText refused: n=%u msglen=%u\n",
                        n, ml);
            }
        }
        stl_le_p(out + 0, 0);
        if (c->out_size >= 8 && buf_len <= c->out_size - 8) {
            stl_le_p(out + buf_len, 0);
            stl_le_p(out + buf_len + 4, 0);
        }
    } else if (method == 68) {
        /* Phase-83: Android 13's BlueStacks su ("isDeveloperMode") asks the
         * host over /dev/bstvmsg before granting root (no payload, bufLen 0;
         * first u32 of the out window, non-zero = developer mode / root on).
         * Unanswered, out+0 held a stale 0 and su silently refused. Follow
         * the instance's bst.enable_root_access prop like the older images'
         * su does (off for Magisk-rooted instances). */
        bool root = strstr(s->props_text->str, "bst.enable_root_access=1") != NULL;
        if (!s->devmode_logged) {
            s->devmode_logged = true;
            fprintf(stderr, "[bstvmsg] hcal 68 isDeveloperMode -> %d\n", root);
        }
        stl_le_p(out + 0, root ? 1 : 0);
        stl_le_p(out + 4, 0);           /* status: the guest wants value == 1 AND status == 0 */
    } else if (method == 5) {
        /* hcallGetTimeInfoRpc (docs/re/hcalls_spec.md 2, 4.2). Nougat/Pie/Rvc:
         * [5][0x14][8][tzlen][tzlen]; reply u64 UTC msecs at out+0, the IANA zone at out+8
         * (tzlen bytes), status at out+8+tzlen. The guest sets its clock and zone when status
         * is 0 and the time non-zero, so a failure answers status 1 and time 0 (what a stale
         * window used to decide by chance). Tiramisu: [5][8], status at out+0; the time
         * then arrives as gcall 0x3fe. */
        uint8_t m[0x14];
        uint32_t ml, a, tzlen;

        memcpy(m, in, sizeof(m));
        ml = ldl_le_p(m + 4);
        a = ldl_le_p(m + 8);
        tzlen = ldl_le_p(m + 0xc);
        if (ml >= 0x14) {
            size_t zl = strlen(s->host_tz);

            if (a == 8 && tzlen >= 1 && c->out_size >= 16 && tzlen <= c->out_size - 16) {
                memset(out, 0, 8 + (size_t)tzlen + 4);
                if (zl && zl < tzlen) {
                    stq_le_p(out, (uint64_t)(g_get_real_time() / 1000));
                    memcpy(out + 8, s->host_tz, zl);
                } else {
                    s->tz_unanswered = true;
                    stl_le_p(out + 8 + tzlen, 1);   /* no zone: the guest keeps clock and zone */
                }
            } else {
                stl_le_p(out + 0, 0);               /* malformed: time 0, nothing is set */
                stl_le_p(out + 4, 0);
            }
        } else {
            stl_le_p(out + 0, 0);
            s->tz_unanswered = true;
            if (s->host_tz[0]) {
                s->tz_unanswered = false;
                bst_vmsg_sync_time(s);
            }
        }
        if (!(s->hc_logged[0] & (1ull << 5))) {
            s->hc_logged[0] |= 1ull << 5;
            fprintf(stderr, "[bstvmsg] hcal 5 GetTimeInfo: zone %s\n",
                    s->host_tz[0] ? "answered" : "not known yet");
        }
    } else if (method == 7) {
        /* Phase-77: hcallOnOrientationChangedRpc: [7][0xc][rotation 0..3]
         * (the generic "bufLen" slot carries the rotation). Reply: u32 0
         * at out+0 (the guest reads the first u32 of the out window).  */
        uint32_t o = ldl_le_p(in + 0x08);
        fprintf(stderr, "[bstvmsg] hcal OnOrientationChanged rotation=%u\n", o);
        stl_le_p(out + 0, 0);
        stl_le_p(out + 4, 0);
        if (o <= 3) {
            gr_render_set_orientation((int)o);
        }
    } else if (method == 44) {
        /* hcallOnAppNotificationReceivedRpc: an Android notification for the
         * desktop. [44][msglen][len][JSON, len bytes] with JSON
         * {"packageName","appName","contentTitle","contentText",
         *  "mSecsFromEpochUTC",...}. Logged as ONE line, which the player
         * picks up from logs/<name>.qemu.log and shows (notify.py). Control
         * bytes are blanked so the line stays one line; UTF-8 passes through. */
        uint32_t n = MIN(buf_len, (uint32_t)(VMSG_IN_SIZE - 0x0c));
        const uint8_t *j = in + 0x0c;
        GString *line = g_string_sized_new(n + 32);
        while (n && j[n - 1] == 0) {
            n--;
        }
        g_string_append(line, "[bstvmsg] notification ");
        for (uint32_t i = 0; i < n; i++) {
            g_string_append_c(line, j[i] < 0x20 ? ' ' : (char)j[i]);
        }
        g_string_append_c(line, '\n');
        fputs(line->str, stderr);
        fflush(stderr);
        g_string_free(line, TRUE);
        stl_le_p(out + 0, 0);
        if (c->out_size >= 8 && buf_len <= c->out_size - 8) {
            stl_le_p(out + buf_len, 0);
            stl_le_p(out + buf_len + 4, 0);
        }
    } else if (method == 1 && buf_len != 0 && buf_len <= (VMSG_OUT_SIZE - 0x100u)) {
        memset(out, 0, c->out_size);
        resp_len = (uint32_t)MIN(props_len, buf_len);
        memcpy(out, s->props_text->str, resp_len);
        stl_le_p(out + buf_len, resp_len);
        stl_le_p(out + buf_len + 4, 0);
        fprintf(stderr, "[bstvmsg] served GetProps respLen=%u -> hoff 0x%x\n",
                resp_len, c->host_off);
    } else {
        /* every other method: HD-Player's handler returns 0 at out+0 (hcallDecode 0x1402ddf20),
         * and 68 also reads out+4. The old reject wrote at out+bufLen, which for most methods
         * is the first argument and left out+0 stale (that is how IsAppLaunchAllowed and
         * Android 13's su broke). Never write 2 to the poll word: the guest ioctl would fail
         * and xdbgBreak() kills system_server. */
        if (c->out_size >= 8) {
            stl_le_p(out + 0, 0);
            stl_le_p(out + 4, 0);
        }
        if (bst_hcall_forwarded(method)) {
            bst_hcall_forward(s, method, in);
        }
        if (method < 128 && !(s->hc_logged[method / 64] & (1ull << (method % 64)))) {
            s->hc_logged[method / 64] |= 1ull << (method % 64);
            fprintf(stderr, "[bstvmsg] hcal %u (%s) answered 0%s\n", method,
                    bst_hcall_name(method), bst_hcall_forwarded(method) ? ", forwarded" : "");
        }
        if (bst_hcall_debug_payloads() && !bst_hcall_secret(method)) {
            /* OST_HCALL_DEBUG_PAYLOADS: printable payload dump (sensitive) */
            char txt[161];
            uint32_t ml = ldl_le_p(in + 0x04), i, n = 0;
            for (i = 0x14; i < 0x14 + ml && i < VMSG_IN_SIZE && n < 160; i++, n++) {
                uint8_t ch = in[i];
                txt[n] = (ch >= 0x20 && ch < 0x7f) ? (char)ch : '.';
            }
            txt[n] = 0;
            fprintf(stderr, "[bstvmsg]   method=%u payload: %s\n", method, txt);
        }
    }
    /* unblock the waiting guest ioctl */
    stl_le_p(s->shm + c->poll_off, 0);
}

static int bst_vmsg_find_sid(BstVmsgState *s, uint32_t sid)
{
    for (uint32_t i = 0; i < s->max_connections; i++) {
        if (s->conn[i].in_use && s->conn[i].service_id == sid) {
            return (int)i;
        }
    }
    return -1;
}

static void bst_vmsg_gp_flush(BstVmsgState *s);

/* deliver the next queued message if the channel is idle */
static void bst_vmsg_push_kick(BstVmsgState *s)
{
    if (s->push_busy || s->irq_busy || s->qh == s->qt) {
        return;
    }
    int cid = bst_vmsg_find_sid(s, VMSG_INP_SID);
    if (cid < 0) {
        return;                         /* bstinput not attached yet: keep */
    }
    unsigned k = s->qh++ % VMSG_PUSH_SLOTS;
    uint8_t *dst = s->shm + s->conn[cid].host_off;
    memset(dst, 0, 0x100);
    memcpy(dst, s->pushq[k], s->pushlen[k]);
    stl_le_p(s->shm + VMSG_SHM_IRQ_PENDING, (uint32_t)cid);
    s->push_busy = true;
    s->irq_busy = true;
    /* the pop made room: retry gamepad messages that were full-dropped (after the channel is
     * marked busy, so nothing in the flush can pop a second message into dst) */
    bst_vmsg_gp_flush(s);
    s->pushes++;
    if (s->pushes <= 20 || (s->pushes & 0xff) == 0) {
        fprintf(stderr, "[bstvmsg] push #%u cid=%d type=%u x=%u y=%u (q=%u)\n",
                s->pushes, cid, ldl_le_p(dst), ldl_le_p(dst + 4),
                ldl_le_p(dst + 8), s->qt - s->qh);
    }
    pci_set_irq(PCI_DEVICE(s), 1);
}

/* axis_tag != 0: a gamepad axis update, which replaces a queued update of the same
 * (slot, code) as long as only other axis updates sit behind it (so key presses and
 * create/destroy never reorder against it); `limit` caps the queue depth. Returns false
 * when the message was dropped because the queue is full. */
static bool bst_vmsg_enqueue_raw(BstVmsgState *s, const uint8_t *msg, uint32_t len,
                                 bool is_move, uint32_t axis_tag, unsigned limit,
                                 bool count_drop)
{
    if (axis_tag) {
        for (unsigned i = s->qt; i != s->qh; i--) {
            unsigned k = (i - 1) % VMSG_PUSH_SLOTS;
            if (s->pushaxis[k] == axis_tag) {
                memcpy(s->pushq[k], msg, len);
                s->pushlen[k] = len;
                return true;
            }
            if (!s->pushaxis[k]) {
                break;
            }
        }
    }
    /* coalesce consecutive touch moves still waiting in the queue */
    if (is_move && s->qt != s->qh &&
        s->pushmove[(s->qt - 1) % VMSG_PUSH_SLOTS]) {
        unsigned k = (s->qt - 1) % VMSG_PUSH_SLOTS;
        memcpy(s->pushq[k], msg, len);
        s->pushlen[k] = len;
    } else if (s->qt - s->qh >= limit) {
        if (count_drop && (s->drops++ & 0x3f) == 0) {
            fprintf(stderr, "[bstvmsg] push queue full (limit %u): drops=%u\n", limit, s->drops);
        }
        return false;
    } else {
        unsigned k = s->qt++ % VMSG_PUSH_SLOTS;
        memcpy(s->pushq[k], msg, len);
        s->pushlen[k] = len;
        s->pushmove[k] = is_move;
        s->pushaxis[k] = axis_tag;
    }
    return true;
}

static void bst_vmsg_push(BstVmsgState *s, const uint8_t *msg, uint32_t len,
                          bool is_move)
{
    bst_vmsg_enqueue_raw(s, msg, len, is_move, 0, VMSG_PUSH_SLOTS, true);
    bst_vmsg_push_kick(s);
}

/* ---- gamepad passthrough ----
 * The front-end sends changes only and never repeats them, so a message that cannot be
 * queued must not be lost: the last requested value per (slot, key/axis) is kept, and
 * whatever differs from what was queued ("dirty") is retried whenever the push queue has
 * room (bst_vmsg_gp_flush, from push_kick). Create/destroy are state, not events: they
 * change gp_live only when the message really is queued, and are retried the same way, so a
 * drop can neither leak a device (second create) nor leave a pad dead. */

/* value slot of a declared key (0x130..0x13f) or axis; -1 = not accepted */
static int bst_vmsg_gp_idx(uint32_t kind, uint32_t code)
{
    if (kind == VMSG_GP_KEY) {
        return code >= 0x130 && code <= 0x13f ? (int)(code - 0x130) : -1;
    }
    switch (code) {
    case 0: return 16;      /* ABS_X */
    case 1: return 17;      /* ABS_Y */
    case 2: return 18;      /* ABS_Z (right stick X) */
    case 5: return 19;      /* ABS_RZ (right stick Y) */
    case 9: return 20;      /* ABS_GAS */
    case 10: return 21;     /* ABS_BRAKE */
    case 16: return 22;     /* ABS_HAT0X */
    case 17: return 23;     /* ABS_HAT0Y */
    }
    return -1;
}

static void bst_vmsg_gp_idx_split(int i, uint32_t *kind, uint32_t *code)
{
    static const uint8_t axes[8] = {0, 1, 2, 5, 9, 10, 16, 17};

    if (i < 16) {
        *kind = VMSG_GP_KEY;
        *code = 0x130 + i;
    } else {
        *kind = VMSG_GP_ABS;
        *code = axes[i - 16];
    }
}

static bool bst_vmsg_gp_put(BstVmsgState *s, uint32_t kind, uint32_t code,
                            int32_t value, uint32_t slot)
{
    uint8_t m[VMSG_GP_LEN];
    bool axis = kind == VMSG_GP_ABS && code != 16 && code != 17;   /* hat taps must not merge */

    stl_le_p(m + 0, 3);
    stl_le_p(m + 4, kind);
    stl_le_p(m + 8, code);
    stl_le_p(m + 12, (uint32_t)value);
    stl_le_p(m + 16, slot);
    return bst_vmsg_enqueue_raw(s, m, sizeof(m), false,
                                axis ? (0x80000000u | slot << 16 | (code & 0xffff)) : 0,
                                axis ? VMSG_PUSH_AXIS_LIMIT : VMSG_PUSH_SLOTS,
                                false);     /* a flush retry, not a new drop */
}

/* drop queued gamepad messages: a create or an update meant for a guest that is gone */
static void bst_vmsg_gp_purge(BstVmsgState *s)
{
    unsigned n = 0, k, d;

    for (unsigned i = s->qh; i != s->qt; i++) {
        k = i % VMSG_PUSH_SLOTS;
        if (s->pushlen[k] >= 4 && ldl_le_p(s->pushq[k]) == 3) {
            continue;
        }
        d = (s->qh + n++) % VMSG_PUSH_SLOTS;
        if (d != k) {
            memcpy(s->pushq[d], s->pushq[k], s->pushlen[k]);
            s->pushlen[d] = s->pushlen[k];
            s->pushmove[d] = s->pushmove[k];
            s->pushaxis[d] = s->pushaxis[k];
        }
    }
    s->qt = s->qh + n;
}

/* Bring the guest in line: create wanted slots, send changed values of live slots, destroy
 * unwanted ones, in that order, as far as the queue has room. Everything it cannot queue
 * stays pending (gp_live, gp_dirty) for the next call. Never kicks (the caller does). */
static void bst_vmsg_gp_flush(BstVmsgState *s)
{
    if (s->gp_flushing) {
        return;
    }
    s->gp_flushing = true;
    for (unsigned i = 0; s->gp_ready && i < VMSG_GP_SLOTS; i++) {
        if ((s->gp_want >> i & 1) && !(s->gp_live >> i & 1) &&
            bst_vmsg_gp_put(s, VMSG_GP_DEV, 0, 1, i)) {
            s->gp_live |= 1u << i;
            ost_input_printf("P %u 1", i);       /* the front-end re-sends what it holds */
            fprintf(stderr, "[bstvmsg] gamepad slot %u created\n", i);
        }
    }
    for (unsigned i = 0; i < VMSG_GP_SLOTS; i++) {
        for (int v = 0; (s->gp_live >> i & 1) && s->gp_dirty[i] && v < VMSG_GP_VALS; v++) {
            uint32_t kind, code;

            if (!(s->gp_dirty[i] >> v & 1)) {
                continue;
            }
            bst_vmsg_gp_idx_split(v, &kind, &code);
            if (!bst_vmsg_gp_put(s, kind, code, s->gp_val[i][v], i)) {
                break;                           /* full: the rest waits */
            }
            s->gp_sent[i][v] = s->gp_val[i][v];
            s->gp_dirty[i] &= ~(1u << v);
        }
    }
    for (unsigned i = 0; i < VMSG_GP_SLOTS; i++) {
        if (!(s->gp_want >> i & 1) && (s->gp_live >> i & 1) &&
            bst_vmsg_gp_put(s, VMSG_GP_DEV, 0, 0, i)) {
            s->gp_live &= ~(1u << i);
            memset(s->gp_sent[i], 0, sizeof(s->gp_sent[i]));   /* a new device starts at rest */
            s->gp_dirty[i] = 0;
            for (int v = 0; v < VMSG_GP_VALS; v++) {
                if (s->gp_val[i][v]) {
                    s->gp_dirty[i] |= 1u << v;
                }
            }
            fprintf(stderr, "[bstvmsg] gamepad slot %u destroyed\n", i);
        }
    }
    s->gp_flushing = false;
}

static void bst_vmsg_gp_timer(void *opaque)
{
    BstVmsgState *s = opaque;

    if (bst_vmsg_find_sid(s, VMSG_INP_SID) >= 0) {
        s->gp_ready = true;
        bst_vmsg_gp_flush(s);
        bst_vmsg_push_kick(s);
    }
}

/* the guest's gamepad devices are gone (a reload of bstinput, a new guest): forget them */
static void bst_vmsg_gp_forget_guest(BstVmsgState *s)
{
    s->gp_ready = false;
    s->gp_live = 0;
    for (unsigned i = 0; i < VMSG_GP_SLOTS; i++) {
        memset(s->gp_sent[i], 0, sizeof(s->gp_sent[i]));
        s->gp_dirty[i] = 0;
        for (int v = 0; v < VMSG_GP_VALS; v++) {
            if (s->gp_val[i][v]) {
                s->gp_dirty[i] |= 1u << v;
            }
        }
    }
    bst_vmsg_gp_purge(s);
}

/* "inp" (re)attached: create the wanted slots again once bstinput has registered its
 * receive callback. QEMU_CLOCK_VIRTUAL: a paused VM does not count the delay. */
static void bst_vmsg_gp_attach(BstVmsgState *s)
{
    bst_vmsg_gp_forget_guest(s);
    timer_mod(s->gp_timer, qemu_clock_get_ms(QEMU_CLOCK_VIRTUAL) + VMSG_GP_SETTLE_MS);
}

static void bst_vmsg_gp_detach(BstVmsgState *s)
{
    timer_del(s->gp_timer);
    bst_vmsg_gp_forget_guest(s);
}

/* `p <slot> <kind> <code> <value>` from the front-end */
static void bst_vmsg_gp_line(BstVmsgState *s, const char *l)
{
    int slot, kind, code, value, v;

    if (sscanf(l, "%d %d %d %d", &slot, &kind, &code, &value) != 4 ||
        slot < 0 || slot >= VMSG_GP_SLOTS) {
        return;
    }
    if (kind == VMSG_GP_DEV) {
        if (value) {
            s->gp_want |= 1u << slot;
        } else {
            /* the next pad on this slot must not inherit stale values: zero them (a live
             * device gets its releases from the flush before the destroy) */
            s->gp_want &= ~(1u << slot);
            memset(s->gp_val[slot], 0, sizeof(s->gp_val[slot]));
            s->gp_dirty[slot] = 0;
            for (v = 0; v < VMSG_GP_VALS; v++) {
                if (s->gp_sent[slot][v]) {
                    s->gp_dirty[slot] |= 1u << v;
                }
            }
        }
    } else if ((kind == VMSG_GP_KEY || kind == VMSG_GP_ABS) && code >= 0 &&
               ((s->gp_want | s->gp_live) >> slot & 1) &&
               (v = bst_vmsg_gp_idx(kind, code)) >= 0) {
        /* also while the device is not created yet (the settle delay after inp attaches,
         * or detached): a release in that window must not be lost, or the value would be
         * replayed on creation */
        int lo = -32768, hi = 32767;

        if (kind == VMSG_GP_KEY) {
            lo = 0, hi = 1;
            value = value != 0;
        } else if (code == 9 || code == 10) {   /* ABS_GAS, ABS_BRAKE */
            lo = 0, hi = 255;
        } else if (code == 16 || code == 17) {  /* ABS_HAT0X, ABS_HAT0Y */
            lo = -1, hi = 1;
        }
        s->gp_val[slot][v] = MIN(MAX(value, lo), hi);
        if (s->gp_val[slot][v] != s->gp_sent[slot][v]) {
            s->gp_dirty[slot] |= 1u << v;
        } else {
            s->gp_dirty[slot] &= ~(1u << v);
        }
    } else {
        return;                         /* no device (yet) or not a declared key/axis */
    }
    bst_vmsg_gp_flush(s);
    bst_vmsg_push_kick(s);
}

/* the front-end went away: nothing stays held and no pad stays behind (a destroy that does
 * not fit the queue now is retried from the flush) */
static void bst_vmsg_gp_reset(BstVmsgState *s)
{
    s->gp_want = 0;
    for (unsigned i = 0; i < VMSG_GP_SLOTS; i++) {
        memset(s->gp_val[i], 0, sizeof(s->gp_val[i]));
        s->gp_dirty[i] = 0;
        for (int v = 0; v < VMSG_GP_VALS; v++) {
            if (s->gp_sent[i][v]) {
                s->gp_dirty[i] |= 1u << v;
            }
        }
    }
    bst_vmsg_gp_flush(s);
    bst_vmsg_push_kick(s);
}

/* QEMU absolute pointer -> "BlueStacks Virtual Touch" frames.
 * QEMU's abs range (0..0x7fff) equals the device's ABS_MT range. */
static void bst_vmsg_input_event(DeviceState *dev, QemuConsole *src,
                                 QemuInputEvent *evt)
{
    BstVmsgState *s = BST_VMSG(dev);
    static unsigned nlog;

    if (nlog < 12) {
        nlog++;
        fprintf(stderr, "[bstvmsg] touch: input event kind=%d\n", (int)evt->type);
    }
    switch (evt->type) {
    case INPUT_EVENT_KIND_ABS: {
        InputMoveEvent *m = &evt->abs;
        if (m->axis == INPUT_AXIS_X) {
            s->vx = m->value;
        } else if (m->axis == INPUT_AXIS_Y) {
            s->vy = m->value;
        }
        if (src) {
            /* from a console UI (VNC): the console shows the picture turned by the
             * display rotation (bst_pgaipc pga_con_tick, NOTES 10ag.5), so the point is in
             * turned coordinates; the native window (src NULL) already sends panel ones */
            gr_view_to_panel(s->vx, s->vy, &s->tx, &s->ty);
        } else {
            s->tx = s->vx;
            s->ty = s->vy;
        }
        if (s->tdown) {
            s->tdirty = true;
        }
        break;
    }
    case INPUT_EVENT_KIND_BTN: {
        InputBtnEvent *b = &evt->btn;
        if (b->button == INPUT_BUTTON_LEFT && b->down != s->tdown) {
            s->tdown = b->down;
            s->tdirty = true;
        }
        break;
    }
    default:
        break;
    }
}

/* One touch frame with every contact: slot 0 = the host pointer, slots 1..15 = the
 * key mapping engine's. A frame where no contact went down or up is a "move" and may
 * replace a move still waiting in the queue (each frame carries all contacts). */
static void bst_vmsg_emit(BstVmsgState *s)
{
    bool down[VMSG_TOUCH_SLOTS];
    uint32_t x[VMSG_TOUCH_SLOTS], y[VMSG_TOUCH_SLOTS];
    bool changed = false;
    int active = 0;
    uint8_t m[VMSG_PUSH_MAX];

    down[0] = s->tdown;
    x[0] = (uint32_t)s->tx;
    y[0] = (uint32_t)s->ty;
    for (int i = 1; i < VMSG_TOUCH_SLOTS; i++) {
        down[i] = s->syn[i].down;
        x[i] = s->syn[i].x;
        y[i] = s->syn[i].y;
    }
    for (int i = 0; i < VMSG_TOUCH_SLOTS; i++) {
        changed |= down[i] != s->prev_down[i];
        active += down[i] || s->prev_down[i];
    }
    if (!active) {
        return;
    }
    if (s->touch_mt) {
        /* Phase-80: kernel 5.15 bstinput (Tiramisu64) inpMtTouchDispatch:
         * type 5, [u32 count] + count x {u32 slot, u32 state, u32 x, u32 y};
         * state 2 = finger up (ABS_MT_TRACKING_ID -1), else down/move at x,y
         * (0..32767), then BTN_TOUCH + SYN. Type 2 is "unknown" there.
         * At most 7 entries fit one push; more contacts take several pushes,
         * which must not be coalesced (each holds only part of the frame). */
        const int per = (VMSG_PUSH_MAX - 8) / 16;
        bool coalesce = !changed && active <= per;
        int n = 0;
        for (int i = 0; i < VMSG_TOUCH_SLOTS; i++) {
            if (!down[i] && !s->prev_down[i]) {
                continue;
            }
            uint8_t *e = m + 8 + 16 * n;
            stl_le_p(e + 0, (uint32_t)i);
            stl_le_p(e + 4, down[i] ? 1 : 2);
            stl_le_p(e + 8, x[i]);
            stl_le_p(e + 12, y[i]);
            if (++n == per) {
                stl_le_p(m + 0, 5);
                stl_le_p(m + 4, (uint32_t)n);
                bst_vmsg_push(s, m, 8 + 16 * n, coalesce);
                n = 0;
            }
        }
        if (n) {
            stl_le_p(m + 0, 5);
            stl_le_p(m + 4, (uint32_t)n);
            bst_vmsg_push(s, m, 8 + 16 * n, coalesce);
        }
    } else {
        stl_le_p(m, 2);                              /* type 2 = touch */
        for (int i = 0; i < VMSG_TOUCH_SLOTS; i++) {
            stl_le_p(m + 4 + 8 * i, down[i] ? x[i] : VMSG_TOUCH_NONE);
            stl_le_p(m + 8 + 8 * i, down[i] ? y[i] : VMSG_TOUCH_NONE);
        }
        bst_vmsg_push(s, m, sizeof(m), !changed);
    }
    memcpy(s->prev_down, down, sizeof(down));
}

static void bst_vmsg_input_sync(DeviceState *dev)
{
    BstVmsgState *s = BST_VMSG(dev);

    if (!s->tdirty) {
        return;
    }
    s->tdirty = false;
    bst_vmsg_emit(s);
}

/* ---- game controls channel (docs/keymapping_plan.md) ---- */

static BstVmsgState *g_vmsg;         /* the instance owning the "input" chardev */

bool ost_input_connected(void)
{
    return g_vmsg && g_vmsg->input_open;
}

bool ost_input_wants_key(unsigned evdev)
{
    return ost_input_connected() && evdev < 768 &&
           (g_vmsg->capkeys[evdev / 64] >> (evdev % 64) & 1);
}

/* Player shortcuts (Ctrl+L ...). The front-end can't see keys typed into our window (it is a
 * foreign window), so it hands over the combinations: "hot <mods << 10 | evdev> ..." with mods
 * 1 ctrl, 2 shift, 4 alt, at most VMSG_HOTKEYS. Returns the combination's code when this key
 * with exactly these modifiers is one of them (it goes back as "Y <code>"), else 0.
 * NOTES 10ao.6, 10ao.8.3. */
unsigned ost_input_hotkey(unsigned evdev, unsigned mods)
{
    if (!ost_input_connected()) {
        return 0;
    }
    unsigned code = (mods << 10) | evdev;
    for (unsigned i = 0; i < g_vmsg->nhot; i++) {
        if (g_vmsg->hotkeys[i] == code) {
            return code;
        }
    }
    return 0;
}

unsigned ost_input_buttons(void)
{
    return ost_input_connected() ? g_vmsg->capbtn : 0;
}

/* Output to the front-end. Control lines (K/B/M/F/P/N/...) are appended whole to a queue and
 * written as far as the (non-blocking) socket takes them; the rest goes out from a G_IO_OUT
 * watch. Clipboard "C" lines are far bigger and must not delay or push out control lines:
 * only the newest one is kept (clip_pend) and it is moved into the queue only when the
 * queue is empty; once in flight it is written like the rest, control lines queue behind it
 * and its bytes don't count against VMSG_OUTQ_MAX. A stalled front-end loses control lines
 * past VMSG_OUTQ_MAX rather than stalling QEMU. Every caller holds the BQL (MMIO handlers,
 * chardev callbacks; gr_render's input events and image-detection lines arrive through its
 * ordered queue, drained by one main-loop bottom half or timer). */
static gboolean ost_out_watch(void *do_not_use, GIOCondition cond, void *opaque);

static bool ost_out_flush(BstVmsgState *s)
{
    for (;;) {
        while (s->outq_pos < s->outq->len) {
            int r = qemu_chr_fe_write(&s->input,
                                      (const uint8_t *)s->outq->str + s->outq_pos,
                                      (int)MIN(s->outq->len - s->outq_pos, 65536));
            if (r <= 0) {
                return false;                   /* would block (or closed): keep the rest */
            }
            s->outq_pos += r;
        }
        g_string_truncate(s->outq, 0);
        s->outq_pos = 0;
        s->clip_end = 0;
        if (!s->clip_pend) {
            return true;
        }
        g_string_append_len(s->outq, s->clip_pend, s->clip_pend_len);
        s->clip_end = s->outq->len;
        g_free(s->clip_pend);
        s->clip_pend = NULL;
    }
}

static void ost_out_kick(BstVmsgState *s)
{
    if (!ost_out_flush(s) && !s->outq_tag) {
        s->outq_tag = qemu_chr_fe_add_watch(&s->input, G_IO_OUT | G_IO_HUP,
                                            ost_out_watch, s);
    }
}

static void ost_out_clear(BstVmsgState *s)
{
    g_string_truncate(s->outq, 0);
    s->outq_pos = 0;
    s->clip_end = 0;
    g_free(s->clip_pend);
    s->clip_pend = NULL;
}

static gboolean ost_out_watch(void *do_not_use, GIOCondition cond, void *opaque)
{
    BstVmsgState *s = opaque;
    gboolean more;

    assert(bql_locked());
    if (!s->input_open || (cond & G_IO_HUP)) {
        ost_out_clear(s);
    }
    more = !ost_out_flush(s);
    if (!more) {
        s->outq_tag = 0;
    }
    return more ? G_SOURCE_CONTINUE : G_SOURCE_REMOVE;
}

/* append "<a><b>\n" (b may be NULL) to the control queue */
static void ost_out_line(BstVmsgState *s, const char *a, const char *b)
{
    size_t la = strlen(a), lb = b ? strlen(b) : 0;

    assert(bql_locked());
    size_t inflight = s->clip_end > s->outq_pos ? s->clip_end - s->outq_pos : 0;
    size_t pending = s->outq->len - s->outq_pos - inflight;     /* control bytes only */
    if (!s->input_open || pending + la + lb + 1 > VMSG_OUTQ_MAX) {
        return;
    }
    if (s->outq_pos > 0x100000) {                /* compact what was already written */
        g_string_erase(s->outq, 0, s->outq_pos);
        s->clip_end = s->clip_end > s->outq_pos ? s->clip_end - s->outq_pos : 0;
        s->outq_pos = 0;
    }
    g_string_append_len(s->outq, a, la);
    if (b) {
        g_string_append_len(s->outq, b, lb);
    }
    g_string_append_c(s->outq, '\n');
    ost_out_kick(s);
}

static void ost_out_reset(BstVmsgState *s)
{
    assert(bql_locked());
    ost_out_clear(s);
    if (s->outq_tag) {
        GSource *src = g_main_context_find_source_by_id(NULL, s->outq_tag);
        if (src) {
            g_source_destroy(src);
        }
        s->outq_tag = 0;
    }
}

/* the guest copied text: "C <base64>" (raw modified UTF-8 bytes; the front-end decodes) */
static void ost_out_clip(BstVmsgState *s, const uint8_t *txt, size_t len)
{
    if (len > VMSG_CLIP_HOST_MAX) {
        fprintf(stderr, "[bstvmsg] clip text of %zu bytes not forwarded (limit %u)\n",
                len, VMSG_CLIP_HOST_MAX);
        return;
    }
    assert(bql_locked());
    if (!s->input_open) {
        return;
    }
    gchar *b64 = g_base64_encode(txt, len);
    g_free(s->clip_pend);                       /* the newest text replaces an unsent one */
    s->clip_pend = g_strdup_printf("C %s\n", b64);
    s->clip_pend_len = strlen(s->clip_pend);
    g_free(b64);
    ost_out_kick(s);
}

void ost_input_printf(const char *fmt, ...)
{
    char line[160];
    va_list ap;
    int n;

    if (!ost_input_connected()) {
        return;
    }
    va_start(ap, fmt);
    n = vsnprintf(line, sizeof(line) - 1, fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    line[MIN(n, (int)sizeof(line) - 2)] = 0;
    ost_out_line(g_vmsg, line, NULL);
}

void ost_input_send_line(const char *line)
{
    if (!ost_input_connected()) {
        return;
    }
    ost_out_line(g_vmsg, line, NULL);
}

static void ost_input_reset(BstVmsgState *s)
{
    bool any = false;
    for (int i = 1; i < VMSG_TOUCH_SLOTS; i++) {
        any |= s->syn[i].down;
        s->syn[i].down = false;
    }
    memset(s->capkeys, 0, sizeof(s->capkeys));
    s->capbtn = 0;
    s->nhot = 0;
    bst_vmsg_gp_reset(s);
    gr_set_pointer_lock(false);
    if (any) {
        bst_vmsg_emit(s);
    }
}

/* gm <op> <tok>...: see ost_gcal_typed.h (allow list, size limits, strict tokens). Strings are
 * never logged (URLs, paths, text). A refused or dropped request tells the front-end ("E <op>")
 * so that it does not wait for a completion that cannot come. */
static void ost_gcal_typed(BstVmsgState *s, char *a)
{
    uint8_t m[OST_GCAL_MAX];
    uint32_t len = 0;
    char tag[OST_GCAL_TAG_MAX];
    const char *why = ost_gcal_build(a, s->gcal_max, m, &len, tag);
    uint32_t op = (uint32_t)strtoul(a, NULL, 10);

    if (why) {
        fprintf(stderr, "[bstvmsg] gm refused: %s\n", why);
        if (strcmp(why, "bad opcode")) {        /* only an opcode that parsed cleanly is answered */
            ost_input_printf(tag[0] ? "E %u %s" : "E %u", op, tag);
        }
        return;
    }
    if (!bst_vmsg_gcal_queue_msg(s, m, len)) {
        fprintf(stderr, "[bstvmsg] gm op=0x%x dropped: the call queue is full\n", op);
        ost_input_printf(tag[0] ? "E %u %s" : "E %u", op, tag);
        return;
    }
    bst_vmsg_gcal_kick(s);
    fprintf(stderr, "[bstvmsg] gm op=0x%x total=%u\n", op, len);
}

static void ost_input_line(BstVmsgState *s, char *l)
{
    int id, x, y, v;

    switch (l[0]) {
    case 't':                                    /* t <id> <x> <y>: down / move */
        if (sscanf(l + 1, "%d %d %d", &id, &x, &y) == 3 &&
            id > 0 && id < VMSG_TOUCH_SLOTS) {
            int ax, ay;
            gr_view_to_panel(x, y, &ax, &ay);
            s->syn[id].down = true;
            s->syn[id].x = (uint32_t)ax;
            s->syn[id].y = (uint32_t)ay;
            s->syn_dirty = true;
        }
        return;
    case 'u':                                    /* u <id>: up */
        if (sscanf(l + 1, "%d", &id) == 1 && id > 0 && id < VMSG_TOUCH_SLOTS) {
            s->syn[id].down = false;
            s->syn_dirty = true;
        }
        return;
    case 's':                                    /* sync: one frame */
        if (s->syn_dirty) {
            s->syn_dirty = false;
            bst_vmsg_emit(s);
        }
        return;
    case 'r':                                    /* release every synthetic contact */
        for (int i = 1; i < VMSG_TOUCH_SLOTS; i++) {
            s->syn[i].down = false;
        }
        s->syn_dirty = false;
        bst_vmsg_emit(s);
        return;
    case 'a':                                    /* a <x> <y> <z>: accelerometer (Tilt) */
    case 'g': {                                  /* g <opcode> <args...>: a host call */
        uint32_t w[VMSG_GCAL_WORDS - 1];
        unsigned n = 0;
        char *p = l + 1, *end;
        if (l[0] == 'g' && l[1] == 'm') {        /* gm <op> <tok>...: typed host call; gmax <n> */
            if (!strncmp(l, "gmax ", 5)) {
                unsigned long m = strtoul(l + 5, &end, 10);
                if (end != l + 5 && m >= 0x412 && m <= 0x41b) {
                    s->gcal_max = (uint32_t)m;
                }
            } else if (!strncmp(l, "gm ", 3)) {
                ost_gcal_typed(s, l + 3);
            }
            return;
        }
        if (l[0] == 'a') {
            w[n++] = 0x3fc;
        }
        while (n < VMSG_GCAL_WORDS - 1) {
            long v = strtol(p, &end, 10);
            if (end == p) {
                break;
            }
            w[n++] = (uint32_t)v;
            p = end;
        }
        if (n >= 1 && w[0] == 0x3fe) {          /* SynchronizeTime: per-image form */
            bst_vmsg_sync_time(s);
        } else if (n >= 1 && w[0] <= s->gcal_max && ost_g_op_allowed(w[0])) {   /* what the front-end sends */
            bst_vmsg_gcal_queue(s, w, n);
            bst_vmsg_gcal_kick(s);
        }
        return;
    }
    case 'I':                                    /* I ...: image detection (gr_render) */
        gr_imgd_line(l + 1);
        return;
    case 'o':                                    /* o <0..3>: the guest's display rotation */
        /* as hcal 7 (OnOrientationChanged). The front-end sends it when the
         * guest's rotation (dumpsys display) differs from ours: Android 7 only
         * reports a rotation after its rotation animation, and one made while
         * the display isn't ready (Lawnchair going portrait at boot) has none,
         * which left the window landscape with the guest drawing portrait */
        if (sscanf(l + 1, "%d", &v) == 1 && v >= 0 && v <= 3) {
            fprintf(stderr, "[bstvmsg] front-end orientation %d\n", v);
            gr_render_set_orientation(v);
        }
        return;
    case 'p':                                    /* p <slot> <kind> <code> <value>: gamepad */
        bst_vmsg_gp_line(s, l + 1);
        return;
    case 'k':                                    /* k <evdev> <0/1>: key into the guest */
        if (sscanf(l + 1, "%d %d", &x, &v) == 2 && x > 0 && x < 768) {
            qemu_input_event_send_key_linux(NULL, (unsigned)x, v != 0);
        }
        return;
    }
    if (!strncmp(l, "bg ", 3)) {                         /* bg <rrggbb>: the colour of the letterbox bars */
        unsigned i, rgb = 0;
        for (i = 0; i < 6 && g_ascii_isxdigit(l[3 + i]); i++) {
            rgb = rgb << 4 | (unsigned)g_ascii_xdigit_value(l[3 + i]);
        }
        if (i == 6 && (l[9] == 0 || l[9] == '\r' || l[9] == '\n')) {   /* exactly six hex digits */
            gr_render_set_bg(rgb);
        }
        return;
    }
    if (!strncmp(l, "hot ", 4) || !strcmp(l, "hot")) {   /* hot <mods<<10|evdev...>: player shortcuts */
        char *p = l + 3, *end;
        s->nhot = 0;
        while (s->nhot < VMSG_HOTKEYS) {
            long c = strtol(p, &end, 10);
            if (end == p) {
                break;
            }
            if (c > 0 && (c & 1023) > 0 && (c & 1023) < 768 && (c >> 10) < 8) {
                s->hotkeys[s->nhot++] = (uint16_t)c;
            }
            p = end;
        }
    } else if (!strncmp(l, "cap", 3)) {                 /* cap <evdev...>: keys to capture */
        char *p = l + 3, *end;
        memset(s->capkeys, 0, sizeof(s->capkeys));
        for (;;) {
            long c = strtol(p, &end, 10);
            if (end == p) {
                break;
            }
            if (c > 0 && c < 768) {
                s->capkeys[c / 64] |= 1ull << (c % 64);
            }
            p = end;
        }
    } else if (!strncmp(l, "btn", 3) && sscanf(l + 3, "%d", &v) == 1) {
        s->capbtn = (unsigned)v;
    } else if (!strncmp(l, "lock", 4) && sscanf(l + 4, "%d", &v) == 1) {
        gr_set_pointer_lock(v != 0);
    } else if (!strncmp(l, "zone ", 5)) {
        /* zone <IANA id>: the host's time zone, for GetTimeInfo and gcall 0x3fe. An unusable
         * value clears it (the guest then keeps its own zone). A new zone is pushed to the
         * guest, as is the first one when a hcall 5 had to be answered without. */
        char *z = l + 5;
        bool ok = *z != 0 && strlen(z) < VMSG_TZ_MAX;
        for (char *q = z; ok && *q; q++) {
            ok = g_ascii_isalnum(*q) || strchr("_+-/", *q);
        }
        if (!ok) {
            z = (char *)"";
        }
        bool changed = strcmp(s->host_tz, z) != 0;
        g_strlcpy(s->host_tz, z, sizeof(s->host_tz));
        fprintf(stderr, "[bstvmsg] host time zone %s\n", s->host_tz[0] ? "set" : "cleared");
        if (s->host_tz[0] && (changed || s->tz_unanswered)) {
            s->tz_unanswered = false;
            bst_vmsg_sync_time(s);
        }
    } else if (!strncmp(l, "clipmode ", 9) && sscanf(l + 9, "%d", &v) == 1) {
        /* clipmode <bits>: 1 = host text may go to the guest, 2 = guest text to the host */
        s->clip_mode = (unsigned)v & (VMSG_CLIP_TO_GUEST | VMSG_CLIP_TO_HOST);
        fprintf(stderr, "[bstvmsg] clipboard mode %u\n", s->clip_mode);
    } else if (!strncmp(l, "clip ", 5)) {
        /* clip <base64>: the host clipboard text, already modified UTF-8, at most 4000 bytes,
         * no NUL (docs/re/clipboard_spec.md 4.3). Refused whole when it doesn't fit. */
        gsize n = 0;
        guchar *raw = (s->clip_mode & VMSG_CLIP_TO_GUEST) ?
                      g_base64_decode(l + 5, &n) : NULL;
        if (raw && n && n <= VMSG_CLIP_GUEST_MAX && !memchr(raw, 0, n) &&
            bst_vmsg_gcal_queue_clip(s, raw, n)) {
            fprintf(stderr, "[bstvmsg] clipboard to guest len=%zu\n", (size_t)n);
            bst_vmsg_gcal_kick(s);
        } else if (s->clip_mode & VMSG_CLIP_TO_GUEST) {
            fprintf(stderr, "[bstvmsg] clipboard line refused (%zu bytes)\n", (size_t)n);
        }
        g_free(raw);
    }
}

static int ost_input_can_read(void *opaque)
{
    return 4096;
}

static void ost_input_opened(BstVmsgState *s)
{
    s->input_open = true;
    s->input_conn = false;
    s->inlen = 0;
    s->inover = false;
    s->clip_mode = 0;                /* until the front-end says */
    fprintf(stderr, "[bstvmsg] game controls connected%s\n",
            s->token ? " (authenticated)" : "");
    ost_input_printf("F %d", ost_input_focus());   /* F lines go out only on changes */
    ost_input_printf("O %d", gr_render_orientation() & 3);   /* the rotation the guest is at */
    if (s->gp_native_pkg[0]) {      /* the front-end missed hcall 22 while it was away */
        ost_input_printf("N %d %s", s->gp_native, s->gp_native_pkg);
    }
}

/* Unauthenticated: read nothing more, drop the connection from the timer (not from inside
 * the chardev's read callback). */
static void ost_auth_reject(BstVmsgState *s, const char *why)
{
    s->input_conn = false;
    fprintf(stderr, "[bstvmsg] controls connection refused: %s\n", why);
    timer_mod(s->auth_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME));
}

static void ost_auth_expire(void *opaque)
{
    BstVmsgState *s = opaque;

    if (s->input_open) {
        return;
    }
    if (s->input_conn) {
        s->input_conn = false;
        fprintf(stderr, "[bstvmsg] controls connection refused: no auth within %d ms\n",
                OST_AUTH_TIMEOUT_MS);
    }
    qemu_chr_fe_disconnect(&s->input);
}

static void ost_input_read(void *opaque, const uint8_t *buf, int size)
{
    BstVmsgState *s = opaque;

    for (int i = 0; i < size; i++) {
        char c = (char)buf[i];
        if (!s->input_open) {               /* the first line must be "auth <token>" */
            if (!s->input_conn) {
                return;                     /* refused: the drop is scheduled */
            }
            if (c == '\n') {
                s->inbuf[s->inlen] = 0;
                if (ost_auth_check(s->token, s->inbuf)) {
                    timer_del(s->auth_timer);
                    ost_input_opened(s);    /* the rest of buf is ordinary lines */
                } else {
                    ost_auth_reject(s, "wrong first line");
                    return;
                }
            } else if (c != '\r') {
                if (!ost_auth_byte_ok((unsigned char)c)) {
                    ost_auth_reject(s, "control character in the first line");
                    return;
                }
                if (s->inlen >= OST_TOKEN_MAX + 8) {
                    ost_auth_reject(s, "overlong first line");
                    return;
                }
                s->inbuf[s->inlen++] = c;
            }
            continue;
        }
        if (c == '\n') {
            if (s->inover) {                     /* too long: dropped whole, never run cut */
                fprintf(stderr, "[bstvmsg] controls line over %u bytes dropped\n",
                        VMSG_INBUF_SIZE - 1);
            } else {
                s->inbuf[s->inlen] = 0;
                ost_input_line(s, s->inbuf);
            }
            s->inlen = 0;
            s->inover = false;
        } else if (c != '\r') {
            if (s->inlen < sizeof(s->inbuf) - 1) {
                s->inbuf[s->inlen++] = c;
            } else {
                s->inover = true;
            }
        }
    }
}

static void ost_input_event(void *opaque, QEMUChrEvent ev)
{
    BstVmsgState *s = opaque;

    if (ev == CHR_EVENT_OPENED) {
        s->inlen = 0;
        s->inover = false;
        if (!s->token) {
            ost_input_opened(s);
            return;
        }
        /* nothing in or out until the front-end proves it has the token */
        s->input_open = false;
        s->input_conn = true;
        timer_mod(s->auth_timer, qemu_clock_get_ms(QEMU_CLOCK_REALTIME) + OST_AUTH_TIMEOUT_MS);
    } else if (ev == CHR_EVENT_CLOSED) {
        bool was_open = s->input_open;

        s->input_conn = false;
        if (s->auth_timer) {
            timer_del(s->auth_timer);
        }
        if (!was_open) {
            return;                         /* never authenticated: nothing to undo */
        }
        s->input_open = false;
        s->clip_mode = 0;
        ost_out_reset(s);
        ost_input_reset(s);
        fprintf(stderr, "[bstvmsg] game controls disconnected\n");
    }
}

static const QemuInputHandler bst_vmsg_touch_handler = {
    .name  = "BlueStacks Virtual Touch",
    .mask  = INPUT_EVENT_MASK_BTN | INPUT_EVENT_MASK_ABS,
    .event = bst_vmsg_input_event,
    .sync  = bst_vmsg_input_sync,
};

/* Bind the touch handler to the renderer console (bstpgaipc0) once every
 * device exists: otherwise button events go to the most recently
 * activated BTN handler (the PS/2 mouse) and touches never start.     */
static void bst_vmsg_init_done(Notifier *n, void *data)
{
    BstVmsgState *s = container_of(n, BstVmsgState, init_done);

    /* Re-activate once every device exists, so this unbound abs+btn handler
     * is first in QEMU's list: the VNC server then runs in absolute mode
     * and both positions and clicks come here (not to the PS/2 mouse).
     * (Binding to a console hides the handler from the unbound absolute-mode
     * check and VNC falls back to relative motion.)                      */
    qemu_input_handler_activate(s->ihs);
    s->gp_timer = timer_new_ms(QEMU_CLOCK_VIRTUAL, bst_vmsg_gp_timer, s);
    fprintf(stderr, "[bstvmsg] touch: handler activated (abs=%d)\n",
            qemu_input_is_absolute(NULL));
}

static void bst_vmsg_bar0_write(void *opaque, hwaddr addr, uint64_t val,
                                unsigned size)
{
    BstVmsgState *s = opaque;
    uint32_t cid = (uint32_t)val;
    uint32_t goff;
    uint32_t hoff;
    uint32_t poff;
    uint32_t i;

    switch (addr) {
    case 0x10:
        break;
    case 0x18: {
        /* service attach: value is a 4CC ('hcal' / 'inp' / ...) */
        for (i = 0; i < s->max_connections; i++) {
            if (!s->conn[i].in_use) {
                break;
            }
        }
        if (i == s->max_connections) {
            i = 0;
        }
        goff = VMSG_SLOT_BASE(i);
        hoff = goff + VMSG_IN_ALIGN;
        poff = goff + VMSG_IN_ALIGN + VMSG_OUT_SIZE;
        s->conn[i].guest_off = goff;
        s->conn[i].host_off = hoff;
        s->conn[i].poll_off = poff;
        s->conn[i].in_size = VMSG_IN_SIZE;
        s->conn[i].out_size = VMSG_OUT_SIZE;
        s->conn[i].service_id = (uint32_t)val;
        s->conn[i].in_use = 1;
        stl_le_p(s->shm + VMSG_SHM_CID, i);
        stl_le_p(s->shm + VMSG_SHM_GUEST_OFF, goff);
        stl_le_p(s->shm + VMSG_SHM_HOST_OFF, hoff);
        stl_le_p(s->shm + VMSG_SHM_PARA1, VMSG_IN_SIZE);
        stl_le_p(s->shm + VMSG_SHM_PARA2, VMSG_OUT_SIZE);
        stl_le_p(s->shm + VMSG_SHM_PENDING_OFF, poff);
        stl_le_p(s->shm + poff, 0);
        fprintf(stderr, "[bstvmsg] attach sid=0x%08x cid=%u goff=0x%x hoff=0x%x "
                "poll=0x%x\n", (uint32_t)val, i, goff, hoff, poff);
        if ((uint32_t)val == VMSG_INP_SID) {
            bst_vmsg_gp_attach(s);
        }
        break;
    }
    case 0x20: {
        BstVmsgConn *c = bst_vmsg_get_conn(s, cid);
        if (c) {
            c->in_use = 0;
            if (c->service_id == VMSG_INP_SID) {
                bst_vmsg_gp_detach(s);
            }
            if (s->gcal_wait == (int)cid) {
                s->gcal_wait = -1;
            }
        }
        break;
    }
    case 0x28:
        /* guest hard ISR consumed shm+0x1c: drop the line, mark idle cid */
        pci_set_irq(PCI_DEVICE(s), 0);
        stl_le_p(s->shm + VMSG_SHM_IRQ_PENDING, 0xffffffffu);
        s->irq_busy = false;
        bst_vmsg_gcal_kick(s);
        bst_vmsg_push_kick(s);
        break;
    case 0x38:
        /* guest callback done (val = cid): channel free for the next push */
        if (s->pushes <= 20) {
            fprintf(stderr, "[bstvmsg] push ack cid=%u\n", cid);
        }
        s->push_busy = false;
        bst_vmsg_push_kick(s);
        break;
    case 0x30: {
        BstVmsgConn *c = bst_vmsg_get_conn(s, cid);
        if (c) {
            bst_vmsg_process_request(s, c);
        }
        break;
    }
    default:
        break;
    }
}

static uint64_t bst_vmsg_bar0_read(void *opaque, hwaddr addr, unsigned size)
{
    BstVmsgState *s = opaque;

    switch (addr) {
    case 0x00:
        return s->max_connections;
    default:
        return 0;
    }
}

static const MemoryRegionOps bst_vmsg_bar0_ops = {
    .read = bst_vmsg_bar0_read,
    .write = bst_vmsg_bar0_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .impl.min_access_size = 4,
    .impl.max_access_size = 4,
};

/*
 * BAR1 is RAM-backed; the guest mmap()s windows of it directly (requests are
 * written by guest code), so no MDIO-style ops object is needed.
 */

static void bst_vmsg_realize(PCIDevice *pdev, Error **errp)
{
    BstVmsgState *s = BST_VMSG(pdev);
    uint8_t *pci_conf = pdev->config;
    static unsigned instance;

    pci_config_set_interrupt_pin(pci_conf, 1);

    memory_region_init_io(&s->bar0, OBJECT(s), &bst_vmsg_bar0_ops, s,
                          "bstvmsg-bar0", BST_VMSG_BAR0_SIZE);
    pci_register_bar(pdev, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);

    snprintf(s->shm_name, sizeof(s->shm_name), "bstvmsg-shm-%u", instance++);
    if (!memory_region_init_ram(&s->bar1, OBJECT(s), s->shm_name,
                                BST_VMSG_BAR1_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar1);

    s->shm = memory_region_get_ram_ptr(&s->bar1);
    memset(s->shm, 0, BST_VMSG_BAR1_SIZE);

    s->max_connections = VMSG_MAX_CONNECTIONS;
    stl_le_p(s->shm + VMSG_SHM_MAX, s->max_connections);
    /* Phase-68: 0 here read as "cid 0 pending" by the guest ISR on every
     * shared-line interrupt (spurious bstkbd scancode 0 / list corruption). */
    stl_le_p(s->shm + VMSG_SHM_IRQ_PENDING, 0xffffffffu);
    stl_le_p(s->shm + VMSG_SHM_CID, 0xffffffffu);
    s->gcal_wait = -1;
    s->gcal_max = 0x412;            /* Nougat/Pie/Rvc; "gmax" raises it for Tiramisu */

    s->props_text = g_string_new(bst_vmsg_props_text);
    if (s->propsfile && *s->propsfile) {
        g_autofree char *txt = NULL;
        g_autoptr(GError) gerr = NULL;
        if (!g_file_get_contents(s->propsfile, &txt, NULL, &gerr)) {
            error_setg(errp, "bstvmsg: propsfile: %s", gerr->message);
            return;
        }
        for (char *c = txt; *c; c++) {
            if (*c == '\r') {
                *c = '\n';
            }
        }
        g_string_append(s->props_text, txt);
        g_string_append_c(s->props_text, '\n');
    }
    if (s->props && *s->props) {
        g_auto(GStrv) kv = g_strsplit(s->props, ";", -1);
        for (char **k = kv; *k; k++) {
            if (**k) {
                g_string_append_printf(s->props_text, "%s\n", *k);
            }
        }
    }
    fprintf(stderr, "[bstvmsg] props text %zu bytes\n", s->props_text->len);

    s->ihs = qemu_input_handler_register(DEVICE(s), &bst_vmsg_touch_handler);
    qemu_input_handler_activate(s->ihs);
    s->init_done.notify = bst_vmsg_init_done;
    qemu_add_machine_init_done_notifier(&s->init_done);

    s->outq = g_string_new(NULL);
    if (s->tokenfile && *s->tokenfile) {
        s->token = ost_auth_load(s->tokenfile, "bstvmsg", errp);
        if (!s->token) {
            return;
        }
    } else if (qemu_chr_fe_backend_connected(&s->input)) {
        fprintf(stderr, "[bstvmsg] controls channel has no tokenfile: any local process "
                "may connect\n");
    }
    s->auth_timer = timer_new_ms(QEMU_CLOCK_REALTIME, ost_auth_expire, s);
    if (qemu_chr_fe_backend_connected(&s->input)) {
        g_vmsg = s;
        qemu_chr_fe_set_handlers(&s->input, ost_input_can_read, ost_input_read,
                                 ost_input_event, NULL, s, NULL, true);
    }
}

static const Property bst_vmsg_props[] = {
    DEFINE_PROP_STRING("props", BstVmsgState, props),
    DEFINE_PROP_STRING("propsfile", BstVmsgState, propsfile),
    DEFINE_PROP_BOOL("touch-mt", BstVmsgState, touch_mt, false),
    DEFINE_PROP_CHR("input", BstVmsgState, input),
    DEFINE_PROP_STRING("tokenfile", BstVmsgState, tokenfile),
};

static void bst_vmsg_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = bst_vmsg_realize;
    k->vendor_id = 0xB574;
    k->device_id = 0x1000;
    k->revision = 0;
    k->class_id = 0x0000;
    dc->desc = "BlueStacks bstvmsg PCI device (hcal props service)";
    /* not hot-pluggable: a guest-side ACPI eject (PIIX4 port 0xae08) would free it with
     * its timers/BHs/threads still live (NOTES 10ad) */
    dc->hotpluggable = false;
    set_bit(DEVICE_CATEGORY_MISC, dc->categories);
    device_class_set_props(dc, bst_vmsg_props);
}

static const TypeInfo bst_vmsg_types[] = {
    {
        .name          = TYPE_BST_VMSG,
        .parent        = TYPE_PCI_DEVICE,
        .instance_size = sizeof(BstVmsgState),
        .class_init    = bst_vmsg_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_CONVENTIONAL_PCI_DEVICE },
            { },
        },
    },
};

DEFINE_TYPES(bst_vmsg_types)
