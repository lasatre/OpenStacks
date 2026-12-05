/*
 * Typed host->guest calls (gcall) from the controls channel, no QEMU dependencies so that
 * qemu/tests/gcal_typed_test.c can build and run it (docs/re/gcal_commands_spec.md 4.1).
 *
 *   gm <op> <tok>...    tok = i<u32 decimal> | q<u64 decimal> | s<base64 of the bytes, no NUL>
 *                           | x<tag: 1..32 of [0-9a-f], not part of the message>
 *
 * The tag names the request: a refused or dropped one is answered "E <op> <tag>", so the
 * front-end fails exactly that request (put it first: it is read before anything can fail).
 *
 * A string goes out as {u32 len + 1, bytes, NUL}. The whole line is refused on anything odd:
 * an opcode that is not on the allow list or above the image's range, a malformed token (an
 * empty one included: two spaces, a trailing space), a bad number or base64, a NUL inside a
 * string, a message over the guest's 4 KiB copy.
 */
#ifndef OST_GCAL_TYPED_H
#define OST_GCAL_TYPED_H

#include <errno.h>
#include <stddef.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <stdlib.h>

#define OST_GCAL_MAX 0x1000u
#define OST_GCAL_TAG_MAX 33         /* tag characters + NUL */

static inline void ost_put32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}

static inline void ost_put64(uint8_t *p, uint64_t v)
{
    ost_put32(p, (uint32_t)v);
    ost_put32(p + 4, (uint32_t)(v >> 32));
}

/* the opcodes the front-end sends as `gm` lines: SetLocale, InstallApk, LaunchActivity,
 * LaunchUrl, StopApp, AgentImportFiles, AgentExportFiles */
static inline bool ost_gm_op_allowed(uint32_t op)
{
    switch (op) {
    case 0x3ea: case 0x3ef: case 0x3f3: case 0x3f4: case 0x409: case 0x419: case 0x41a:
        return true;
    }
    return false;
}

/* the opcodes of the integer-only `g` line (and `a`, 0x3fc): rotation, native mouse, mouse
 * data, accelerometer, show-pointer; 0x3fe is SynchronizeTime, handled by the caller */
static inline bool ost_g_op_allowed(uint32_t op)
{
    switch (op) {
    case 0x3ed: case 0x3f8: case 0x3fc: case 0x3fd: case 0x3fe: case 0x40a:
        return true;
    }
    return false;
}

/* strict base64 (RFC 4648, padding required); the decoded length, or -1 */
static inline long ost_b64_decode(const char *s, size_t n, uint8_t *out, size_t cap)
{
    static const char tab[] =
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    size_t o = 0;

    if (n % 4) {
        return -1;
    }
    for (size_t i = 0; i < n; i += 4) {
        uint32_t v = 0;
        int pad = 0;
        for (int k = 0; k < 4; k++) {
            char c = s[i + k];
            const char *p;
            if (c == '=') {
                if (i + 4 != n || k < 2) {
                    return -1;
                }
                pad++;
                v <<= 6;
            } else if (pad || c == 0 || !(p = strchr(tab, c))) {
                return -1;
            } else {
                v = (v << 6) | (uint32_t)(p - tab);
            }
        }
        if (o + 3 - pad > cap) {
            return -1;
        }
        out[o++] = (uint8_t)(v >> 16);
        if (pad < 2) {
            out[o++] = (uint8_t)(v >> 8);
        }
        if (pad < 1) {
            out[o++] = (uint8_t)v;
        }
    }
    return (long)o;
}

/* Build the message for the arguments after "gm " into m[OST_GCAL_MAX]. Returns NULL and sets
 * *len_out, or the reason it was refused. */
static inline const char *ost_gcal_build(const char *a, uint32_t gcal_max, uint8_t *m,
                                         uint32_t *len_out, char *tag)
{
    uint32_t len = 8;
    char *end;
    unsigned long op;

    tag[0] = 0;
    if (*a < '0' || *a > '9') {
        return "bad opcode";
    }
    op = strtoul(a, &end, 10);
    if (*end && *end != ' ') {
        return "bad opcode";
    }
    if (op > gcal_max || !ost_gm_op_allowed((uint32_t)op)) {
        return "opcode not allowed";
    }
    a = end;
    while (*a) {
        const char *t, *te;
        char kind;

        if (*a != ' ') {
            return "bad separator";
        }
        t = a + 1;
        if (!*t || *t == ' ') {
            return "bad token";                   /* trailing space, double space */
        }
        kind = *t++;
        te = t;
        while (*te && *te != ' ') {
            te++;
        }
        if (kind == 'i' || kind == 'q') {
            char tmp[24], *e2;
            unsigned long long v;

            if (te == t || te - t >= (ptrdiff_t)sizeof(tmp) || *t < '0' || *t > '9') {
                return "bad number";
            }
            memcpy(tmp, t, (size_t)(te - t));
            tmp[te - t] = 0;
            errno = 0;
            v = strtoull(tmp, &e2, 10);
            if (*e2 || errno == ERANGE || (kind == 'i' && v > 0xffffffffull)) {
                return "bad number";
            }
            if (len + (kind == 'i' ? 4u : 8u) > OST_GCAL_MAX) {
                return "too long";
            }
            if (kind == 'i') {
                ost_put32(m + len, (uint32_t)v);
                len += 4;
            } else {
                ost_put64(m + len, (uint64_t)v);
                len += 8;
            }
        } else if (kind == 'x') {
            size_t n = (size_t)(te - t);

            if (tag[0] || n < 1 || n >= OST_GCAL_TAG_MAX) {
                return "bad tag";
            }
            for (size_t i = 0; i < n; i++) {
                if (!((t[i] >= '0' && t[i] <= '9') || (t[i] >= 'a' && t[i] <= 'f'))) {
                    return "bad tag";
                }
            }
            memcpy(tag, t, n);
            tag[n] = 0;
        } else if (kind == 's') {
            long n;
            if (len + 5 > OST_GCAL_MAX) {
                return "too long";
            }
            n = ost_b64_decode(t, (size_t)(te - t), m + len + 4, OST_GCAL_MAX - len - 5);
            if (n < 0) {
                return "bad base64 or too long";
            }
            if (n && memchr(m + len + 4, 0, (size_t)n)) {
                return "NUL in a string";
            }
            ost_put32(m + len, (uint32_t)n + 1);
            m[len + 4 + n] = 0;
            len += 4 + (uint32_t)n + 1;
        } else {
            return "bad token";
        }
        a = te;
    }
    ost_put32(m, (uint32_t)op);
    ost_put32(m + 4, len);
    *len_out = len;
    return NULL;
}

#endif
