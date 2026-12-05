/* Standalone test of the typed gcall builder (qemu/hw/misc/ost_gcal_typed.h): the allow lists,
 * the `gm` line grammar, size limits, strictness (trailing/double spaces, bad numbers and
 * base64, NUL in a string) and the exact bytes of the spec's examples.
 *   gcc -std=gnu11 -O1 -Wall -o gcal_typed_test gcal_typed_test.c && ./gcal_typed_test */
#include <stdio.h>
#include "../hw/misc/ost_gcal_typed.h"

static int fails, total;
static char g_tag[OST_GCAL_TAG_MAX];

static void check(bool ok, const char *what)
{
    total++;
    if (!ok) {
        fails++;
        printf("[FAIL] %s\n", what);
    }
}

static const char *build(const char *line, uint32_t max, uint8_t *m, uint32_t *len)
{
    *len = 0;
    return ost_gcal_build(line, max, m, len, g_tag);
}

int main(void)
{
    static uint8_t m[OST_GCAL_MAX];
    uint32_t len;
    static char big[8192];

    /* spec 3.1: LaunchUrl "https://a.b" */
    check(!build("1012 saHR0cHM6Ly9hLmI=", 0x412, m, &len) && len == 0x18 &&
          m[0] == 0xf4 && m[1] == 0x03 && m[4] == 0x18 && m[8] == 0x0c &&
          !memcmp(m + 12, "https://a.b", 12), "LaunchUrl bytes (spec 3.1)");
    /* InstallApk with three strings: total = n1+n2+n3+0x14 */
    check(build("1007 sYS5hcGs= c2lk c3Jj", 0x412, m, &len) != NULL, "token without a kind");
    check(!build("1007 sYS5hcGs= sc2lk sc3Jj", 0x412, m, &len) && len == 0x14 + 6 + 4 + 4,
          "InstallApk length");
    check(!build("1011 sYS5i s s", 0x412, m, &len) && len == 8 + 8 + 5 + 5, "empty strings: u32 1 + NUL");
    /* integers and 64-bit values */
    check(build("1022 i7", 0x41b, m, &len) != NULL, "0x3fe is not a gm opcode");
    check(build("1034 i1", 0x41b, m, &len) != NULL, "0x40a is not a gm opcode");
    check(!build("1033 sYQ==", 0x41b, m, &len) && len == 8 + 4 + 2 && m[12] == 'a' && m[13] == 0,
          "StopApp");
    check(!build("1050", 0x41b, m, &len) && len == 8, "no arguments");

    /* allow list and range */
    check(build("1000 sYQ==", 0x41b, m, &len) != NULL, "0x3e8 SetDeviceProfile refused");
    check(build("1001 sYQ==", 0x41b, m, &len) != NULL, "0x3e9 refused");
    check(build("1017 sYQ==", 0x41b, m, &len) != NULL, "0x3f9 clipboard refused");
    check(build("1026 sYQ==", 0x41b, m, &len) != NULL, "0x402 refused");
    check(build("1049 sYQ==", 0x412, m, &len) != NULL, "0x419 above a Pie/Rvc range refused");
    check(!build("1049 sYQ==", 0x41b, m, &len), "0x419 on Tiramisu");
    check(build("99999999999999999999 sYQ==", 0x41b, m, &len) != NULL, "huge opcode");
    check(build("-1 sYQ==", 0x41b, m, &len) != NULL, "negative opcode");
    check(build("", 0x41b, m, &len) != NULL && build("abc", 0x41b, m, &len) != NULL, "no opcode");
    check(build("1012x sYQ==", 0x41b, m, &len) != NULL, "opcode with junk");

    /* grammar */
    check(build("1012 sYQ== ", 0x41b, m, &len) != NULL, "trailing space refused");
    check(build("1012  sYQ==", 0x41b, m, &len) != NULL, "double space refused");
    check(build("1012 ", 0x41b, m, &len) != NULL, "lone trailing space refused");
    check(build("1012 xYQ==", 0x41b, m, &len) != NULL, "unknown token kind");
    check(build("1012 sYQ", 0x41b, m, &len) != NULL, "base64 without padding");
    check(build("1012 sY=Q", 0x41b, m, &len) != NULL, "padding in the middle");
    check(build("1012 sY!Q", 0x41b, m, &len) != NULL, "bad base64 character");
    check(build("1012 sYQ==YQ==", 0x41b, m, &len) != NULL, "data after padding");
    check(build("1012 sYQBh", 0x41b, m, &len) != NULL, "length not a multiple of 4");
    check(build("1012 sQUIAQw==", 0x41b, m, &len) != NULL, "NUL inside a string refused");
    check(build("1050 i", 0x41b, m, &len) != NULL, "i without a number");
    check(build("1050 i-1", 0x41b, m, &len) != NULL, "negative i");
    check(build("1050 i4294967296", 0x41b, m, &len) != NULL, "i over u32");
    check(build("1050 q18446744073709551616", 0x41b, m, &len) != NULL, "q over u64");
    check(build("1050 i1x", 0x41b, m, &len) != NULL, "number with junk");
    check(!build("1050 i4294967295 q18446744073709551615", 0x41b, m, &len) && len == 8 + 4 + 8 &&
          m[8] == 0xff && m[19] == 0xff, "maximum i and q");

    /* size limits: the message stays within the guest's 4 KiB copy */
    {
        /* 4000 bytes of 'A' = base64 of 3000 bytes "AAA..." */
        static uint8_t raw[3300];
        size_t n = 0;
        memset(raw, 'a', sizeof(raw));
        for (size_t i = 0; i < sizeof(raw); i += 3) {
            static const char t[] =
                "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
            uint32_t v = ((uint32_t)raw[i] << 16) | ((uint32_t)raw[i + 1] << 8) | raw[i + 2];
            big[n++] = t[v >> 18]; big[n++] = t[(v >> 12) & 63];
            big[n++] = t[(v >> 6) & 63]; big[n++] = t[v & 63];
        }
        big[n] = 0;
        static char line[20000];
        snprintf(line, sizeof(line), "1012 s%s", big);          /* 3300 bytes: fits in 4096 */
        check(!build(line, 0x41b, m, &len) && len == 8 + 4 + 3300 + 1, "3300-byte string fits");
        snprintf(line, sizeof(line), "1012 s%s s%s", big, big); /* 6600 bytes: does not */
        check(build(line, 0x41b, m, &len) != NULL, "two 3300-byte strings refused");
        /* exactly the limit: 4096 = 8 + 4 + n + 1 */
        n = 4096 - 13;
        static uint8_t exact[4096];
        memset(exact, 'b', n);
        size_t o = 0;
        static char e64[8000];
        static const char t[] =
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        size_t i;
        for (i = 0; i + 3 <= n; i += 3) {
            uint32_t v = ((uint32_t)'b' << 16) | ((uint32_t)'b' << 8) | 'b';
            e64[o++] = t[v >> 18]; e64[o++] = t[(v >> 12) & 63];
            e64[o++] = t[(v >> 6) & 63]; e64[o++] = t[v & 63];
        }
        if (n - i == 1) {            /* 4083 = 3 * 1361 */
            check(0, "test arithmetic");
        }
        e64[o] = 0;
        snprintf(line, sizeof(line), "1012 s%s", e64);
        check(!build(line, 0x41b, m, &len) && len == 4096, "a message of exactly 4096 bytes");
        snprintf(line, sizeof(line), "1012 s%sYQ==", e64);
        check(build(line, 0x41b, m, &len) != NULL, "one byte over 4096 refused");
        /* many integers: 8 + 4 * 1022 = 4096 fits, one more does not */
        size_t p = (size_t)snprintf(line, sizeof(line), "1050");
        for (int k = 0; k < 1022; k++) {
            p += (size_t)snprintf(line + p, sizeof(line) - p, " i1");
        }
        check(!build(line, 0x41b, m, &len) && len == 4096, "1022 integers fill 4096");
        snprintf(line + p, sizeof(line) - p, " i1");
        check(build(line, 0x41b, m, &len) != NULL, "1023 integers refused");
    }

    /* the integer-only g line */
    check(ost_g_op_allowed(0x3ed) && ost_g_op_allowed(0x3f8) && ost_g_op_allowed(0x3fd) &&
          ost_g_op_allowed(0x3fc) && ost_g_op_allowed(0x40a) && ost_g_op_allowed(0x3fe),
          "g: rotation, mouse, accelerometer, pointer, time sync allowed");
    check(!ost_g_op_allowed(0x3e8) && !ost_g_op_allowed(0x3e9) && !ost_g_op_allowed(0x3f9) &&
          !ost_g_op_allowed(0x3ef) && !ost_g_op_allowed(0x3f4) && !ost_g_op_allowed(0x3f1) &&
          !ost_g_op_allowed(0x3fa) && !ost_g_op_allowed(0x402) && !ost_g_op_allowed(0) &&
          !ost_g_op_allowed(0x419), "g: everything else refused");
    check(!ost_gm_op_allowed(0x3ed) && !ost_gm_op_allowed(0x3fe), "gm: no integer opcodes");

    /* request tags: not part of the message, read before anything can fail */
    check(!build("1011 xab12 sYQ==", 0x41b, m, &len) && !strcmp(g_tag, "ab12") && len == 8 + 6,
          "tag is captured and not encoded");
    check(build("1011 xab12 sYQ== !", 0x41b, m, &len) != NULL && !strcmp(g_tag, "ab12"),
          "tag survives a later error");
    check(build("1011 xAB sYQ==", 0x41b, m, &len) != NULL, "tag: upper case refused");
    check(build("1011 x sYQ==", 0x41b, m, &len) != NULL, "tag: empty refused");
    check(build("1011 xab xcd sYQ==", 0x41b, m, &len) != NULL, "tag: twice refused");
    memset(big, 'a', 33);
    big[33] = 0;
    {
        static char l2[8300];
        snprintf(l2, sizeof(l2), "1011 x%s", big);
        check(build(l2, 0x41b, m, &len) != NULL, "tag: 33 characters refused");
        snprintf(l2, sizeof(l2), "1011 x%.32s", big);
        check(!build(l2, 0x41b, m, &len) && strlen(g_tag) == 32, "tag: 32 characters fit");
    }
    check(build("1011x xab", 0x41b, m, &len) != NULL && !strcmp(build("1011x", 0x41b, m, &len), "bad opcode"),
          "opcode with junk: \"bad opcode\" (no E is sent for it)");
    check(!strcmp(build("1000 xab12", 0x41b, m, &len), "opcode not allowed") && !strcmp(g_tag, ""),
          "a refused opcode leaves the tag unread");

    printf("summary: %d passed, %d failed\n", total - fails, fails);
    return fails ? 1 : 0;
}
