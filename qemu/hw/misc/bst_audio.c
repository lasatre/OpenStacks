/*
 * BlueStacks "bstaudio" virtual PCI audio device (B574:100D), Phase 69.
 *
 * Protocol (bstaudio.ko decode, dev/NOTES.md 10g):
 *
 *   BAR0 (MMIO 0x1000)
 *     +0x00  W  command doorbell: the command is at BAR1+0x400
 *     +0x08  W  IRQ ack (guest ISR, after consuming the event at BAR1+0x000)
 *
 *   BAR1 (RAM 0x80000)
 *     +0x000   event type (host -> guest): 7 = playback period, 13 = capture
 *     +0x400   command mailbox: u32 op, (u32 unused), u32 len, payload @+0x0c
 *     +0x800   u32 capture periods-completed counter (free running)
 *     +0xc00   u32 playback periods-completed counter (free running)
 *     +0x1000  capture ring  (<= 0x20000 bytes, host writes)
 *     +0x21000 playback ring (<= 0x20000 bytes, guest writes)
 *
 *   Ops: 1/8 playback/capture init, 3/0xa config {rate, bits, channels,
 *   buffer_bytes, period_bytes, bytes_per_sec, frame_bytes}, 4/0xb start,
 *   5/0xc stop, 6 playback data available {count, offset} (data already in
 *   the ring). Nothing is ever read back.
 *
 *   Events: one period per event; the guest advances its pointer by one
 *   period per event (pointer callback), so periods are never merged.
 *   The next event is only posted after the BAR0+0x08 ack.
 *
 * Playback goes to a QEMU audio backend when an audiodev is given
 * (-audiodev dsound,id=snd0 -device bstaudio,audiodev=snd0): the backend's
 * pull callback paces consumption. Without one a real-time period timer keeps
 * the stream moving.
 *
 * Capture (NOTES 10aa): with mic=on and a backend, an input voice is opened at
 * capture start (op 0xb) and closed at stop (op 0xc); the backend's read
 * callback fills the capture ring and paces the periods. Otherwise (mic=off,
 * no audiodev, open failure) a real-time timer delivers silent periods. The
 * `mic` property is settable at run time; `capture-active` (read-only) says
 * whether the host input is open, `capture-sessions` counts input opens (a short
 * recording still shows in the front-end), and a watchdog fills silence if the input
 * stops delivering (`x-mic-drop` simulates that for tests).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "qemu/timer.h"
#include "qemu/audio.h"
#include "hw/pci/pci.h"
#include "hw/pci/pci_device.h"
#include "hw/core/qdev-properties.h"
#include "qom/object.h"
#include "system/memory.h"
#include "qapi/visitor.h"

#define TYPE_BST_AUDIO "bstaudio"
OBJECT_DECLARE_SIMPLE_TYPE(BstAudioState, BST_AUDIO)

#define BST_AUDIO_BAR0_SIZE 0x1000
#define BST_AUDIO_BAR1_SIZE 0x80000

#define AUD_EVT_TYPE        0x000
#define AUD_CMD             0x400
#define AUD_CAP_COUNT       0x800
#define AUD_PLAY_COUNT      0xc00
#define AUD_CAP_RING        0x1000
#define AUD_PLAY_RING       0x21000
#define AUD_RING_MAX        0x20000

#define EVT_PLAY            7
#define EVT_CAP             13

typedef struct BstAudStream {
    uint32_t rate, bits, channels;
    uint32_t buffer_bytes, period_bytes, bytes_per_sec, frame_bytes;
    bool configured, running;
    uint32_t done;          /* periods completed (counter shown to guest) */
    uint32_t pending;       /* completed periods not yet posted */
    uint64_t n;             /* periods consumed/produced by the host */
    uint32_t in_period;     /* bytes of the current period already played */
    int64_t t0_ns;          /* timer pacing epoch */
    uint64_t t_n;           /* periods paced since t0 */
    QEMUTimer *timer;
} BstAudStream;

struct BstAudioState {
    PCIDevice parent_obj;

    MemoryRegion bar0;
    MemoryRegion bar1;
    char shm_name[64];
    uint8_t *shm;

