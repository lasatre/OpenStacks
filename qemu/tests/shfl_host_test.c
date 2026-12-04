/*
 * Standalone test of the shared-folder host layer (qemu/hw/misc/vmmdev_shfl_host.c.inc):
 * path validation, confinement to the share root (symlinks, junctions, "..", drive
 * letters, streams, device names), read-only shares and the file operations.
 *
 * Windows (MSYS2 ucrt64):  gcc -std=gnu11 -Wall -O1 -o shfl_host_test.exe shfl_host_test.c
 * Linux:                   gcc -std=gnu11 -Wall -O1 -fsanitize=address,undefined \
 *                              -o shfl_host_test shfl_host_test.c
 * Run: shfl_host_test <empty scratch dir>    (exit code 0 = all passed)
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#define _GNU_SOURCE
#include "../hw/misc/vmmdev_shfl_host.c.inc"

#include <stdarg.h>
#ifndef _WIN32
# include <sys/types.h>
#endif

static int g_fail, g_pass, g_skip;

static void check(bool ok, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    printf("[%s] ", ok ? "PASS" : "FAIL");
    vprintf(fmt, ap);
    printf("\n");
    va_end(ap);
    if (ok) {
        g_pass++;
    } else {
        g_fail++;
    }
}

static void skip(const char *what)
{
    printf("[SKIP] %s\n", what);
    g_skip++;
}

static int parse_rc(const char *s, size_t len)
{
    ShflPath p;
    int rc = shfl_path_parse(s, len, &p);
    shfl_path_free(&p);
    return rc;
}

#define PARSE(lit) parse_rc(lit, sizeof(lit) - 1)

static void test_parse(void)
{
    ShflPath p;
    char big[5000];
    int rc;

    rc = shfl_path_parse("/a//./b/", 8, &p);
    check(rc == 0 && p.n == 2 && !strcmp(p.comp[0], "a") && !strcmp(p.comp[1], "b"),
          "parse '/a//./b/' -> [a,b]");
    shfl_path_free(&p);
    rc = shfl_path_parse("/", 1, &p);
    check(rc == 0 && p.n == 0, "parse '/' -> root");
    shfl_path_free(&p);
    rc = shfl_path_parse("", 0, &p);
    check(rc == 0 && p.n == 0, "parse '' -> root");
    shfl_path_free(&p);

    check(PARSE("..") == SHFL_VERR_INVALID_NAME, "'..' refused");
    check(PARSE("/a/../b") == SHFL_VERR_INVALID_NAME, "'/a/../b' refused");
    check(PARSE("a/..") == SHFL_VERR_INVALID_NAME, "'a/..' refused");
    check(PARSE("/../../etc/passwd") == SHFL_VERR_INVALID_NAME, "'/../../etc/passwd' refused");
    check(parse_rc("a\0b", 3) == SHFL_VERR_INVALID_NAME, "embedded NUL refused");
    check(PARSE("\xc0\xaf") == SHFL_VERR_INVALID_NAME, "overlong UTF-8 '/' refused");
    check(PARSE("\xed\xa0\x80") == SHFL_VERR_INVALID_NAME, "UTF-8 surrogate refused");
    check(PARSE("\xff") == SHFL_VERR_INVALID_NAME, "invalid UTF-8 byte refused");
    check(PARSE("\xe6\x97\xa5\xe6\x9c\xac/\xc3\xbc.txt") == 0, "unicode path accepted");
    memset(big, 'a', 300);
    check(parse_rc(big, 256) == SHFL_VERR_FILENAME_TOO_LONG, "256-byte component refused");
    check(parse_rc(big, 255) == 0, "255-byte component accepted");
    for (int i = 0; i < 4999; i++) {
        big[i] = (i % 2) ? '/' : 'x';
    }
    check(parse_rc(big, 4096) == SHFL_VERR_FILENAME_TOO_LONG, "4096-byte path refused");

    /* Windows naming rules: the function itself on every host... */
    check(!shfl_win_name_ok("a:b"), "win: 'a:b' (stream) refused");
    check(!shfl_win_name_ok("C:"), "win: 'C:' (drive) refused");
    check(!shfl_win_name_ok("con"), "win: 'con' refused");
    check(!shfl_win_name_ok("NUL.txt"), "win: 'NUL.txt' refused");
    check(!shfl_win_name_ok("Com1"), "win: 'Com1' refused");
    check(!shfl_win_name_ok("lpt9.log"), "win: 'lpt9.log' refused");
    check(!shfl_win_name_ok("COM\xc2\xb9"), "win: 'COM1-superscript' refused");
    check(!shfl_win_name_ok("CONIN$"), "win: 'CONIN$' refused");
    check(!shfl_win_name_ok("nul .txt"), "win: 'nul .txt' refused");
    check(!shfl_win_name_ok("a\\b"), "win: backslash refused");
    check(!shfl_win_name_ok("x."), "win: trailing dot refused");
    check(!shfl_win_name_ok("x "), "win: trailing space refused");
    check(!shfl_win_name_ok("a*b") && !shfl_win_name_ok("a?b") && !shfl_win_name_ok("a|b") &&
          !shfl_win_name_ok("a<b") && !shfl_win_name_ok("a>b") && !shfl_win_name_ok("a\"b"),
          "win: wildcard/redirect chars refused");
    check(!shfl_win_name_ok("a\x01" "b"), "win: control char refused");
    check(shfl_win_name_ok("console.txt") && shfl_win_name_ok("com10") &&
          shfl_win_name_ok(".hidden") && shfl_win_name_ok("a.b.c"),
          "win: ordinary names (console.txt, com10, .hidden) accepted");
    /* ...and through the parser on Windows hosts */
