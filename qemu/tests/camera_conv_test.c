/*
 * bstcamera host helpers outside QEMU (NOTES 10ad): guest size validation, slot layout and
 * the BGRA -> YUYV converter. Prints "[FAIL] ..." lines and a summary; with an argument
 * "dump W H MIRROR" it prints the YUYV of the pattern below as hex, which selftest compares
 * with openstacks.camera.bgra_to_yuyv.
 *
 *   gcc -std=gnu11 -O1 -Wall -o camera_conv_test qemu/tests/camera_conv_test.c
 */
#include <stdio.h>
#include <stdlib.h>
#include "../hw/misc/bst_camera_conv.h"

static int fails, passes;

#define CHECK(c, ...) do { if (c) { passes++; } else { fails++; printf("[FAIL] " __VA_ARGS__); \
    printf("\n"); } } while (0)

/* the pattern selftest rebuilds in Python: byte i of pixel p = (p * 37 + i * 91 + 13) & 255 */
static void pattern(uint8_t *px, uint32_t w, uint32_t h)
{
    for (uint32_t p = 0; p < w * h; p++) {
        for (int i = 0; i < 4; i++) {
            px[4 * p + i] = (uint8_t)((p * 37 + i * 91 + 13) & 255);
        }
    }
}

int main(int argc, char **argv)
{
    if (argc == 5 && !strcmp(argv[1], "dump")) {
        uint32_t w = atoi(argv[2]), h = atoi(argv[3]);
        uint8_t *src = malloc((size_t)w * h * 4), *dst = malloc((size_t)w * h * 2);
        pattern(src, w, h);
        bstcam_bgra_to_yuyv(src, w * 4, dst, w, h, atoi(argv[4]) != 0);
        for (size_t i = 0; i < (size_t)w * h * 2; i++) {
            printf("%02x", dst[i]);
        }
        printf("\n");
        return 0;
    }

    /* sizes the guest may ask for */
    CHECK(bstcam_size_ok(64, 48), "64x48 rejected");
    CHECK(bstcam_size_ok(1280, 720), "1280x720 rejected");
    CHECK(bstcam_size_ok(320, 180), "320x180 rejected");
    CHECK(!bstcam_size_ok(1282, 720), "1282 wide accepted");
    CHECK(!bstcam_size_ok(1280, 722), "722 high accepted");
    CHECK(!bstcam_size_ok(62, 48), "62 wide accepted");
    CHECK(!bstcam_size_ok(64, 46), "46 high accepted");
    CHECK(!bstcam_size_ok(641, 480), "odd width accepted");
    CHECK(!bstcam_size_ok(0, 0), "0x0 accepted");
    CHECK(!bstcam_size_ok(0xffffffffu, 0xffffffffu), "huge accepted");
    CHECK(!bstcam_size_ok(0x80000000u, 2), "overflowing width accepted");
    /* every accepted size keeps both slots inside BAR2 */
    for (uint32_t w = BSTCAM_MIN_W; w <= BSTCAM_MAX_W; w += 2) {
        for (uint32_t h = BSTCAM_MIN_H; h <= BSTCAM_MAX_H; h++) {
            if (bstcam_size_ok(w, h) &&
                (uint64_t)bstcam_slot_offset(1, w, h) + (uint64_t)w * h * 2 > BSTCAM_BAR2_SIZE) {
                CHECK(0, "%ux%u slot 1 outside BAR2", w, h);
            }
        }
    }
    CHECK(bstcam_slot_offset(1, 1280, 720) == 0x1c2000, "1280x720 slot 1 at 0x%x",
          bstcam_slot_offset(1, 1280, 720));
    CHECK(bstcam_slot_offset(1, 640, 480) == 0x96000, "640x480 slot 1 at 0x%x",
          bstcam_slot_offset(1, 640, 480));
    CHECK(BSTCAM_SHM_HALF >= 1280u * 720 * 4, "staging half too small");

    /* colours: black, white, pure red/green/blue (BT.601 limited range) */
    static const struct { uint8_t b, g, r, y, u, v; } col[] = {
        {0, 0, 0, 16, 128, 128}, {255, 255, 255, 235, 128, 128},
        {0, 0, 255, 82, 90, 240}, {0, 255, 0, 145, 54, 34}, {255, 0, 0, 41, 240, 110},
    };
    for (unsigned i = 0; i < sizeof(col) / sizeof(col[0]); i++) {
        uint8_t px[8] = {col[i].b, col[i].g, col[i].r, 0, col[i].b, col[i].g, col[i].r, 0};
        uint8_t o[4];
        bstcam_bgra_to_yuyv(px, 8, o, 2, 1, false);
        CHECK(abs(o[0] - col[i].y) <= 1 && abs(o[1] - col[i].u) <= 1 &&
              abs(o[2] - col[i].y) <= 1 && abs(o[3] - col[i].v) <= 1,
              "colour %u -> %u %u %u %u", i, o[0], o[1], o[2], o[3]);
    }
    /* mirror: a white left half becomes a white right half */
    {
        uint8_t px[4 * 4], o[8];
        memset(px, 0, sizeof(px));
        memset(px, 255, 8);
        bstcam_bgra_to_yuyv(px, 16, o, 4, 1, true);
        CHECK(o[0] < 20 && o[2] < 20 && o[4] > 230 && o[6] > 230, "mirror %u %u %u %u",
              o[0], o[2], o[4], o[6]);
    }
    {
        uint8_t b[64 * 48 * 2];
        bstcam_fill_black(b, 64, 48);
        CHECK(b[0] == 16 && b[1] == 128 && b[sizeof(b) - 2] == 16 && b[sizeof(b) - 1] == 128,
              "black frame");
    }
    printf("summary: %d passed, %d failed\n", passes, fails);
    return fails ? 1 : 0;
}