    AudioBackend *audio_be;
    SWVoiceOut *voice;
    SWVoiceIn *cap_voice;      /* host input, open only while the guest captures */
    bool mic;                  /* host microphone allowed (qom-set ... mic on) */
    uint32_t cap_sessions;     /* host input opens so far (front-end shows short captures) */
    bool x_mic_drop;           /* test only: in_cb drops everything (a dead input) */
    /* capture watchdog (input open): keeps periods flowing when the backend stalls */
    uint64_t wd_rx;            /* bytes the read callback delivered since the last tick */
    uint64_t wd_rx_prev;       /* bytes delivered in the tick before (recovery: a period in 2 ticks) */
    bool cap_counted;          /* this capture already bumped capture-sessions */
    bool cap_retry;            /* silence because the input failed: keep retrying it */
    int64_t cap_retry_ns;
    int64_t cap_retry_delay_ns;    /* backoff: 5 s, doubling to 60 s while the input keeps failing */
    int64_t wd_t0_ns;          /* silence pacing epoch while stalled */
    uint64_t wd_tn;
    unsigned wd_idle;
    bool wd_seen_data;         /* the input has delivered a period since it was opened */
    bool wd_stalled;
    int64_t wd_stall_ns;

    BstAudStream play, cap;
    uint8_t volume;            /* 0..100, front-end slider (qom-set ... volume N) */
    bool muted;                /* front-end mute button   (qom-set ... muted on)  */
    bool irq_busy;
    unsigned events, cmds;
};

/* ---------------------------------------------------------------- events */

static void bst_audio_deliver(BstAudioState *s)
{
    if (s->irq_busy) {
        return;
    }
    if (s->play.pending) {
        s->play.pending--;
        s->play.done++;
        stl_le_p(s->shm + AUD_PLAY_COUNT, s->play.done);
        stl_le_p(s->shm + AUD_EVT_TYPE, EVT_PLAY);
    } else if (s->cap.pending) {
        s->cap.pending--;
        s->cap.done++;
        stl_le_p(s->shm + AUD_CAP_COUNT, s->cap.done);
        stl_le_p(s->shm + AUD_EVT_TYPE, EVT_CAP);
    } else {
        return;
    }
    s->irq_busy = true;
    s->events++;
    pci_set_irq(PCI_DEVICE(s), 1);
}

static void bst_audio_period_done(BstAudioState *s, BstAudStream *st)
{
    st->n++;
    /* bound the backlog: a stalled guest must not make us queue forever */
    if (st->pending < 64) {
        st->pending++;
    }
    bst_audio_deliver(s);
}

/* ------------------------------------------------------------- playback */

static uint8_t *play_ptr(BstAudioState *s, uint32_t *contig)
{
    BstAudStream *st = &s->play;
    uint32_t off = (uint32_t)((st->n * st->period_bytes + st->in_period) %
                              st->buffer_bytes);
    uint32_t left_period = st->period_bytes - st->in_period;
    uint32_t left_ring = st->buffer_bytes - off;

    *contig = MIN(left_period, left_ring);
    return s->shm + AUD_PLAY_RING + off;
}

/* audio backend pull: feed what the device "plays", period by period */
static void bst_audio_out_cb(void *opaque, int avail)
{
    BstAudioState *s = opaque;
    BstAudStream *st = &s->play;

    while (avail > 0 && st->running && st->period_bytes) {
        uint32_t contig;
        uint8_t *p = play_ptr(s, &contig);
        size_t n = audio_be_write(s->audio_be, s->voice, p,
                                  MIN((uint32_t)avail, contig));
        if (n == 0) {
            break;
        }
        avail -= n;
        st->in_period += n;
        if (st->in_period >= st->period_bytes) {
            st->in_period = 0;
            bst_audio_period_done(s, st);
        }
    }
}

static void bst_audio_capture_update(BstAudioState *s);
static void bst_audio_close_capture(BstAudioState *s);
static void bst_audio_wd_arm(BstAudioState *s);

/* most completed-but-unconsumed periods we let pile up before the ring would wrap */
static uint32_t bst_audio_cap_limit(BstAudStream *st)
{
    uint32_t n = st->period_bytes ? st->buffer_bytes / st->period_bytes : 1;
    return MAX(1u, n - 1);
}

