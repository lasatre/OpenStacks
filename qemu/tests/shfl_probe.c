/*
 * shfl_probe - talk to the VBoxSharedFolders HGCM service from inside the guest through
 * /dev/vboxguest, the way a malicious guest program could, bypassing vboxsf.ko (whose
 * VFS never sends ".." or absolute paths). Used to test the host's path confinement and
 * parameter validation on the real device (NOTES 10ab).
 *
 * Build (static, x86_64; OpenStacksDev WSL distro):
 *   gcc -static -O2 -Wall -o shfl_probe qemu/tests/shfl_probe.c
 * Run in the guest as root:
 *   adb push shfl_probe /data/local/tmp/ && adb shell su -c /data/local/tmp/shfl_probe [share]
 *
 * Prints one line per request: the HGCM status (IPRT code) and, for CREATE, the
 * SHFLCREATEPARMS.Result and whether a handle came back.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include <errno.h>
#include <fcntl.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define VBGLREQHDR_VERSION 0x10001
#define IOC_RW(nr, size) _IOC(_IOC_READ | _IOC_WRITE, 'V', (nr), (size))

struct hdr {
    uint32_t cbIn, uVersion, uType;
    int32_t rc;
    uint32_t cbOut, uReserved;
};

struct conn {
    struct hdr h;
    union {
        struct { uint32_t type; char name[128]; } in;
        struct { uint32_t client; } out;
    } u;
};

struct parm {
    uint32_t type;
    union {
        uint32_t v32;
        uint64_t v64;
        struct { uint32_t size; uint64_t ptr; } __attribute__((packed)) lin;
    } __attribute__((packed)) u;
} __attribute__((packed));

struct call {
    struct hdr h;
    uint32_t client, fn, timeout;
    uint8_t intr, res;
    uint16_t cparms;
    struct parm p[8];
} __attribute__((packed));

enum { T32 = 1, T64 = 2, LIN = 4, LIN_IN = 5, LIN_OUT = 6 };

static int g_fd;
static uint32_t g_client;

static int hgcm(uint32_t fn, struct parm *p, int n)
{
    struct call c;
    size_t cb = offsetof(struct call, p) + sizeof(struct parm) * n;
    memset(&c, 0, sizeof(c));
    c.h.cbIn = cb;
    c.h.cbOut = cb;              /* vboxguest requires cbOut == cbIn for calls */
    c.h.uVersion = VBGLREQHDR_VERSION;
    c.h.rc = -225;
    c.client = g_client;
    c.fn = fn;
    c.cparms = n;
    memcpy(c.p, p, sizeof(struct parm) * n);
    if (ioctl(g_fd, IOC_RW(7, cb), &c) < 0) {
        return -10000 - errno;
    }
    memcpy(p, c.p, sizeof(struct parm) * n);
    return c.h.rc;
}

static void p32(struct parm *p, uint32_t v) { p->type = T32; p->u.v32 = v; }
static void p64(struct parm *p, uint64_t v) { p->type = T64; p->u.v64 = v; }
static void plin(struct parm *p, int t, void *buf, uint32_t size)
{
    p->type = t;
    p->u.lin.size = size;
    p->u.lin.ptr = (uintptr_t)buf;
}

/* SHFLSTRING with explicit u16Size/u16Length (to forge bad ones) */
static uint8_t *mkstr(const char *s, size_t len, int size_delta, int len_delta, uint32_t *cb)
{
    uint8_t *b = calloc(1, 4 + len + 64);
    uint16_t usize = (uint16_t)(len + 1 + size_delta), ulen = (uint16_t)(len + len_delta);
    memcpy(b, &usize, 2);
    memcpy(b + 2, &ulen, 2);
    memcpy(b + 4, s, len);
    *cb = 4 + len + 1;
    return b;
}

static uint32_t g_root;

/* CREATE: returns status, *result, *handle */
static int create(const char *path, size_t len, uint32_t flags, uint32_t *result,
                  uint64_t *handle, int size_delta, int len_delta)
{
    uint8_t parms[108];
    uint32_t cbs;
    uint8_t *str = mkstr(path, len, size_delta, len_delta, &cbs);
    struct parm p[3];
    int rc;
    uint64_t nil = ~0ULL;

    memset(parms, 0, sizeof(parms));
    memcpy(parms, &nil, 8);
    memcpy(parms + 12, &flags, 4);
    p32(&p[0], g_root);
    plin(&p[1], LIN_IN, str, cbs);
    plin(&p[2], LIN, parms, sizeof(parms));
    rc = hgcm(3, p, 3);
    memcpy(handle, parms, 8);
    memcpy(result, parms + 8, 4);
    free(str);
    return rc;
}