#ifdef _WIN32
    check(PARSE("dir/file.txt:stream") == SHFL_VERR_INVALID_NAME, "parse: ADS refused");
    check(PARSE("C:/Windows") == SHFL_VERR_INVALID_NAME, "parse: drive letter refused");
    check(PARSE("x/CON") == SHFL_VERR_INVALID_NAME, "parse: device name refused");
    check(PARSE("a\\..\\..\\b") == SHFL_VERR_INVALID_NAME, "parse: backslash traversal refused");
#else
    check(PARSE("a:b") == 0, "parse (linux): ':' allowed in names");
#endif

    /* crude fuzz: random bytes must never crash and never yield '..' components */
    {
        unsigned seed = 12345;
        int bad = 0;
        for (int it = 0; it < 200000; it++) {
            char s[64];
            size_t n = (seed = seed * 1103515245u + 12345u) % 40;
            for (size_t i = 0; i < n; i++) {
                static const char al[] = "./a\\:\x00\xc3\xa9\xff";
                seed = seed * 1103515245u + 12345u;
                s[i] = al[(seed >> 16) % (sizeof(al) - 1)];
            }
            if (shfl_path_parse(s, n, &p) == 0) {
                for (int i = 0; i < p.n; i++) {
                    if (!strcmp(p.comp[i], "..") || !strcmp(p.comp[i], ".") || !p.comp[i][0] ||
                        strchr(p.comp[i], '/')) {
                        bad++;
                    }
                }
                shfl_path_free(&p);
            }
        }
        check(bad == 0, "fuzz: 200000 random paths, no '..'/'.'/empty component accepted");
    }
}

/* ---- filesystem helpers -------------------------------------------------- */

static char g_root[1024], g_share[1100], g_out[1100];

static void jp(char *dst, size_t n, const char *a, const char *b)
{
#ifdef _WIN32
    snprintf(dst, n, "%s\\%s", a, b);
#else
    snprintf(dst, n, "%s/%s", a, b);
#endif
}

static bool host_exists(const char *path)
{
#ifdef _WIN32
    wchar_t *w = shfl_w_from_utf8(path);
    DWORD a = w ? GetFileAttributesW(w) : INVALID_FILE_ATTRIBUTES;
    free(w);
    return a != INVALID_FILE_ATTRIBUTES;
#else
    struct stat st;
    return lstat(path, &st) == 0;
#endif
}