/* audio backend read: copy what the host input delivered into the capture ring */
static void bst_audio_in_cb(void *opaque, int avail)
{
    BstAudioState *s = opaque;
    BstAudStream *st = &s->cap;

    if (s->x_mic_drop) {
        return;
    }
    while (avail > 0 && st->running && st->period_bytes && s->cap_voice) {
        if (st->pending >= bst_audio_cap_limit(st)) {
            break;      /* the guest is behind: leave the rest in QEMU's buffer */
        }
        uint32_t off = (uint32_t)((st->n * st->period_bytes + st->in_period) %
                                  st->buffer_bytes);
        uint32_t contig = MIN(st->period_bytes - st->in_period,
                              st->buffer_bytes - off);
        size_t n = audio_be_read(s->audio_be, s->cap_voice,
                                 s->shm + AUD_CAP_RING + off,
                                 MIN((uint32_t)avail, contig));
        if (n == 0) {
            break;
        }
        avail -= n;
        s->wd_rx += n;
        st->in_period += n;
        if (st->in_period >= st->period_bytes) {
            st->in_period = 0;
            bst_audio_period_done(s, st);
        }
    }
}

static AudioFormat bst_audio_fmt(uint32_t bits)
{
    switch (bits) {
    case 8:
        return AUDIO_FORMAT_S8;
    case 32:
        return AUDIO_FORMAT_S32;
    default:
        return AUDIO_FORMAT_S16;
    }
}

static void bst_audio_apply_volume(BstAudioState *s);

static void bst_audio_open_voice(BstAudioState *s)
{
    BstAudStream *st = &s->play;
    struct audsettings as = {
        .freq = (int)st->rate,
        .nchannels = (int)MIN(st->channels, 8u),
        .fmt = bst_audio_fmt(st->bits),
        .big_endian = false,
    };

    if (!s->audio_be) {
        return;
    }
    s->voice = audio_be_open_out(s->audio_be, s->voice, "bstaudio", s,
                                 bst_audio_out_cb, &as);
    bst_audio_apply_volume(s);
    fprintf(stderr, "[bstaudio] playback voice %s: %u Hz, %u ch, %u bit\n",
            s->voice ? "open" : "FAILED", st->rate, st->channels, st->bits);
}

static void bst_audio_timer_arm(BstAudStream *st);

/* (re)start the stall watchdog: one tick per period while the input is open */
static void bst_audio_wd_arm(BstAudioState *s)
{
    BstAudStream *st = &s->cap;

    s->wd_rx = 0;
    s->wd_idle = 0;
    s->wd_seen_data = false;
    s->wd_stalled = false;
    if (st->bytes_per_sec && st->period_bytes) {
        timer_mod(st->timer, qemu_clock_get_ns(QEMU_CLOCK_REALTIME) +
                  (int64_t)st->period_bytes * NANOSECONDS_PER_SECOND / st->bytes_per_sec);
    }
}

static void bst_audio_close_capture(BstAudioState *s)
{
    if (s->cap_voice) {
        audio_be_set_active_in(s->audio_be, s->cap_voice, false);
        audio_be_close_in(s->audio_be, s->cap_voice);
        s->cap_voice = NULL;
        fprintf(stderr, "[bstaudio] capture: host input CLOSED\n");
    }
}

static void bst_audio_silence_start(BstAudStream *st)
{
    st->in_period = 0;
    st->t0_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    st->t_n = 0;
    bst_audio_timer_arm(st);
}

/* open the host input voice; a watchdog retry is not a new session */
static bool bst_audio_open_cap_voice(BstAudioState *s)
{
    BstAudStream *st = &s->cap;
    struct audsettings as = {
        .freq = (int)st->rate,
        .nchannels = (int)MIN(st->channels, 8u),
        .fmt = bst_audio_fmt(st->bits),
        .big_endian = false,
    };

    s->cap_voice = audio_be_open_in(s->audio_be, NULL, "bstaudio-cap", s,
                                    bst_audio_in_cb, &as);
    if (!s->cap_voice) {
        return false;
    }
    audio_be_set_active_in(s->audio_be, s->cap_voice, true);
    fprintf(stderr, "[bstaudio] capture: host input %s %u Hz, %u ch, %u bit\n",
            s->cap_counted ? "REOPENED" : "OPENED", st->rate, st->channels, st->bits);
    if (!s->cap_counted) {              /* retries are not new sessions */
        s->cap_counted = true;
        s->cap_sessions++;
    }
    s->cap_retry = false;
    return true;
}