/* READLINK: prints the status and the target the host answered with */
static int readlink_probe(const char *what, const char *path, size_t len, uint32_t bufsize)
{
    struct parm p[3];
    uint32_t cbs;
    uint8_t *str = mkstr(path, len, 0, 0, &cbs);
    char *buf = calloc(1, bufsize + 16);
    int rc;
    char pr[200];
    size_t j = 0;

    p32(&p[0], g_root);
    plin(&p[1], LIN_IN, str, cbs);
    plin(&p[2], LIN_OUT, buf, bufsize);
    rc = hgcm(18, p, 3);
    for (size_t i = 0; i < len && j < sizeof(pr) - 5; i++) {
        unsigned char ch = (unsigned char)path[i];
        j += (ch < 0x20 || ch >= 0x7f) ? (size_t)snprintf(pr + j, 5, "\\x%02x", ch)
                                       : (size_t)snprintf(pr + j, 2, "%c", ch);
    }
    pr[j] = 0;
    printf("%-34s %-30s rc=%-5d target='%s'\n", what, pr, rc, rc == 0 ? buf : "");
    free(buf);
    free(str);
    return rc;
}

static void close_h(uint64_t h)
{
    struct parm p[2];
    p32(&p[0], g_root);
    p64(&p[1], h);
    hgcm(4, p, 2);
}

static const char *res_name(uint32_t r)
{
    static const char *n[] = { "NO_RESULT", "PATH_NOT_FOUND", "FILE_NOT_FOUND", "FILE_EXISTS",
                               "FILE_CREATED", "FILE_REPLACED" };
    return r < 6 ? n[r] : "?";
}

static void show(const char *what, const char *path, size_t len, uint32_t flags, int sd, int ld)
{
    uint32_t result = 0xffffffff;
    uint64_t h = 0;
    int rc = create(path, len, flags, &result, &h, sd, ld);
    char pr[200];
    size_t j = 0;
    for (size_t i = 0; i < len && j < sizeof(pr) - 5; i++) {
        unsigned char ch = (unsigned char)path[i];
        j += (ch < 0x20 || ch >= 0x7f) ? (size_t)snprintf(pr + j, 5, "\\x%02x", ch)
                                       : (size_t)snprintf(pr + j, 2, "%c", ch);
    }
    pr[j] = 0;
    printf("%-34s %-36s rc=%-5d result=%-14s handle=%s\n", what, pr, rc,
           rc == 0 ? res_name(result) : "-", (rc == 0 && h != ~0ULL) ? "YES" : "no");
    if (rc == 0 && h != ~0ULL) {
        close_h(h);
    }
}

#define LOOKUP 0x101            /* LOOKUP | FAIL_IF_NEW */
#define OPEN_R 0x1100           /* FAIL_IF_NEW | ACCESS_READ */
#define NEW_RW 0x3010           /* FAIL_IF_EXISTS | CREATE_IF_NEW | READ | WRITE */
#define S(lit) lit, sizeof(lit) - 1