static void host_write(const char *path, const char *data)
{
    FILE *f = fopen(path, "wb");
    if (f) {
        fputs(data, f);
        fclose(f);
    }
}

static void host_mkdir(const char *path)
{
#ifdef _WIN32
    wchar_t *w = shfl_w_from_utf8(path);
    CreateDirectoryW(w, NULL);
    free(w);
#else
    mkdir(path, 0777);
#endif
}

static int pp(const char *s, ShflPath *p)
{
    return shfl_path_parse(s, strlen(s), p);
}

static int do_lookup(const char *share, const char *path, ShflInfo *i)
{
    ShflPath p;
    int rc = pp(path, &p);
    if (!rc) {
        rc = shfl_host_lookup(share, &p, i);
    }
    shfl_path_free(&p);
    return rc;
}

static int do_create(const char *share, bool ro, const char *path, uint32_t cf, ShflObj **o,
                     uint32_t *result)
{
    ShflPath p;
    ShflInfo i;
    int rc = pp(path, &p);
    *o = NULL;
    *result = 0;
    if (!rc) {
        rc = shfl_host_create(share, ro, &p, cf, o, &i, result);
    }
    shfl_path_free(&p);
    return rc;
}

static int do_remove(const char *share, bool ro, const char *path, uint32_t fl)
{
    ShflPath p;
    int rc = pp(path, &p);
    if (!rc) {
        rc = shfl_host_remove(share, ro, &p, fl);
    }
    shfl_path_free(&p);
    return rc;
}

static int do_rename(const char *share, bool ro, const char *a, const char *b, uint32_t fl)
{
    ShflPath p, q;
    int rc = pp(a, &p);
    if (!rc) {
        rc = pp(b, &q);
        if (!rc) {
            rc = shfl_host_rename(share, ro, &p, &q, fl);
            shfl_path_free(&q);
        }
    }
    shfl_path_free(&p);
    return rc;
}

#define CF_OPEN_R   (SHFL_CF_ACT_OPEN_IF_EXISTS | SHFL_CF_ACT_FAIL_IF_NEW | SHFL_CF_ACCESS_READ)
#define CF_NEW_RW   (SHFL_CF_ACT_FAIL_IF_EXISTS | SHFL_CF_ACT_CREATE_IF_NEW | \
                     SHFL_CF_ACCESS_READ | SHFL_CF_ACCESS_WRITE)
#define CF_MKDIR    (SHFL_CF_DIRECTORY | SHFL_CF_ACT_FAIL_IF_EXISTS | SHFL_CF_ACT_CREATE_IF_NEW | \
                     SHFL_CF_ACCESS_READ)
#define CF_OPENDIR  (SHFL_CF_DIRECTORY | SHFL_CF_ACT_OPEN_IF_EXISTS | SHFL_CF_ACT_FAIL_IF_NEW | \
                     SHFL_CF_ACCESS_READ)

/* Make link "name" in the share pointing at target (a directory). Returns false if the
 * host cannot (Windows: junctions need no privilege; symlinks may). */
static bool make_dir_link(const char *name, const char *target)
{
    char path[1300];
    jp(path, sizeof(path), g_share, name);
#ifdef _WIN32
    {
        char cmd[3000];
        snprintf(cmd, sizeof(cmd), "cmd /c mklink /J \"%s\" \"%s\" >NUL 2>&1", path, target);
        return system(cmd) == 0 && host_exists(path);
    }
#else
    return symlink(target, path) == 0;
#endif
}

static bool make_file_link(const char *name, const char *target)
{
    char path[1300];
    jp(path, sizeof(path), g_share, name);
#ifdef _WIN32
    {
        wchar_t *l = shfl_w_from_utf8(path), *t = shfl_w_from_utf8(target);
        BOOLEAN ok = CreateSymbolicLinkW(l, t, 0x2 /* ALLOW_UNPRIVILEGED_CREATE */);
        free(l);
        free(t);
        return ok;
    }
#else
    return symlink(target, path) == 0;
#endif
}