/* the input failed: keep trying from the silence path, 5 s, 10 s ... up to 60 s apart (each
 * attempt makes QEMU's audio core log "Could not create a backend", and on dsound with no
 * recording device at start-up the capture object does not exist, so it cannot succeed) */
static void bst_audio_retry_arm(BstAudioState *s, int64_t now)
{
    if (!s->cap_retry) {
        s->cap_retry_delay_ns = 5 * NANOSECONDS_PER_SECOND;
    }
    s->cap_retry = true;
    s->cap_retry_ns = now + s->cap_retry_delay_ns;
}

/* make the capture source match (guest capturing) x (mic allowed): host input
 * voice, or the silence timer */
static void bst_audio_capture_update(BstAudioState *s)
{
    BstAudStream *st = &s->cap;

    if (!st->running || !s->mic || !s->audio_be) {
        bool was_open = s->cap_voice != NULL;
        s->cap_retry = false;
        bst_audio_close_capture(s);
        if (st->running && (was_open || !timer_pending(st->timer))) {
            bst_audio_silence_start(st);
            fprintf(stderr, "[bstaudio] capture: silence (%s)\n",
                    !s->audio_be ? "no audiodev" : "microphone disabled");
        }
        return;
    }
    if (s->cap_voice) {
        return;
    }
    timer_del(st->timer);
    st->in_period = 0;
    if (bst_audio_open_cap_voice(s)) {
        bst_audio_wd_arm(s);
    } else {
        fprintf(stderr, "[bstaudio] capture: host input open FAILED, silence (retrying, backing off to 60 s)\n");
        bst_audio_retry_arm(s, qemu_clock_get_ns(QEMU_CLOCK_REALTIME));
        bst_audio_silence_start(st);
    }
}

static bool bst_audio_get_mic(Object *obj, Error **errp)
{
    return BST_AUDIO(obj)->mic;
}

static void bst_audio_set_mic(Object *obj, bool val, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    if (s->mic != val) {
        s->mic = val;
        fprintf(stderr, "[bstaudio] microphone %s\n", val ? "enabled" : "disabled");
        bst_audio_capture_update(s);
    }
}

static void bst_audio_get_sessions(Object *obj, Visitor *v, const char *name,
                                   void *opaque, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    visit_type_uint32(v, name, &s->cap_sessions, errp);
}

static bool bst_audio_get_drop(Object *obj, Error **errp)
{
    return BST_AUDIO(obj)->x_mic_drop;
}

static void bst_audio_set_drop(Object *obj, bool val, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    s->x_mic_drop = val;
    fprintf(stderr, "[bstaudio] test: host input %s\n", val ? "DROPPED (simulated dead input)"
                                                          : "restored");
}

static bool bst_audio_get_capture_active(Object *obj, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    return s->cap.running && s->cap_voice != NULL;
}

/* ------------------------------------------- host volume (front-end) */

static void bst_audio_apply_volume(BstAudioState *s)
{
    uint8_t v = (uint8_t)((MIN(s->volume, 100u) * 255u + 50u) / 100u);
    if (s->audio_be && s->voice) {
        audio_be_set_volume_out_lr(s->audio_be, s->voice, s->muted, v, v);
    }
}

static void bst_audio_get_volume(Object *obj, Visitor *v, const char *name,
                                 void *opaque, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    visit_type_uint8(v, name, &s->volume, errp);
}

static void bst_audio_set_volume(Object *obj, Visitor *v, const char *name,
                                 void *opaque, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    uint8_t val;
    if (!visit_type_uint8(v, name, &val, errp)) {
        return;
    }
    s->volume = MIN(val, 100);
    bst_audio_apply_volume(s);
}

