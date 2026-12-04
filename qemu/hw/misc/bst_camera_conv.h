/*
 * bstcamera helpers with no QEMU dependency (NOTES 10ad, docs/re/camera_spec.md):
 * the guest-size rules, the BAR2 slot layout and HD-Player's BGRA -> YUYV conversion.
 * Included by bst_camera.c and by qemu/tests/camera_conv_test.c (selftest compares
 * the test's output with openstacks/camera.py's pure-Python reference).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#ifndef BST_CAMERA_CONV_H
#define BST_CAMERA_CONV_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#define BSTCAM_MIN_W        64
#define BSTCAM_MIN_H        48
#define BSTCAM_MAX_W        1280
#define BSTCAM_MAX_H        720
#define BSTCAM_BAR2_SIZE    0x400000u       /* 4 MiB: QEMU wants a power of two (HP: 0x384000) */
#define BSTCAM_GUEST_PAGE   4096u

/* frame staging area shared with the front-end: one header page, then two BGRA halves */
#define BSTCAM_SHM_HDR      4096u
#define BSTCAM_SHM_HALF     (BSTCAM_MAX_W * BSTCAM_MAX_H * 4u)
#define BSTCAM_SHM_SIZE     (BSTCAM_SHM_HDR + 2u * BSTCAM_SHM_HALF)

static inline uint32_t bstcam_page_align(uint32_t v)
{
    return (v + BSTCAM_GUEST_PAGE - 1) & ~(BSTCAM_GUEST_PAGE - 1);
}

/* Bytes of one guest frame slot: videobuf places buffer i at i * PAGE_ALIGN(2wh). */
static inline uint32_t bstcam_slot_bytes(uint32_t w, uint32_t h)
{
    return bstcam_page_align(w * h * 2u);
}

/* A size the host serves: the driver's own limits (w 64..1280, h 48..720), an even width
 * (YUYV carries pixel pairs) and both slots inside BAR2. The guest writes WIDTH/HEIGHT
 * directly, so everything derived from them must pass this first. */
static inline bool bstcam_size_ok(uint32_t w, uint32_t h)
{
    if (w < BSTCAM_MIN_W || w > BSTCAM_MAX_W || h < BSTCAM_MIN_H || h > BSTCAM_MAX_H ||
        (w & 1)) {
        return false;
    }
    return 2ull * bstcam_slot_bytes(w, h) <= BSTCAM_BAR2_SIZE;
}

static inline uint32_t bstcam_slot_offset(unsigned slot, uint32_t w, uint32_t h)
{
    return slot * bstcam_slot_bytes(w, h);
}

static inline uint8_t bstcam_clamp(int32_t v)
{
    return v < 0 ? 0 : v > 255 ? 255 : (uint8_t)v;
}

/* HD-Player's BGRA -> YUYV (HP 0x140178f50): BT.601 limited range, 16.16 fixed point,
 * U/V from the even pixel of each pair. mirror: horizontal flip (BAR0+0x38 != 0; the
 * HALs set it for the back camera). src: w*h pixels, B,G,R,X bytes, src_stride bytes per
 * row; dst: w*h*2 bytes. */
static inline void bstcam_bgra_to_yuyv(const uint8_t *src, size_t src_stride, uint8_t *dst,
                                       uint32_t w, uint32_t h, bool mirror)
{
    for (uint32_t y = 0; y < h; y++) {
        const uint8_t *row = src + (size_t)y * src_stride;
        uint8_t *out = dst + (size_t)y * w * 2u;
        for (uint32_t x = 0; x < w; x += 2) {
            const uint8_t *p0 = row + 4u * (mirror ? w - 1 - x : x);
            const uint8_t *p1 = row + 4u * (mirror ? w - 2 - x : x + 1);
            int32_t b = p0[0], g = p0[1], r = p0[2];
            int32_t y0 = ((0x1910 * b + 0x810f * g + 0x41bd * r + 0x8000) >> 16) + 16;
            int32_t u = ((0x7070 * b - 0x4a7e * g - 0x25f2 * r + 0x8000) >> 16) + 128;
            int32_t v = ((0x7070 * r - 0x5e27 * g - 0x1249 * b + 0x8000) >> 16) + 128;
            int32_t y1 = ((0x1910 * p1[0] + 0x810f * p1[1] + 0x41bd * p1[2] + 0x8000) >> 16)
                         + 16;
            out[0] = bstcam_clamp(y0);
            out[1] = bstcam_clamp(u);
            out[2] = bstcam_clamp(y1);
            out[3] = bstcam_clamp(v);
            out += 4;
        }
    }
}

/* Black in YUYV limited range (Y 16, U/V 128): the frame the guest gets when no host
 * picture is available (front-end not connected, camera not open yet or failed, setting
 * switched off while an app was streaming). */
static inline void bstcam_fill_black(uint8_t *dst, uint32_t w, uint32_t h)
{
    for (size_t i = 0; i < (size_t)w * h * 2u; i += 4) {
        dst[i] = 16;
        dst[i + 1] = 128;
        dst[i + 2] = 16;
        dst[i + 3] = 128;
    }
}

#endif