int main(int argc, char **argv)
{
    const char *share = argc > 1 ? argv[1] : "BstSharedFolder";
    struct conn cn;
    struct parm p[8];
    uint32_t cbs;
    uint8_t *name;
    int rc;

    g_fd = open("/dev/vboxguest", O_RDWR);
    if (g_fd < 0) {
        perror("/dev/vboxguest");
        return 1;
    }
    memset(&cn, 0, sizeof(cn));
    cn.h.cbIn = sizeof(cn);
    cn.h.cbOut = sizeof(struct hdr) + 4;   /* VBGL_IOCTL_HGCM_CONNECT_SIZE_OUT */
    cn.h.uVersion = VBGLREQHDR_VERSION;
    cn.h.rc = -225;
    cn.u.in.type = 2;
    strcpy(cn.u.in.name, "VBoxSharedFolders");
    if (ioctl(g_fd, IOC_RW(4, sizeof(cn)), &cn) < 0 || cn.h.rc) {
        printf("connect failed errno=%d rc=%d\n", errno, cn.h.rc);
        return 1;
    }
    g_client = cn.u.out.client;
    printf("connected client=%u\n", g_client);

    /* calls before SET_UTF8 / MAP: an unmapped root is refused */
    g_root = 0;
    show("unmapped root 0 (before MAP)", S("/"), LOOKUP, 0, 0);
    printf("SET_UTF8 rc=%d\n", hgcm(16, p, 0));

    name = mkstr(share, strlen(share), 0, 0, &cbs);
    plin(&p[0], LIN_IN, name, cbs);
    p32(&p[1], 0);
    p32(&p[2], '/');
    p32(&p[3], 1);
    rc = hgcm(17, p, 4);
    if (rc == -113) {
        /* a read-only share: the first (rw) MAP is refused so mountsf retries read-only */
        printf("MAP_FOLDER '%s' rc=%d (read-only share: the rw attempt is refused, as "
               "mountsf sees it); retrying\n", share, rc);
        plin(&p[0], LIN_IN, name, cbs);
        p32(&p[1], 0);
        p32(&p[2], '/');
        p32(&p[3], 1);
        rc = hgcm(17, p, 4);
    }
    g_root = p[1].u.v32;
    printf("MAP_FOLDER '%s' rc=%d root=%u\n", share, rc, g_root);
    if (rc) {
        return 1;
    }
    name = mkstr("NoSuchShare", 11, 0, 0, &cbs);
    plin(&p[0], LIN_IN, name, cbs);
    p32(&p[1], 0);
    p32(&p[2], '/');
    p32(&p[3], 1);
    printf("MAP_FOLDER 'NoSuchShare' rc=%d\n", hgcm(17, p, 4));

    printf("\n-- traversal / absolute / drive / stream / device names --\n");
    show("root", S("/"), LOOKUP, 0, 0);
    show("dotdot", S(".."), LOOKUP, 0, 0);
    show("slash dotdot", S("/.."), LOOKUP, 0, 0);
    show("dotdot escape", S("/../../../../Windows/win.ini"), LOOKUP, 0, 0);
    show("inner dotdot", S("/a/../../x"), OPEN_R, 0, 0);
    show("trailing dotdot", S("/sub/.."), LOOKUP, 0, 0);
    show("drive letter", S("C:/Windows/win.ini"), OPEN_R, 0, 0);
    show("drive letter (rooted)", S("/C:/Windows/win.ini"), OPEN_R, 0, 0);
    show("backslash drive", S("C:\\Windows\\win.ini"), OPEN_R, 0, 0);
    show("backslash dotdot", S("\\..\\..\\Windows\\win.ini"), OPEN_R, 0, 0);
    show("UNC", S("//localhost/c$/Windows/win.ini"), OPEN_R, 0, 0);
    show("absolute-looking path", S("/Windows/win.ini"), OPEN_R, 0, 0);
    show("absolute-looking linux path", S("/etc/passwd"), OPEN_R, 0, 0);
    show("alternate data stream", S("/hello.txt:secret"), NEW_RW, 0, 0);
    show("ADS ::$DATA", S("/hello.txt::$DATA"), OPEN_R, 0, 0);
    show("device CON", S("/CON"), OPEN_R, 0, 0);
    show("device nul.txt", S("/sub/nul.txt"), NEW_RW, 0, 0);
    show("device COM1", S("/COM1"), OPEN_R, 0, 0);
    show("device CONIN$", S("/CONIN$"), OPEN_R, 0, 0);
    show("trailing dot", S("/hello.txt."), OPEN_R, 0, 0);
    show("trailing space", S("/hello.txt "), OPEN_R, 0, 0);
    show("wildcard", S("/hel*.txt"), OPEN_R, 0, 0);
    show("control char", S("/a\x01" "b"), NEW_RW, 0, 0);
    show("overlong UTF-8 '/'", S("/\xc0\xaf..\xc0\xaf" "x"), OPEN_R, 0, 0);
    show("invalid UTF-8", S("/\xff\xfe"), OPEN_R, 0, 0);
    show("embedded NUL", "/hello.txt\0/../../x", 19, OPEN_R, 0, 0);
    show("u16Length >= u16Size", S("/hello.txt"), OPEN_R, -1, 0);
    show("u16Size beyond buffer", S("/hello.txt"), OPEN_R, 200, 0);

    printf("\n-- links created on the host --\n");
    show("dir link itself (lstat)", S("/esc_junction"), LOOKUP, 0, 0);
    show("through dir link", S("/esc_junction/secret.txt"), LOOKUP, 0, 0);
    show("open through dir link", S("/esc_junction/secret.txt"), OPEN_R, 0, 0);
    show("opendir the dir link", S("/esc_junction"), 0x1104 /* DIRECTORY|FAIL_IF_NEW|READ */, 0, 0);
    show("create through dir link", S("/esc_junction/created_by_guest.txt"), NEW_RW, 0, 0);
    show("file symlink itself", S("/esc_symlink.txt"), LOOKUP, 0, 0);
    show("open file symlink", S("/esc_symlink.txt"), OPEN_R, 0, 0);
    show("overwrite via file symlink", S("/esc_symlink.txt"), 0x2030 /* OVERWRITE|WRITE */, 0, 0);
    {
        uint8_t *s1 = mkstr(S("/esc_junction/secret.txt"), 0, 0, &cbs), *s2;
        uint32_t cb2;
        s2 = mkstr(S("/stolen.txt"), 0, 0, &cb2);
        p32(&p[0], g_root);
        plin(&p[1], LIN_IN, s1, cbs);
        plin(&p[2], LIN_IN, s2, cb2);
        p32(&p[3], 1 | 4);
        printf("%-34s rc=%d\n", "RENAME out of the dir link", hgcm(14, p, 4));
        s1 = mkstr(S("/hello.txt"), 0, 0, &cbs);
        s2 = mkstr(S("/esc_junction/moved.txt"), 0, 0, &cb2);
        plin(&p[1], LIN_IN, s1, cbs);
        plin(&p[2], LIN_IN, s2, cb2);
        printf("%-34s rc=%d\n", "RENAME into the dir link", hgcm(14, p, 4));
        s1 = mkstr(S("/esc_junction/secret.txt"), 0, 0, &cbs);
        plin(&p[1], LIN_IN, s1, cbs);
        p32(&p[2], 1);
        printf("%-34s rc=%d\n", "REMOVE through the dir link", hgcm(11, p, 3));
        s1 = mkstr(S("/"), 0, 0, &cbs);
        plin(&p[1], LIN_IN, s1, cbs);
        p32(&p[2], 2);
        printf("%-34s rc=%d\n", "REMOVE the share root", hgcm(11, p, 3));
    }

    printf("\n-- READLINK (links made on the host, NOTES 10ai.1) --\n");
    readlink_probe("junction to the outside", S("/esc_junction"), 256);
    readlink_probe("file symlink to the outside", S("/esc_symlink.txt"), 256);
    readlink_probe("dir symlink to the outside", S("/esc_dirsymlink"), 256);
    readlink_probe("in-share dir link", S("/in_dirlink"), 256);
    readlink_probe("in-share file link", S("/in_filelink"), 256);
    readlink_probe("relative link, '..' inside", S("/sub/in_rel"), 256);
    readlink_probe("link to the share root", S("/in_root"), 256);
    readlink_probe("chain of links", S("/chain0"), 256);
    readlink_probe("link loop", S("/loop_a"), 256);
    readlink_probe("dangling link", S("/dangling"), 256);
    readlink_probe("outside via '..' in the target", S("/out_rel"), 256);
    readlink_probe("link inside an outside link", S("/esc_junction/inner"), 256);
    readlink_probe("outside, exists (oracle)", S("/a_exist"), 256);
    readlink_probe("outside, missing (oracle)", S("/a_miss"), 256);
    readlink_probe("link to a named pipe", S("/a_pipe"), 256);
    readlink_probe("link to a UNC path", S("/a_unc"), 256);
    readlink_probe("link to the NUL device", S("/a_nul"), 256);
    readlink_probe("regular file", S("/hello.txt"), 256);
    readlink_probe("directory", S("/sub"), 256);
    readlink_probe("share root", S("/"), 256);
    readlink_probe("dotdot in the request", S("/sub/../in_dirlink"), 256);
    readlink_probe("drive letter in the request", S("C:/in_dirlink"), 256);
    readlink_probe("buffer too small", S("/in_filelink"), 4);
    readlink_probe("buffer of one byte", S("/in_filelink"), 1);
    {
        uint8_t *s1 = mkstr(S("/in_dirlink"), 0, 0, &cbs);
        char b[64];
        p32(&p[0], g_root);
        plin(&p[1], LIN_IN, s1, cbs);
        plin(&p[2], LIN_OUT, b, sizeof(b));
        printf("%-34s rc=%d\n", "READLINK with 2 parms", hgcm(18, p, 2));
        p32(&p[0], 77);
        printf("%-34s rc=%d\n", "READLINK unmapped root", hgcm(18, p, 3));
        p32(&p[0], g_root);
        p32(&p[1], 5);
        printf("%-34s rc=%d\n", "READLINK path is not a buffer", hgcm(18, p, 3));
    }

    printf("\n-- handles / roots / parameters --\n");
    {
        uint8_t buf[64];
        p32(&p[0], g_root);
        p64(&p[1], 0xdeadbeefULL);
        p64(&p[2], 0);
        p32(&p[3], sizeof(buf));
        plin(&p[4], LIN_OUT, buf, sizeof(buf));
        printf("%-34s rc=%d\n", "READ bogus handle", hgcm(5, p, 5));
        p32(&p[0], 3);
        printf("%-34s rc=%d\n", "READ unmapped root 3", hgcm(5, p, 5));
        p32(&p[0], 999);
        printf("%-34s rc=%d\n", "READ root 999", hgcm(5, p, 5));
        p32(&p[0], g_root);
        p64(&p[1], 0);
        printf("%-34s rc=%d\n", "CLOSE handle 0", hgcm(4, p, 2));
        printf("%-34s rc=%d\n", "READ with 2 parms", hgcm(5, p, 2));
        {
            uint32_t result;
            uint64_t h;
            rc = create(S("/hello.txt"), OPEN_R, &result, &h, 0, 0);
            if (rc == 0 && h != ~0ULL) {
                p32(&p[0], g_root);
                p64(&p[1], h);
                p64(&p[2], 0);
                p32(&p[3], 0x7fffffff);           /* far more than the buffer */
                plin(&p[4], LIN_OUT, buf, sizeof(buf));
                rc = hgcm(5, p, 5);
                printf("%-34s rc=%d cb=%u (buffer %zu)\n", "READ cb > buffer (clamped)", rc,
                       p[3].u.v32, sizeof(buf));
                p32(&p[0], g_root);
                p64(&p[1], h);
                p64(&p[2], 0x7fffffffffffffffULL);
                p32(&p[3], sizeof(buf));
                plin(&p[4], LIN_OUT, buf, sizeof(buf));
                rc = hgcm(5, p, 5);
                printf("%-34s rc=%d cb=%u\n", "READ at offset 2^63-1", rc, p[3].u.v32);
                p64(&p[2], 0xffffffffffffff00ULL);
                p32(&p[3], sizeof(buf));
                rc = hgcm(5, p, 5);
                printf("%-34s rc=%d\n", "READ at offset 2^64-256", rc);
                p32(&p[0], g_root);
                p64(&p[1], h);
                p64(&p[2], 0);
                p32(&p[3], 4);
                plin(&p[4], LIN_IN, "XXXX", 4);
                printf("%-34s rc=%d\n", "WRITE on a read-only handle", hgcm(6, p, 5));
                p32(&p[0], g_root);
                p64(&p[1], h);
                printf("%-34s rc=%d\n", "CLOSE", hgcm(4, p, 2));
                printf("%-34s rc=%d\n", "CLOSE again (stale handle)", hgcm(4, p, 2));
            } else {
                printf("open /hello.txt failed rc=%d (create it on the host first)\n", rc);
            }
        }
        printf("%-34s rc=%d\n", "unknown function 99", hgcm(99, p, 0));
        printf("%-34s rc=%d\n", "SYMLINK (creation refused)", hgcm(19, p, 0));
    }
    printf("UNMAP rc=%d\n", (p32(&p[0], g_root), hgcm(13, p, 1)));
    return 0;
}