static bool bst_audio_get_muted(Object *obj, Error **errp)
{
    return BST_AUDIO(obj)->muted;
}

static void bst_audio_set_muted(Object *obj, bool val, Error **errp)
{
    BstAudioState *s = BST_AUDIO(obj);
    s->muted = val;
    bst_audio_apply_volume(s);
}

/* --------------------------------------------- real-time pacing timer */

static void bst_audio_timer_arm(BstAudStream *st)
{
    if (!st->running || !st->bytes_per_sec || !st->period_bytes) {
        return;
    }
    int64_t per_ns = (int64_t)st->period_bytes * NANOSECONDS_PER_SECOND /
                     st->bytes_per_sec;
    timer_mod(st->timer, st->t0_ns + (int64_t)(st->t_n + 1) * per_ns);
}

static void bst_audio_play_tick(void *opaque)
{
    BstAudioState *s = opaque;
    BstAudStream *st = &s->play;

    if (!st->running) {
        return;
    }
    st->t_n++;
    bst_audio_period_done(s, st);           /* no backend: drop the period */
    bst_audio_timer_arm(st);
}

/* complete the current capture period with zeros (silence) */
static void bst_audio_cap_zero_rest(BstAudioState *s)
{
    BstAudStream *st = &s->cap;

    while (st->in_period < st->period_bytes) {
        uint32_t off = (uint32_t)((st->n * st->period_bytes + st->in_period) %
                                  st->buffer_bytes);
        uint32_t len = MIN(st->period_bytes - st->in_period, st->buffer_bytes - off);
        memset(s->shm + AUD_CAP_RING + off, 0, len);
        st->in_period += len;
    }
    st->in_period = 0;
    bst_audio_period_done(s, st);
}

/* The host input is open: the backend's read callback paces the periods. If it stops
 * delivering (device unplugged, backend failure) the guest's recording would block, so
 * after 5 idle ticks (one per period; 25 before the first data, dsound starts slowly) this
 * fills silence at the period rate (a tick with less than a quarter period of bytes counts
 * as idle). The stall ends once a whole period's worth of bytes came from the callback
 * within two ticks (a trickle is not recovery); until then every tick completes the
 * current period with zeros, paced from an epoch. While stalled the input is reopened every
 * 5 s (no new session); if the reopen fails the silence path keeps retrying (cap_retry). */
static void bst_audio_cap_watchdog(BstAudioState *s)
{
    BstAudStream *st = &s->cap;
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    int64_t per_ns = (int64_t)st->period_bytes * NANOSECONDS_PER_SECOND /
                     MAX(st->bytes_per_sec, 1u);
    bool rx = s->wd_rx >= st->period_bytes / 4;   /* a trickle does not count as data */
    bool backlog = st->pending >= bst_audio_cap_limit(st);

    if (!s->wd_stalled) {
        if (rx) {
            s->wd_seen_data = true;
            s->wd_idle = 0;
        } else if (backlog) {
            s->wd_idle = 0;             /* the guest is the slow side, not a stall */
        } else if (++s->wd_idle >= (s->wd_seen_data ? 5u : 25u)) {
            s->wd_stalled = true;
            s->wd_stall_ns = now;
            s->wd_rx_prev = 0;
            s->wd_t0_ns = now - per_ns;     /* the fill below is the first period of the epoch */
            s->wd_tn = 0;
            fprintf(stderr, "[bstaudio] capture: host input STALLED, filling silence\n");
        }
        s->wd_rx = 0;
        if (!s->wd_stalled) {
            timer_mod(st->timer, now + per_ns);
            return;
        }
    } else {
        uint64_t two = s->wd_rx_prev + s->wd_rx;      /* a period's worth within 2 ticks */
        s->wd_rx_prev = s->wd_rx;
        s->wd_rx = 0;
        if (two >= st->period_bytes) {
            s->wd_stalled = false;
            s->wd_idle = 0;
            fprintf(stderr, "[bstaudio] capture: host input delivering again\n");
            timer_mod(st->timer, now + per_ns);
            return;
        }
    }
    if (!backlog) {
        bst_audio_cap_zero_rest(s);
        s->wd_tn++;
    }
    if (now - s->wd_stall_ns > 5 * NANOSECONDS_PER_SECOND) {
        s->wd_stall_ns = now;
        fprintf(stderr, "[bstaudio] capture: retrying the host input\n");
        bst_audio_close_capture(s);
        if (!bst_audio_open_cap_voice(s)) {
            fprintf(stderr, "[bstaudio] capture: host input reopen FAILED, silence (retrying, backing off to 60 s)\n");
            s->wd_stalled = false;
            bst_audio_retry_arm(s, now);
            bst_audio_silence_start(st);
            return;
        }
        s->wd_rx = 0;
        s->wd_rx_prev = 0;
    }
    int64_t next = s->wd_t0_ns + (int64_t)(s->wd_tn + 1) * per_ns;   /* paced from the epoch */
    if (next <= now) {
        s->wd_t0_ns = now - per_ns;
        s->wd_tn = 0;
        next = now;
        if (backlog) {
            next = now + per_ns;
        }
    }
    timer_mod(st->timer, next);
}