static void test_fs(void)
{
    char p1[1300], p2[1300];
    ShflInfo info;
    ShflObj *o;
    uint32_t res;
    int rc;
    char buf[64];

    jp(g_share, sizeof(g_share), g_root, "share");
    jp(g_out, sizeof(g_out), g_root, "outside");
    host_mkdir(g_share);
    host_mkdir(g_out);
    jp(p1, sizeof(p1), g_out, "secret.txt");
    host_write(p1, "SECRET");
    jp(p1, sizeof(p1), g_share, "inside.txt");
    host_write(p1, "inside");
    jp(p1, sizeof(p1), g_share, "sub");
    host_mkdir(p1);

    check(shfl_root_ok(g_share), "share root ok");
#ifdef _WIN32
    check(!shfl_root_ok("Q:\\definitely\\missing\\share"), "missing root (unplugged drive) not ok");
#else
    check(!shfl_root_ok("/definitely/missing/share"), "missing root not ok");
#endif
    check(do_lookup("/definitely/missing/share", "x", &info) == SHFL_VERR_PATH_NOT_FOUND,
          "lookup under a missing root -> PATH_NOT_FOUND");

    /* ---- normal operations ---- */
    rc = do_lookup(g_share, "/", &info);
    check(rc == 0 && (info.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_DIRECTORY,
          "lookup '/' is a directory");
    rc = do_create(g_share, false, "/a.txt", CF_NEW_RW, &o, &res);
    check(rc == 0 && res == SHFL_FILE_CREATED && o, "create a.txt");
    if (o) {
        uint32_t put = 0, got = 0;
        uint64_t sz = 0;
        shfl_host_pwrite(o, 0, "hello world", 11, &put);
        shfl_host_pread(o, 6, buf, sizeof(buf), &got);
        check(put == 11 && got == 5 && !memcmp(buf, "world", 5), "write/read a.txt");
        shfl_host_pread(o, 1000, buf, sizeof(buf), &got);
        check(got == 0, "read past EOF returns 0 bytes");
        shfl_host_truncate(o, 5);
        shfl_host_size(o, &sz);
        check(sz == 5, "truncate to 5");
        rc = shfl_host_set_times(o, 1000000000LL * 1500000000LL, 1000000000LL * 1600000000LL);
        shfl_host_stat(o, &info);
        check(rc == 0 && info.mtime / 1000000000LL == 1600000000LL, "set mtime");
        check(shfl_host_flush(o) == 0, "flush");
        shfl_host_close(o);
    }
    rc = do_create(g_share, false, "/a.txt", CF_NEW_RW, &o, &res);
    check(rc == 0 && res == SHFL_FILE_EXISTS && !o, "create existing with FAIL_IF_EXISTS -> EXISTS");
    rc = do_create(g_share, false, "/nope.txt", CF_OPEN_R, &o, &res);
    check(rc == 0 && res == SHFL_FILE_NOT_FOUND && !o, "open missing -> FILE_NOT_FOUND");
    rc = do_create(g_share, false, "/nodir/x.txt", CF_OPEN_R, &o, &res);
    check(rc == 0 && res == SHFL_PATH_NOT_FOUND && !o, "open in missing dir -> PATH_NOT_FOUND");
    rc = do_create(g_share, false, "/a.txt", SHFL_CF_ACT_OVERWRITE_IF_EXISTS |
                   SHFL_CF_ACT_FAIL_IF_NEW | SHFL_CF_ACCESS_WRITE, &o, &res);
    check(rc == 0 && res == SHFL_FILE_REPLACED && o, "open with OVERWRITE -> REPLACED");
    if (o) {
        uint64_t sz = 1;
        shfl_host_size(o, &sz);
        check(sz == 0, "overwrite truncated the file");
        shfl_host_close(o);
    }
    rc = do_create(g_share, false, "/newdir", CF_MKDIR, &o, &res);
    check(rc == 0 && res == SHFL_FILE_CREATED && o && o->is_dir, "mkdir newdir");
    shfl_host_close(o);
    rc = do_create(g_share, false, "/newdir/\xe6\x97\xa5\xe6\x9c\xac \xc3\xbc.txt", CF_NEW_RW,
                   &o, &res);
    check(rc == 0 && res == SHFL_FILE_CREATED, "create unicode name");
    shfl_host_close(o);
    check(do_remove(g_share, false, "/newdir", SHFL_REMOVE_DIR) == SHFL_VERR_DIR_NOT_EMPTY,
          "rmdir non-empty -> DIR_NOT_EMPTY");
    check(do_rename(g_share, false, "/a.txt", "/inside.txt", SHFL_RENAME_FILE) ==
          SHFL_VERR_ALREADY_EXISTS, "rename onto existing without REPLACE -> ALREADY_EXISTS");
    check(do_rename(g_share, false, "/a.txt", "/newdir/b.txt",
                    SHFL_RENAME_FILE | SHFL_RENAME_REPLACE_IF_EXISTS) == 0, "rename a -> newdir/b");
    check(do_lookup(g_share, "/newdir/b.txt", &info) == 0 &&
          do_lookup(g_share, "/a.txt", &info) == SHFL_VERR_FILE_NOT_FOUND, "rename moved the file");
    check(do_remove(g_share, false, "/newdir", SHFL_REMOVE_FILE) == SHFL_VERR_IS_A_DIRECTORY,
          "remove dir with FILE flag -> IS_A_DIRECTORY");

    /* listing */
    rc = do_create(g_share, false, "/newdir", CF_OPENDIR, &o, &res);
    if (rc == 0 && o) {
        ShflDirEnt e;
        int count = 0, uni = 0;
        bool restart = true;
        while (shfl_host_dir_peek(o, restart, &e) == 0) {
            restart = false;
            count++;
            if (!strcmp(e.name, "\xe6\x97\xa5\xe6\x9c\xac \xc3\xbc.txt")) {
                uni++;
            }
            shfl_host_dir_next(o);
        }
        check(count == 2 && uni == 1, "list newdir: 2 entries incl. unicode name (got %d)", count);
        /* restart gives the same entries again */
        count = 0;
        restart = true;
        while (shfl_host_dir_peek(o, restart, &e) == 0) {
            restart = false;
            count++;
            shfl_host_dir_next(o);
        }
        check(count == 2, "list restart");
        shfl_host_close(o);
    } else {
        check(false, "opendir newdir rc=%d", rc);
    }
    check(do_remove(g_share, false, "/newdir/b.txt", SHFL_REMOVE_FILE) == 0 &&
          do_remove(g_share, false, "/newdir/\xe6\x97\xa5\xe6\x9c\xac \xc3\xbc.txt",
                    SHFL_REMOVE_FILE) == 0 &&
          do_remove(g_share, false, "/newdir", SHFL_REMOVE_DIR) == 0, "remove files and dir");

    /* ---- read-only share ---- */
    rc = do_create(g_share, true, "/inside.txt", CF_OPEN_R, &o, &res);
    check(rc == 0 && res == SHFL_FILE_EXISTS && o, "ro: open existing for read works");
    if (o) {
        uint32_t got = 0;
        shfl_host_pread(o, 0, buf, sizeof(buf), &got);
        check(got == 6 && !o->can_write, "ro: read works, handle not writable");
        shfl_host_close(o);
    }
    check(do_create(g_share, true, "/inside.txt", SHFL_CF_ACT_OPEN_IF_EXISTS |
                    SHFL_CF_ACT_FAIL_IF_NEW | SHFL_CF_ACCESS_WRITE, &o, &res) ==
          SHFL_VERR_WRITE_PROTECT, "ro: open for write -> WRITE_PROTECT");
    check(do_create(g_share, true, "/w.txt", CF_NEW_RW, &o, &res) == SHFL_VERR_WRITE_PROTECT,
          "ro: create -> WRITE_PROTECT");
    check(do_create(g_share, true, "/d2", CF_MKDIR, &o, &res) == SHFL_VERR_WRITE_PROTECT,
          "ro: mkdir -> WRITE_PROTECT");
    check(do_create(g_share, true, "/inside.txt", SHFL_CF_ACT_OPEN_IF_EXISTS |
                    SHFL_CF_ACT_FAIL_IF_NEW | SHFL_CF_ACCESS_ATTR_WRITE, &o, &res) ==
          SHFL_VERR_WRITE_PROTECT, "ro: open for attribute write (chmod/utimes) -> WRITE_PROTECT");
    check(do_remove(g_share, true, "/inside.txt", SHFL_REMOVE_FILE) == SHFL_VERR_WRITE_PROTECT,
          "ro: remove -> WRITE_PROTECT");
    check(do_rename(g_share, true, "/inside.txt", "/x.txt", SHFL_RENAME_FILE) ==
          SHFL_VERR_WRITE_PROTECT, "ro: rename -> WRITE_PROTECT");
    check(host_exists(p1), "ro: inside.txt untouched");

    /* ---- escapes through links ---- */
    if (make_dir_link("lnk", g_out)) {
        rc = do_lookup(g_share, "/lnk", &info);
        check(rc == 0 && (info.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_SYMLINK,
              "dir link reported as a symlink (lstat)");
        check(do_lookup(g_share, "/lnk/secret.txt", &info) == SHFL_VERR_ACCESS_DENIED,
              "lookup through link to outside -> ACCESS_DENIED");
        check(do_create(g_share, false, "/lnk/secret.txt", CF_OPEN_R, &o, &res) ==
              SHFL_VERR_ACCESS_DENIED && !o, "open through link to outside -> ACCESS_DENIED");
        check(do_create(g_share, false, "/lnk", CF_OPENDIR, &o, &res) ==
              SHFL_VERR_ACCESS_DENIED && !o, "opendir of the link itself -> ACCESS_DENIED");
        rc = do_create(g_share, false, "/lnk/new.txt", CF_NEW_RW, &o, &res);
        jp(p2, sizeof(p2), g_out, "new.txt");
        check(rc == SHFL_VERR_ACCESS_DENIED && !host_exists(p2),
              "create through link -> ACCESS_DENIED, nothing created outside");
        rc = do_create(g_share, false, "/lnk/newdir", CF_MKDIR, &o, &res);
        jp(p2, sizeof(p2), g_out, "newdir");
        check(rc == SHFL_VERR_ACCESS_DENIED && !host_exists(p2),
              "mkdir through link -> ACCESS_DENIED, nothing created outside");
        jp(p2, sizeof(p2), g_out, "secret.txt");
        check(do_remove(g_share, false, "/lnk/secret.txt", SHFL_REMOVE_FILE) ==
              SHFL_VERR_ACCESS_DENIED && host_exists(p2), "remove through link refused");
        check(do_rename(g_share, false, "/inside.txt", "/lnk/moved.txt",
                        SHFL_RENAME_FILE | SHFL_RENAME_REPLACE_IF_EXISTS) ==
              SHFL_VERR_ACCESS_DENIED, "rename into link refused");
        check(do_rename(g_share, false, "/lnk/secret.txt", "/stolen.txt",
                        SHFL_RENAME_FILE | SHFL_RENAME_REPLACE_IF_EXISTS) ==
              SHFL_VERR_ACCESS_DENIED && host_exists(p2), "rename out of link refused");
        rc = do_remove(g_share, false, "/lnk", SHFL_REMOVE_DIR | SHFL_REMOVE_FILE |
                       SHFL_REMOVE_SYMLINK);
        jp(p1, sizeof(p1), g_share, "lnk");
        check(rc == 0 && !host_exists(p1) && host_exists(p2),
              "remove the link itself: link gone, target kept");
    } else {
        skip("directory link (cannot create)");
    }
    jp(p2, sizeof(p2), g_out, "secret.txt");
    if (make_file_link("flink", p2)) {
        rc = do_lookup(g_share, "/flink", &info);
        check(rc == 0 && (info.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_SYMLINK,
              "file symlink reported as a symlink");
        check(do_create(g_share, false, "/flink", CF_OPEN_R, &o, &res) ==
              SHFL_VERR_ACCESS_DENIED && !o, "open file symlink -> ACCESS_DENIED");
        check(do_create(g_share, false, "/flink", SHFL_CF_ACT_OVERWRITE_IF_EXISTS |
                        SHFL_CF_ACT_CREATE_IF_NEW | SHFL_CF_ACCESS_WRITE, &o, &res) ==
              SHFL_VERR_ACCESS_DENIED && !o, "overwrite through file symlink -> ACCESS_DENIED");
        {
            FILE *f = fopen(p2, "rb");
            char t[16] = { 0 };
            if (f) {
                if (fread(t, 1, sizeof(t) - 1, f) == 0) {
                    t[0] = 0;
                }
                fclose(f);
            }
            check(!strcmp(t, "SECRET"), "target file unchanged");
        }
    } else {
        skip("file symlink (needs Developer Mode or admin on Windows)");
    }
    /* a link that stays inside the share */
    jp(p2, sizeof(p2), g_share, "sub");
    if (make_dir_link("inlnk", p2)) {
        rc = do_lookup(g_share, "/inlnk/zz", &info);
#ifdef _WIN32
        check(rc == SHFL_VERR_FILE_NOT_FOUND, "windows: junction staying inside is followed "
              "(final path under the root), rc=%d", rc);
#else
        check(rc == SHFL_VERR_ACCESS_DENIED, "linux: any symlink in the path is refused, rc=%d", rc);
#endif
    } else {
        skip("inside link");
    }
#ifndef _WIN32
    {
        char fifo[1300];
        jp(fifo, sizeof(fifo), g_share, "fifo");
        if (mkfifo(fifo, 0666) == 0) {
            check(do_create(g_share, false, "/fifo", CF_OPEN_R, &o, &res) ==
                  SHFL_VERR_ACCESS_DENIED, "fifo is never opened (no hang)");
        }
    }
#endif
    /* volume info */
    {
        ShflVolInfo v;
        check(shfl_host_volinfo(g_share, false, &v) == 0 && v.total > 0 && v.alloc_unit > 0,
              "volume info");
    }
}

#ifdef _WIN32
/*
 * Junction-swap races (review finding H1, adapted from the reviewers' race3/race2 PoCs):
 * a concurrent actor renames a real directory away and puts a junction to the outside
 * in its place, between the parent check and the operation. The parent is now held open
 * (no FILE_SHARE_DELETE) and every operation is relative to that handle, so the swap
 * either cannot happen or lands somewhere the operation never looks.
 */
#include <process.h>
static wchar_t g_wd[1300], g_wd2[1300], g_wj[1300];
static volatile LONG g_stop;

static unsigned __stdcall flipper(void *arg)
{
    (void)arg;
    while (!g_stop) {
        MoveFileW(g_wd, g_wd2);   /* d (real) -> d2 */
        MoveFileW(g_wj, g_wd);    /* J (junction to outside) -> d */
        MoveFileW(g_wd, g_wj);
        MoveFileW(g_wd2, g_wd);
    }
    return 0;
}

static void test_races(void)
{
    char base[1100], share[1300], outside[1300], p1[1400], cmd[4000];
    ShflPath p;
    ShflWinTarget t;
    HANDLE h;
    int rc, moved_d, moved_j;
    char *secs = getenv("SHFL_RACE_SECONDS");
    DWORD dur = (secs ? atoi(secs) : 5) * 1000u, t0;
    unsigned long it = 0;
    int escapes = 0, opened = 0;

    jp(base, sizeof(base), g_root, "race");
    jp(share, sizeof(share), base, "share");
    jp(outside, sizeof(outside), base, "outside");
    host_mkdir(base);
    host_mkdir(share);
    host_mkdir(outside);
    jp(p1, sizeof(p1), share, "d");
    host_mkdir(p1);
    jp(p1, sizeof(p1), outside, "secret.txt");
    host_write(p1, "TOPSECRET");
    snprintf(cmd, sizeof(cmd), "cmd /c mklink /J \"%s\\J\" \"%s\" >NUL 2>&1", share, outside);
    if (system(cmd) != 0) {
        skip("race tests (cannot create a junction)");
        return;
    }
    swprintf(g_wd, 1300, L"%hs\\d", share);
    swprintf(g_wd2, 1300, L"%hs\\d2", share);
    swprintf(g_wj, 1300, L"%hs\\J", share);

    /* deterministic: the swap placed exactly between the check and the open (race3) */
    shfl_path_parse("d/secret.txt", 12, &p);
    rc = shfl_win_resolve(share, &p, &t);
    moved_d = MoveFileW(g_wd, g_wd2);
    moved_j = moved_d ? MoveFileW(g_wj, g_wd) : 0;
    check(rc == 0 && !moved_d && !moved_j,
          "race3: the verified parent cannot be renamed while held (swap refused)");
    rc = shfl_win_open_target(&t, FILE_GENERIC_READ | FILE_GENERIC_WRITE, SHFL_FILE_OPEN, 0, &h);
    if (rc == 0) {
        CloseHandle(h);
    }
    check(rc == SHFL_VERR_FILE_NOT_FOUND,
          "race3: open after the swap attempt looks only in the real d (rc=%d)", rc);
    shfl_win_target_free(&t);
    shfl_path_free(&p);
    if (moved_j) {                       /* undo, should the swap ever succeed */
        MoveFileW(g_wd, g_wj);
    }
    if (moved_d) {
        MoveFileW(g_wd2, g_wd);
    }

    /* live: a thread flips d <-> junction while lookups, opens, creates, renames run */
    g_stop = 0;
    HANDLE th = (HANDLE)_beginthreadex(NULL, 0, flipper, NULL, 0, NULL);
    t0 = GetTickCount();
    while (GetTickCount() - t0 < dur) {
        ShflObj *o = NULL;
        ShflInfo info;
        uint32_t result;
        it++;
        shfl_path_parse("d/secret.txt", 12, &p);
        rc = shfl_host_create(share, false, &p, SHFL_CF_ACT_OPEN_IF_EXISTS |
                              SHFL_CF_ACT_FAIL_IF_NEW | SHFL_CF_ACCESS_READ |
                              SHFL_CF_ACCESS_WRITE, &o, &info, &result);
        shfl_path_free(&p);
        if (rc == 0 && o) {
            char buf[32] = { 0 };
            uint32_t got = 0;
            shfl_host_pread(o, 0, buf, sizeof(buf) - 1, &got);
            opened++;
            if (strstr(buf, "TOPSECRET")) {
                escapes++;
            }
            shfl_host_close(o);
        }
        shfl_path_parse("d/created.txt", 13, &p);
        rc = shfl_host_create(share, false, &p, SHFL_CF_ACT_OPEN_IF_EXISTS |
                              SHFL_CF_ACT_CREATE_IF_NEW | SHFL_CF_ACCESS_WRITE, &o, &info,
                              &result);
        if (rc == 0 && o) {
            shfl_host_close(o);
        }
        shfl_host_remove(share, false, &p, SHFL_REMOVE_FILE);
        shfl_path_free(&p);
        shfl_path_parse("d/secret.txt", 12, &p);
        {
            ShflPath q;
            shfl_path_parse("stolen.txt", 10, &q);
            shfl_host_rename(share, false, &p, &q, SHFL_RENAME_FILE);
            shfl_path_free(&q);
        }
        shfl_path_free(&p);
    }
    g_stop = 1;
    WaitForSingleObject(th, INFINITE);
    CloseHandle(th);
    jp(p1, sizeof(p1), outside, "created.txt");
    {
        char p2[1400];
        jp(p2, sizeof(p2), outside, "secret.txt");
        check(escapes == 0 && !host_exists(p1) && host_exists(p2),
              "live race (%lu iterations, %d opens): no read of the outside file, nothing "
              "created, removed or renamed outside", it, opened);
    }
}
#endif

int main(int argc, char **argv)
{
    if (argc < 2) {
        fprintf(stderr, "usage: %s <empty scratch dir>\n", argv[0]);
        return 2;
    }
    snprintf(g_root, sizeof(g_root), "%s", argv[1]);
    test_parse();
    test_fs();
#ifdef _WIN32
    test_races();
#endif
    printf("\nsummary: %d passed, %d skipped, %d failed\n", g_pass, g_skip, g_fail);
    return g_fail ? 1 : 0;
}