static void bst_audio_cap_tick(void *opaque)
{
    BstAudioState *s = opaque;
    BstAudStream *st = &s->cap;

    if (!st->running) {
        return;
    }
    if (s->cap_voice) {
        bst_audio_cap_watchdog(s);
        return;
    }
    /* no capture source: produce one period of silence */
    bst_audio_cap_zero_rest(s);
    st->t_n++;
    if (s->cap_retry && s->mic && s->audio_be) {      /* the input failed: try it again */
        int64_t now = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
        if (now >= s->cap_retry_ns) {
            s->cap_retry_delay_ns = MIN(s->cap_retry_delay_ns * 2,
                                        60 * NANOSECONDS_PER_SECOND);
            s->cap_retry_ns = now + s->cap_retry_delay_ns;
            if (bst_audio_open_cap_voice(s)) {
                bst_audio_wd_arm(s);
                s->wd_seen_data = true;             /* no slow-start grace on a retry */
                return;
            }
        }
    }
    bst_audio_timer_arm(st);
}

static void bst_audio_start(BstAudStream *st)
{
    st->running = true;
    st->t0_ns = qemu_clock_get_ns(QEMU_CLOCK_REALTIME);
    st->t_n = 0;
}

/* ------------------------------------------------------------- commands */

static bool bst_audio_config(BstAudioState *s, BstAudStream *st,
                             uint32_t cnt_off, const uint8_t *c)
{
    /* Android 13's driver (kernel 5.15, Tiramisu64) puts one more u32 at +0x0c (28 seen),
     * so its fields start 4 bytes later (issue #9: it was read as "28 Hz, 48000 bit" and
     * refused). Kernel 4.x images put the sample rate at +0x0c. Tell them apart by
     * whether +0x0c or +0x10 holds a sample rate. */
    uint32_t b = 0x0c;
    uint32_t r0 = ldl_le_p(c + 0x0c), r1 = ldl_le_p(c + 0x10);
    if (r0 < 8000 && r1 >= 8000 && r1 <= 384000) {
        b = 0x10;
    }
    st->rate = ldl_le_p(c + b);
    st->bits = ldl_le_p(c + b + 0x04);
    st->channels = ldl_le_p(c + b + 0x08);
    st->buffer_bytes = ldl_le_p(c + b + 0x0c);
    st->period_bytes = ldl_le_p(c + b + 0x10);
    st->bytes_per_sec = ldl_le_p(c + b + 0x14);
    st->frame_bytes = ldl_le_p(c + b + 0x18);
    fprintf(stderr, "[bstaudio] config %u Hz, %u bit, %u ch, ring %u, period %u, %u B/s, "
            "frame %u\n", st->rate, st->bits, st->channels, st->buffer_bytes,
            st->period_bytes, st->bytes_per_sec, st->frame_bytes);
    if (!st->buffer_bytes || st->buffer_bytes > AUD_RING_MAX ||
        !st->period_bytes || st->period_bytes > st->buffer_bytes) {
        fprintf(stderr, "[bstaudio] bad config buffer=%u period=%u, raw:",
                st->buffer_bytes, st->period_bytes);
        for (int i = 0; i < 0x40; i += 4) {
            fprintf(stderr, " %08x", ldl_le_p(c + i));
        }
        fprintf(stderr, "\n");
        st->configured = false;
        return false;
    }
    st->configured = true;
    st->running = false;
    st->n = st->done = st->pending = st->in_period = 0;
    stl_le_p(s->shm + cnt_off, 0);
    timer_del(st->timer);
    return true;
}

static void bst_audio_command(BstAudioState *s)
{
    const uint8_t *c = s->shm + AUD_CMD;
    uint32_t op = ldl_le_p(c);

    s->cmds++;
    switch (op) {
    case 3:     /* playback config */
        if (bst_audio_config(s, &s->play, AUD_PLAY_COUNT, c)) {
            bst_audio_open_voice(s);
            /* park: a spurious shared-IRQ ISR run now sees delta 0 */
            stl_le_p(s->shm + AUD_EVT_TYPE, EVT_PLAY);
        }
        break;
    case 4:     /* playback start */
        if (s->play.configured) {
            bst_audio_start(&s->play);
            if (s->voice) {
                audio_be_set_active_out(s->audio_be, s->voice, true);
            } else {
                bst_audio_timer_arm(&s->play);
            }
        }
        break;
    case 5:     /* playback stop */
        s->play.running = false;
        timer_del(s->play.timer);
        if (s->voice) {
            audio_be_set_active_out(s->audio_be, s->voice, false);
        }
        break;
    case 0xa:   /* capture config */
        s->cap.running = false;
        bst_audio_close_capture(s);
        if (bst_audio_config(s, &s->cap, AUD_CAP_COUNT, c)) {
            stl_le_p(s->shm + AUD_EVT_TYPE, EVT_CAP);
        }
        break;
    case 0xb:   /* capture start */
        if (s->cap.configured) {
            bst_audio_start(&s->cap);
            s->cap_counted = false;
            s->cap_retry = false;
            fprintf(stderr, "[bstaudio] capture start (mic %s)\n",
                    s->mic ? "on" : "off");
            bst_audio_capture_update(s);
        }
        break;
    case 0xc:   /* capture stop */
        s->cap.running = false;
        s->cap_retry = false;
        timer_del(s->cap.timer);
        bst_audio_close_capture(s);
        fprintf(stderr, "[bstaudio] capture stop\n");
        break;
    default:    /* 1/8 init, 2/9 fini, 6 data available: nothing to do */
        break;
    }
    if (s->cmds <= 12 && op != 6) {
        fprintf(stderr, "[bstaudio] cmd op=%u\n", op);
    }
}

/* ------------------------------------------------------------------ BAR0 */

static uint64_t bst_audio_bar0_read(void *opaque, hwaddr addr, unsigned size)
{
    return 0;   /* the driver reads nothing back */
}

static void bst_audio_bar0_write(void *opaque, hwaddr addr, uint64_t val,
                                 unsigned size)
{
    BstAudioState *s = opaque;

    switch (addr) {
    case 0x00:
        bst_audio_command(s);
        break;
    case 0x08:
        pci_set_irq(PCI_DEVICE(s), 0);
        s->irq_busy = false;
        bst_audio_deliver(s);
        break;
    default:
        break;
    }
}

static const MemoryRegionOps bst_audio_bar0_ops = {
    .read = bst_audio_bar0_read,
    .write = bst_audio_bar0_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 1,
    .valid.max_access_size = 4,
    .impl.min_access_size = 4,
    .impl.max_access_size = 4,
};

static void bst_audio_reset(DeviceState *dev)
{
    BstAudioState *s = BST_AUDIO(dev);

    s->play.running = s->cap.running = false;
    timer_del(s->play.timer);
    timer_del(s->cap.timer);
    if (s->voice) {
        audio_be_set_active_out(s->audio_be, s->voice, false);
    }
    bst_audio_close_capture(s);
    s->play.pending = s->cap.pending = 0;
    s->play.done = s->cap.done = 0;
    s->play.n = s->cap.n = 0;
    s->play.in_period = s->cap.in_period = 0;
    s->wd_stalled = false;
    s->cap_retry = false;
    s->irq_busy = false;
    if (s->shm) {
        stl_le_p(s->shm + AUD_EVT_TYPE, 0);
        stl_le_p(s->shm + AUD_CAP_COUNT, 0);
        stl_le_p(s->shm + AUD_PLAY_COUNT, 0);
    }
}

static void bst_audio_realize(PCIDevice *pdev, Error **errp)
{
    BstAudioState *s = BST_AUDIO(pdev);
    static unsigned instance;
    uint8_t *pci_conf = pdev->config;

    pci_config_set_interrupt_pin(pci_conf, 1);

    memory_region_init_io(&s->bar0, OBJECT(s), &bst_audio_bar0_ops, s,
                          "bstaudio-bar0", BST_AUDIO_BAR0_SIZE);
    pci_register_bar(pdev, 0, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar0);

    snprintf(s->shm_name, sizeof(s->shm_name), "bstaudio-shm-%u",
             instance++);
    if (!memory_region_init_ram(&s->bar1, OBJECT(s), s->shm_name,
                                BST_AUDIO_BAR1_SIZE, errp)) {
        return;
    }
    pci_register_bar(pdev, 1, PCI_BASE_ADDRESS_SPACE_MEMORY, &s->bar1);

    s->shm = memory_region_get_ram_ptr(&s->bar1);
    memset(s->shm, 0, BST_AUDIO_BAR1_SIZE);

    s->volume = 100;
    s->play.timer = timer_new_ns(QEMU_CLOCK_REALTIME, bst_audio_play_tick, s);
    s->cap.timer = timer_new_ns(QEMU_CLOCK_REALTIME, bst_audio_cap_tick, s);

    if (s->audio_be && !audio_be_check(&s->audio_be, errp)) {
        return;
    }
    fprintf(stderr, "[bstaudio] realized (%s)\n",
            s->audio_be ? "audio backend attached" : "no audiodev: silent pacing");
}

static const Property bst_audio_props[] = {
    DEFINE_AUDIO_PROPERTIES(BstAudioState, audio_be),
};

static void bst_audio_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    PCIDeviceClass *k = PCI_DEVICE_CLASS(klass);

    k->realize = bst_audio_realize;
    device_class_set_legacy_reset(dc, bst_audio_reset);
    object_class_property_add(klass, "volume", "uint8", bst_audio_get_volume,
                              bst_audio_set_volume, NULL, NULL);
    object_class_property_add_bool(klass, "muted", bst_audio_get_muted,
                                   bst_audio_set_muted);
    object_class_property_add_bool(klass, "mic", bst_audio_get_mic,
                                   bst_audio_set_mic);
    object_class_property_add_bool(klass, "capture-active",
                                   bst_audio_get_capture_active, NULL);
    object_class_property_add(klass, "capture-sessions", "uint32",
                              bst_audio_get_sessions, NULL, NULL, NULL);
    object_class_property_add_bool(klass, "x-mic-drop", bst_audio_get_drop,
                                   bst_audio_set_drop);
    k->vendor_id = 0xb574;
    k->device_id = 0x100d;
    k->revision = 0;
    k->class_id = 0x0000;
    dc->desc = "BlueStacks bstaudio PCI audio device";
    /* not hot-pluggable: a guest-side ACPI eject (PIIX4 port 0xae08) would free it with
     * its timers/BHs/threads still live (NOTES 10ad) */
    dc->hotpluggable = false;
    device_class_set_props(dc, bst_audio_props);
    set_bit(DEVICE_CATEGORY_SOUND, dc->categories);
}

static const TypeInfo bst_audio_types[] = {
    {
        .name          = TYPE_BST_AUDIO,
        .parent        = TYPE_PCI_DEVICE,
        .instance_size = sizeof(BstAudioState),
        .class_init    = bst_audio_class_init,
        .interfaces = (const InterfaceInfo[]) {
            { INTERFACE_CONVENTIONAL_PCI_DEVICE },
            { },
        },
    },
};

DEFINE_TYPES(bst_audio_types)
