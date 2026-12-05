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

/* ======================================================================== */
/* Links inside the share: READLINK (NOTES 10ai.1)                          */
/* ======================================================================== */

static void host_rm_link(const char *path)
{
#ifdef _WIN32
    wchar_t *w = shfl_w_from_utf8(path);
    if (!DeleteFileW(w)) {
        RemoveDirectoryW(w);
    }
    free(w);
#else
    unlink(path);
#endif
}

static bool host_rename(const char *a, const char *b)
{
#ifdef _WIN32
    wchar_t *wa = shfl_w_from_utf8(a), *wb = shfl_w_from_utf8(b);
    BOOL ok = MoveFileW(wa, wb);
    free(wa);
    free(wb);
    return ok;
#else
    return rename(a, b) == 0;
#endif
}

/* native separators for link targets written with '/' */
static void nat(char *s)
{
#ifdef _WIN32
    for (; *s; s++) {
        if (*s == '/') {
            *s = '\\';
        }
    }
#else
    (void)s;
#endif
}

/* link `path` -> `target` (written as given, '/' converted on Windows). dir selects a
 * directory link; junction makes a Windows junction (absolute directory targets only). */
static bool mklink(const char *path, const char *target, bool dir, bool junction)
{
    char t[1500];
    snprintf(t, sizeof(t), "%s", target);
    nat(t);
#ifdef _WIN32
    if (junction && dir) {
        char cmd[3200];
        snprintf(cmd, sizeof(cmd), "cmd /c mklink /J \"%s\" \"%s\" >NUL 2>&1", path, t);
        return system(cmd) == 0 && host_exists(path);
    } else {
        wchar_t *l = shfl_w_from_utf8(path), *w = shfl_w_from_utf8(t);
        BOOLEAN ok = CreateSymbolicLinkW(l, w, (dir ? 0x1 : 0) | 0x2);
        free(l);
        free(w);
        return ok;
    }
#else
    (void)dir;
    (void)junction;
    return symlink(t, path) == 0;
#endif
}

/* an in-share link as the platform can make it safely readable: absolute on Windows (the
 * textual check against the root's final path), relative on Linux (RESOLVE_BENEATH refuses
 * absolute links) */
static bool mkin(const char *path, const char *abs_t, const char *rel_t, bool dir, bool junction)
{
#ifdef _WIN32
    (void)rel_t;
    return mklink(path, abs_t, dir, junction);
#else
    (void)abs_t;
    return mklink(path, rel_t, dir, false);
#endif
}

static int do_readlink(const char *share, const char *path, char *out, size_t cap)
{
    ShflPath p;
    int rc = pp(path, &p);
    if (!rc) {
        rc = shfl_host_readlink(share, &p, out, cap);
    }
    shfl_path_free(&p);
    return rc;
}

static void check_rl(const char *share, const char *path, int want_rc, const char *want,
                     const char *what)
{
    char out[4200] = "<untouched>";
    int rc = do_readlink(share, path, out, sizeof(out));
    if (want) {
        check(rc == 0 && !strcmp(out, want), "readlink %s: '%s' (rc=%d, got '%s')", what, want,
              rc, rc ? "" : out);
    } else {
        check(rc == want_rc, "readlink %s refused rc=%d (want %d)", what, rc, want_rc);
    }
}

static void test_rel_path(void)
{
    char o[64];
    check(shfl_rel_path("", "", o, sizeof(o)) == 0 && !strcmp(o, "."), "rel '' -> '' = '.'");
    check(shfl_rel_path("a", "a", o, sizeof(o)) == 0 && !strcmp(o, "."), "rel a -> a = '.'");
    check(shfl_rel_path("", "a/b", o, sizeof(o)) == 0 && !strcmp(o, "a/b"), "rel '' -> a/b");
    check(shfl_rel_path("a/b", "", o, sizeof(o)) == 0 && !strcmp(o, "../.."), "rel a/b -> root");
    check(shfl_rel_path("a/b", "a/c/d", o, sizeof(o)) == 0 && !strcmp(o, "../c/d"),
          "rel a/b -> a/c/d");
    check(shfl_rel_path("a/b", "a/b/c", o, sizeof(o)) == 0 && !strcmp(o, "c"), "rel a/b -> a/b/c");
    check(shfl_rel_path("a/b", "a", o, sizeof(o)) == 0 && !strcmp(o, ".."), "rel a/b -> a");
    check(shfl_rel_path("ab", "a/x", o, sizeof(o)) == 0 && !strcmp(o, "../a/x"),
          "rel: 'ab' is not a prefix of 'a'");
    check(shfl_rel_path("a/b", "a/b2", o, sizeof(o)) == 0 && !strcmp(o, "../b2"),
          "rel: 'b' is not a prefix of 'b2'");
    check(shfl_rel_path("a/b/c/d", "x", o, 8) == SHFL_VERR_BUFFER_OVERFLOW,
          "rel: too small a buffer -> BUFFER_OVERFLOW");
    check(shfl_rel_path("", "abcdefgh", o, 8) == SHFL_VERR_BUFFER_OVERFLOW,
          "rel: exact fit refused (room for the NUL)");
    check(shfl_rel_path("", "abcdef", o, 8) == 0, "rel: fits");
}

#ifdef _WIN32
# include <process.h>
typedef HANDLE shfl_thr_t;
# define THR_RET unsigned __stdcall
static bool thr_start(shfl_thr_t *t, unsigned (__stdcall *fn)(void *))
{
    *t = (HANDLE)_beginthreadex(NULL, 0, fn, NULL, 0, NULL);
    return *t != NULL;
}
static void thr_join(shfl_thr_t t)
{
    WaitForSingleObject(t, INFINITE);
    CloseHandle(t);
}
static long now_ms(void)
{
    return (long)GetTickCount();
}
#else
# include <pthread.h>
# include <time.h>
typedef pthread_t shfl_thr_t;
# define THR_RET void *
static bool thr_start(shfl_thr_t *t, void *(*fn)(void *))
{
    return pthread_create(t, NULL, fn, NULL) == 0;
}
static void thr_join(shfl_thr_t t)
{
    pthread_join(t, NULL);
}
static long now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long)(ts.tv_sec * 1000L + ts.tv_nsec / 1000000L);
}
#endif

static char g_lsh[1300], g_lout[1300], g_flip[1400], g_flip_in[1400], g_flip_out[1400],
            g_d[1400], g_d2[1400], g_dj[1400];
static volatile int g_lstop;

/* flips the link `flip` between a target in the share and one outside, by delete + create
 * (atomic rename over a directory link is not possible on Windows) */
static THR_RET flip_link_thread(void *arg)
{
    (void)arg;
    while (!g_lstop) {
        host_rm_link(g_flip);
        mklink(g_flip, g_flip_in, true, false);
        host_rm_link(g_flip);
        mklink(g_flip, g_flip_out, true, false);
    }
    return 0;
}

/* swaps the real directory d (holding the link) with a link to the outside */
static THR_RET flip_dir_thread(void *arg)
{
    (void)arg;
    while (!g_lstop) {
        host_rename(g_d, g_d2);         /* d (real) -> d2 */
        host_rename(g_dj, g_d);         /* dj (link to the outside copy) -> d */
        host_rename(g_d, g_dj);
        host_rename(g_d2, g_d);
    }
    return 0;
}

static char g_m2a[1400], g_m2b[1400];
static THR_RET m2_thread(void *arg)
{
    (void)arg;
    while (!g_lstop) {
        host_rename(g_m2a, g_m2b);
        host_rename(g_m2b, g_m2a);
    }
    return 0;
}
#ifdef _WIN32
static HANDLE g_pipe_h;
static volatile LONG g_pipe_seen;
static unsigned __stdcall pipe_listener(void *arg)
{
    (void)arg;
    if (ConnectNamedPipe(g_pipe_h, NULL) || GetLastError() == ERROR_PIPE_CONNECTED) {
        g_pipe_seen = 1;
    }
    return 0;
}
#endif

static void test_links_inside(void)
{
    char base[1100], p1[1400], p2[1400], t[1500], out[4200];
    int rc;
    ShflInfo info;
    ShflObj *o;
    uint32_t res;

    jp(base, sizeof(base), g_root, "lk");
    jp(g_lsh, sizeof(g_lsh), base, "share");
    jp(g_lout, sizeof(g_lout), base, "outside");
    host_mkdir(base);
    host_mkdir(g_lsh);
    host_mkdir(g_lout);
    jp(p1, sizeof(p1), g_lout, "secret.txt");
    host_write(p1, "SECRET");
    jp(p1, sizeof(p1), g_lsh, "real");
    host_mkdir(p1);
    jp(p2, sizeof(p2), p1, "f.txt");
    host_write(p2, "in-share");
    jp(p2, sizeof(p2), p1, "deep");
    host_mkdir(p2);
    jp(p1, sizeof(p1), p2, "g.txt");
    host_write(p1, "deep");
    jp(p1, sizeof(p1), g_lout, "dir");
    host_mkdir(p1);

#define LK(name) (jp(p1, sizeof(p1), g_lsh, name), p1)
#define SH(rel) (jp(t, sizeof(t), g_lsh, rel), nat(t), t)
    if (!mkin(LK("dl"), SH("real"), "real", true, true)) {
        skip("links inside the share (cannot create a directory link)");
        return;
    }
    /* absolute links (junction / absolute symlink) staying inside */
    check_rl(g_lsh, "/dl", 0, "real", "in-share directory link (absolute)");
    mkin(LK("fl"), SH("real/f.txt"), "real/f.txt", false, false);
    check_rl(g_lsh, "/fl", 0, "real/f.txt", "in-share file link (absolute)");
    mkin(LK("dl2"), SH("real/deep"), "real/deep", true, false);
    check_rl(g_lsh, "/dl2", 0, "real/deep", "in-share directory symlink to a subdirectory");
    /* relative links, ".." inside the targets */
    jp(p2, sizeof(p2), g_lsh, "real");
    jp(p1, sizeof(p1), p2, "rel");
    mklink(p1, "deep", true, false);
    check_rl(g_lsh, "/real/rel", 0, "deep", "relative link to a sibling directory");
    jp(p1, sizeof(p1), p2, "up");
    mklink(p1, "../real", true, false);
    check_rl(g_lsh, "/real/up", 0, ".", "relative '..' target back to its own directory");
    jp(p1, sizeof(p1), p2, "dots");
    mklink(p1, "../real/deep/../f.txt", false, false);
    check_rl(g_lsh, "/real/dots", 0, "f.txt",
             "'..' inside the target is resolved (canonical answer)");
    jp(p1, sizeof(p1), p2, "deep");
    jp(p2, sizeof(p2), p1, "upfile");
    mklink(p2, "../f.txt", false, false);
    check_rl(g_lsh, "/real/deep/upfile", 0, "../f.txt", "relative file link up one level");
    jp(p2, sizeof(p2), p1, "rootrel");
    mklink(p2, "../..", true, false);
    check_rl(g_lsh, "/real/deep/rootrel", 0, "../..", "relative link to the share root itself");
    /* links to the root itself */
    mkin(LK("rootabs"), g_lsh, ".", true, true);
    check_rl(g_lsh, "/rootabs", 0, ".", "absolute link to the share root (from the root)");
    mkin(LK("rootsym"), g_lsh, ".", true, false);
    check_rl(g_lsh, "/rootsym", 0, ".", "absolute symlink to the share root");
    /* chains: the answer is the final object */
    mkin(LK("chain2"), SH("real/f.txt"), "real/f.txt", false, false);
    mkin(LK("chain1"), SH("chain2"), "chain2", false, false);
    mklink(LK("chain0"), "chain1", false, false);
    check_rl(g_lsh, "/chain0", 0, "real/f.txt", "chain of three links resolves to the final file");
    /* loops and dangling links */
    mklink(LK("loopa"), "loopb", false, false);
    mklink(LK("loopb"), "loopa", false, false);
    check_rl(g_lsh, "/loopa", SHFL_VERR_ACCESS_DENIED, NULL, "a two-link loop");
    mklink(LK("selfl"), "selfl", false, false);
    check_rl(g_lsh, "/selfl", SHFL_VERR_ACCESS_DENIED, NULL, "a link to itself");
    mklink(LK("dangle"), "nothing-here", false, false);
    check_rl(g_lsh, "/dangle", SHFL_VERR_ACCESS_DENIED, NULL, "a dangling link");
    /* long chain, beyond what a kernel follows */
    {
        char n1[40], n2[40];
        bool ok = true;
        for (int i = 0; i < 50 && ok; i++) {
            snprintf(n1, sizeof(n1), "c%02d", i);
            snprintf(n2, sizeof(n2), "c%02d", i + 1);
            ok = mkin(LK(n1), i == 49 ? SH("real/f.txt") : n2, i == 49 ? "real/f.txt" : n2, false, false);
        }
        rc = do_readlink(g_lsh, "/c00", out, sizeof(out));
        check(!ok || rc == SHFL_VERR_ACCESS_DENIED || (rc == 0 && !strcmp(out, "real/f.txt")),
              "a 50-link chain is either followed to the file or refused (rc=%d)", rc);
    }
    /* links to the outside stay refused, however they are written */
    mklink(LK("o_abs"), g_lout, true, true);
    check_rl(g_lsh, "/o_abs", SHFL_VERR_ACCESS_DENIED, NULL, "junction to the outside");
    mklink(LK("o_sym"), g_lout, true, false);
    check_rl(g_lsh, "/o_sym", SHFL_VERR_ACCESS_DENIED, NULL, "directory symlink to the outside");
    jp(p2, sizeof(p2), g_lout, "secret.txt");
    mklink(LK("o_file"), p2, false, false);
    check_rl(g_lsh, "/o_file", SHFL_VERR_ACCESS_DENIED, NULL, "file link to the outside");
    mklink(LK("o_rel"), "../outside/secret.txt", false, false);
    check_rl(g_lsh, "/o_rel", SHFL_VERR_ACCESS_DENIED, NULL, "relative '..' link to the outside");
    mklink(LK("o_up"), "../../../../../../../../../../etc", true, false);
    check(do_readlink(g_lsh, "/o_up", out, sizeof(out)) < 0,
          "readlink link with many '..' above the root refused");
    mklink(LK("o_mid"), "real/../../outside/secret.txt", false, false);
    check_rl(g_lsh, "/o_mid", SHFL_VERR_ACCESS_DENIED, NULL,
             "target that starts inside and climbs out through '..'");
    mklink(LK("o_chain"), SH("o_file"), false, false);
    check_rl(g_lsh, "/o_chain", SHFL_VERR_ACCESS_DENIED, NULL, "chain whose last hop is outside");
    {
        /* an outside link pointing back inside: only the final target counts */
        jp(p2, sizeof(p2), g_lout, "back");
        mklink(p2, SH("real/f.txt"), false, false);
        mklink(LK("o_bounce"), p2, false, false);
        check_rl(g_lsh, "/o_bounce", SHFL_VERR_ACCESS_DENIED, NULL,
                 "link through an outside link that ends inside: refused (the outside hop is "
                 "never looked at)");
        /* a sibling directory whose name starts with the root's name is outside */
        snprintf(p2, sizeof(p2), "%s2", g_lsh);
        host_mkdir(p2);
        jp(p1, sizeof(p1), p2, "x.txt");
        host_write(p1, "sibling");
        mklink(LK("o_sib"), p1, false, false);
        check_rl(g_lsh, "/o_sib", SHFL_VERR_ACCESS_DENIED, NULL,
                 "sibling directory whose name starts with the share's name");
    }
    /* things that are not (usable) links */
    check_rl(g_lsh, "/real/f.txt", SHFL_VERR_INVALID_PARAMETER, NULL, "a regular file");
    check_rl(g_lsh, "/real", SHFL_VERR_INVALID_PARAMETER, NULL, "a directory");
    check_rl(g_lsh, "/", SHFL_VERR_INVALID_PARAMETER, NULL, "the root");
    check_rl(g_lsh, "/nosuch", SHFL_VERR_FILE_NOT_FOUND, NULL, "a missing name");
    check_rl(g_lsh, "/o_sym/secret.txt", SHFL_VERR_ACCESS_DENIED, NULL,
             "a path through a link to the outside");
    check(do_readlink(g_lsh, "/dl", out, 4) == SHFL_VERR_BUFFER_OVERFLOW &&
          do_readlink(g_lsh, "/dl", out, 5) == 0, "a small buffer is not overrun");
    /* the other calls still never follow a link: the guest resolves it hop by hop */
    check(do_create(g_lsh, false, "/dl", CF_OPENDIR, &o, &res) == SHFL_VERR_ACCESS_DENIED && !o,
          "opendir of an in-share link is still refused (the guest resolves it itself)");
    check(do_create(g_lsh, false, "/fl", CF_OPEN_R, &o, &res) == SHFL_VERR_ACCESS_DENIED && !o,
          "open of an in-share file link is still refused");
    rc = do_lookup(g_lsh, "/fl", &info);
    check(rc == 0 && (info.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_SYMLINK,
          "an in-share link is still reported as a symlink");
    check(do_create(g_lsh, false, "/o_file", SHFL_CF_ACT_OVERWRITE_IF_EXISTS |
                    SHFL_CF_ACT_CREATE_IF_NEW | SHFL_CF_ACCESS_WRITE, &o, &res) ==
          SHFL_VERR_ACCESS_DENIED && !o, "overwrite through an outside link refused");
    jp(p2, sizeof(p2), g_lout, "secret.txt");
    {
        FILE *f = fopen(p2, "rb");
        char b[16] = { 0 };
        if (f) {
            if (fread(b, 1, sizeof(b) - 1, f) == 0) {
                b[0] = 0;
            }
            fclose(f);
        }
        check(!strcmp(b, "SECRET"), "the file outside is unchanged");
    }

    /* ---- review round: no oracle, no side effects, one refusal status -------------------- */
    {
        int codes[8], nc = 0;
        char pl[1400], pm[1400];
        /* what is outside is not observable: an existing and a missing outside target, a
         * dangling and a looping in-share link, a device and a FIFO all give one status */
        jp(pl, sizeof(pl), g_lout, "exists.txt");
        host_write(pl, "x");
        mklink(LK("a_exist"), "../outside/exists.txt", false, false);
        mklink(LK("a_miss"), "../outside/missing.txt", false, false);
        mklink(LK("a_miss2"), "../nonexistent-sibling/x", false, false);
        mklink(LK("a_dev"), "../../../../../../../../../../dev/null", false, false);
        codes[nc++] = do_readlink(g_lsh, "/a_exist", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/a_miss", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/a_miss2", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/a_dev", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/dangle", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/loopa", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/o_rel", out, sizeof(out));
        codes[nc++] = do_readlink(g_lsh, "/o_up", out, sizeof(out));
        {
            bool same = true;
            for (int i = 1; i < nc; i++) {
                same = same && codes[i] == codes[0];
            }
            check(same && codes[0] == SHFL_VERR_ACCESS_DENIED,
                  "outside existing/missing, device, dangling and loop: one status (%d %d %d %d "
                  "%d %d %d %d)", codes[0], codes[1], codes[2], codes[3], codes[4], codes[5],
                  codes[6], codes[7]);
        }
        /* the same link moved up and down: outside existence is still not observable (the
         * reviewers' PoC A: rename a planted relative link one level and compare) */
        jp(pm, sizeof(pm), g_lsh, "adir");
        host_mkdir(pm);
        jp(pl, sizeof(pl), pm, "m1");
        mklink(pl, "../../outside/exists.txt", false, false);
        jp(pl, sizeof(pl), pm, "m2");
        mklink(pl, "../../outside/missing.txt", false, false);
        {
            int r1 = do_readlink(g_lsh, "/adir/m1", out, sizeof(out));
            int r2 = do_readlink(g_lsh, "/adir/m2", out, sizeof(out));
            check(r1 == r2 && r1 == SHFL_VERR_ACCESS_DENIED,
                  "planted links one level deeper: existing and missing outside target alike "
                  "(%d, %d)", r1, r2);
        }
#ifndef _WIN32
        {   /* an absolute link that lies in the share is refused by RESOLVE_BENEATH */
            int r = do_readlink(g_lsh, "/o_sib", out, sizeof(out));
            mklink(LK("abs_in"), SH("real/f.txt"), false, false);
            check(r == SHFL_VERR_ACCESS_DENIED &&
                  do_readlink(g_lsh, "/abs_in", out, sizeof(out)) == SHFL_VERR_ACCESS_DENIED,
                  "linux: an absolute link is refused even when it points into the share");
        }
        {   /* a FIFO target is never opened */
            char ff[1400];
            jp(ff, sizeof(ff), g_lout, "fifo");
            if (mkfifo(ff, 0600) == 0) {
                mklink(LK("a_fifo"), "../outside/fifo", false, false);
                check(do_readlink(g_lsh, "/a_fifo", out, sizeof(out)) ==
                      SHFL_VERR_ACCESS_DENIED, "link to an outside FIFO: refused, no hang");
            }
        }
#endif
    }
#ifdef _WIN32
    {   /* PoC B: a link to a named pipe must not make us connect; UNC / device targets are
         * refused without being opened */
        char pname[128];
        HANDLE pipe, th;
        int rc2;
        long t0;
        snprintf(pname, sizeof(pname), "\\\\.\\pipe\\shfl_rl_test_%lu", GetCurrentProcessId());
        pipe = CreateNamedPipeA(pname, PIPE_ACCESS_DUPLEX, PIPE_TYPE_BYTE, 1, 512, 512, 0, NULL);
        if (pipe != INVALID_HANDLE_VALUE &&
            mklink(LK("a_pipe"), pname, false, false)) {
            g_pipe_h = pipe;
            g_pipe_seen = 0;
            th = (HANDLE)_beginthreadex(NULL, 0, pipe_listener, NULL, 0, NULL);
            rc2 = do_readlink(g_lsh, "/a_pipe", out, sizeof(out));
            WaitForSingleObject(th, 1500);
            check(rc2 == SHFL_VERR_ACCESS_DENIED && !g_pipe_seen,
                  "link to a named pipe: refused (%d), the pipe saw no client", rc2);
            if (g_pipe_seen) {                    /* release the waiting listener thread */
                DisconnectNamedPipe(pipe);
            } else {
                CancelSynchronousIo(th);
            }
            CloseHandle(th);
            CloseHandle(pipe);
        } else {
            skip("pipe link test (cannot create the pipe or the link)");
        }
        t0 = now_ms();
        mklink(LK("a_unc"), "\\\\127.0.0.1\\c$\\x", false, false);
        mklink(LK("a_unc2"), "\\\\?\\UNC\\127.0.0.1\\c$\\x", false, false);
        mklink(LK("a_nul"), "\\\\.\\NUL", false, false);
        mklink(LK("a_gl"), "\\\\?\\GLOBALROOT\\Device\\Null", false, false);
        mklink(LK("a_vol"), "\\\\?\\Volume{00000000-0000-0000-0000-000000000000}\\x", false, false);
        mklink(LK("a_drv"), "C:x", false, false);
        mklink(LK("a_cur"), "\\Windows\\win.ini", false, false);
        {
            const char *n[] = { "/a_unc", "/a_unc2", "/a_nul", "/a_gl", "/a_vol", "/a_drv",
                                "/a_cur" };
            bool all = true;
            for (int i = 0; i < 7; i++) {
                all = all && do_readlink(g_lsh, n[i], out, sizeof(out)) == SHFL_VERR_ACCESS_DENIED;
            }
            check(all && now_ms() - t0 < 3000,
                  "UNC, \\\\?\\UNC, \\\\.\\NUL, GLOBALROOT, Volume, drive-relative and root-relative "
                  "targets: one refusal, no network wait (%ld ms)", now_ms() - t0);
        }
        /* junction made by hand with a UNC / device substitute name is covered by the same
         * parser (mount point tag); a junction to a mount point or another volume */
        mklink(LK("a_c"), "C:\\", true, true);
        check(do_readlink(g_lsh, "/a_c", out, sizeof(out)) == SHFL_VERR_ACCESS_DENIED,
              "junction to another drive's root: refused");
    }
#endif
    {   /* shfl_rel_path never writes past its buffer (reviewers' PoC D) */
        static const char *comp[] = { "a", "b", "ab", "x", "\xc3\xa4", "long_component_name" };
        char par[256], tgt[256], *ob;
        long bad = 0;
        srand(1);
        for (int it = 0; it < 100000; it++) {
            char *v[2] = { par, tgt };
            size_t cp;
            for (int k = 0; k < 2; k++) {
                int dd = rand() % 5;
                v[k][0] = 0;
                for (int i = 0; i < dd; i++) {
                    if (i) {
                        strcat(v[k], "/");
                    }
                    strcat(v[k], comp[rand() % 6]);
                }
            }
            cp = 1 + (size_t)(rand() % 64);
            ob = malloc(cp);
            if (shfl_rel_path(par, tgt, ob, cp) == 0 && strlen(ob) >= cp) {
                bad++;
            }
            free(ob);
        }
        check(bad == 0, "rel_path fuzz: 100000 random pairs, no overrun");
    }
    {   /* M2: an ancestor renamed while READLINK runs must not make the answer climb above the
         * guest's own mount point (reviewers' rl_poc2) */
        char a1[1400], a2[1400], pp[1400];
        shfl_thr_t th3;
        long t0, n = 0, odd = 0, okc = 0;
        jp(pp, sizeof(pp), g_lsh, "m2");
        host_mkdir(pp);
        jp(a1, sizeof(a1), g_lsh, "m2/x");
        host_mkdir(a1);
        jp(a2, sizeof(a2), g_lsh, "m2/x/y");
        host_mkdir(a2);
        jp(a1, sizeof(a1), g_lsh, "m2/t");
        host_write(a1, "t");
        jp(a1, sizeof(a1), g_lsh, "m2/a");
        host_mkdir(a1);
        jp(pp, sizeof(pp), a1, "l");
        mklink(pp, "../t", false, false);
        snprintf(g_m2a, sizeof(g_m2a), "%s", a1);
        jp(g_m2b, sizeof(g_m2b), g_lsh, "m2/x/y/a");
        g_lstop = 0;
        if (thr_start(&th3, m2_thread)) {
            t0 = now_ms();
            while (now_ms() - t0 < 3000) {
                int rc3 = do_readlink(g_lsh, "/m2/a/l", out, sizeof(out));
                n++;
                if (rc3 == 0 && strcmp(out, "../t") == 0) {
                    okc++;
                } else if (rc3 == 0) {
                    odd++;
                    printf("   unexpected answer '%s'\n", out);
                }
            }
            g_lstop = 1;
            thr_join(th3);
            check(odd == 0, "ancestor renamed during READLINK: no answer but ../t "
                  "(%ld calls, %ld answered, %ld other)", n, okc, odd);
        }
    }

    /* ---- second review: case-sensitive folders, step cap, unrelated renames ----------- */
#ifdef _WIN32
    {   /* poc_cs: in a case-sensitive folder "share" and "Share" differ; a link from the share
         * "Share" to the outside sibling "share" must not be taken for an in-share link */
        char cs[1300], a[1400], b[1400], t2[1500], cmd[3000];
        jp(cs, sizeof(cs), g_lsh, "cs");
        host_mkdir(cs);
        snprintf(cmd, sizeof(cmd), "fsutil file setCaseSensitiveInfo \"%s\" enable >NUL 2>&1", cs);
        if (system(cmd) == 0) {
            char shr[1500];
            jp(a, sizeof(a), cs, "Share");
            jp(b, sizeof(b), cs, "share");
            host_mkdir(a);
            host_mkdir(b);
            jp(t2, sizeof(t2), a, "secret");
            host_write(t2, "inside");
            jp(t2, sizeof(t2), b, "secret");
            host_write(t2, "OUTSIDE");
            snprintf(shr, sizeof(shr), "%s", a);
            jp(t2, sizeof(t2), a, "j");
            jp(cmd, sizeof(cmd), b, "secret");
            mklink(t2, cmd, false, false);              /* -> ...\cs\share\secret (outside) */
            jp(t2, sizeof(t2), a, "jok");
            jp(cmd, sizeof(cmd), a, "secret");
            mklink(t2, cmd, false, false);              /* -> ...\cs\Share\secret (inside) */
            check(do_readlink(shr, "/j", out, sizeof(out)) == SHFL_VERR_ACCESS_DENIED,
                  "case-sensitive folder: a link to the sibling 'share' is not the share 'Share'");
            rc = do_readlink(shr, "/jok", out, sizeof(out));
            check(rc == 0 && !strcmp(out, "secret"),
                  "case-sensitive folder: a link with the share's own spelling still works (rc=%d)",
                  rc);
        } else {
            skip("case-sensitive folder test (fsutil setCaseSensitiveInfo not available)");
        }
    }
    {   /* the drive letter may be spelled in either case */
        char tgt2[1500];
        snprintf(tgt2, sizeof(tgt2), "%s", g_lsh);
        tgt2[0] = (char)(tgt2[0] >= 'a' ? tgt2[0] - 32 : tgt2[0] + 32);
        jp(p2, sizeof(p2), tgt2, "real");
        mklink(LK("dl_case"), p2, true, false);
        rc = do_readlink(g_lsh, "/dl_case", out, sizeof(out));
        check(rc == 0 && !strcmp(out, "real"), "drive letter in the other case still matches "
              "(rc=%d '%s')", rc, rc ? "" : out);
    }
    {   /* 8 links with 600-component targets each: more steps than any real walk needs */
        char big[1300], nm[40], tg[1400];
        long t0 = now_ms();
        big[0] = 0;
        for (int i = 0; i < 600; i++) {
            strcat(big, "./");
        }
        for (int i = 0; i < 8; i++) {
            snprintf(nm, sizeof(nm), "bg%d", i);
            if (i < 7) {
                snprintf(tg, sizeof(tg), "%sbg%d", big, i + 1);
            } else {
                snprintf(tg, sizeof(tg), "%sreal/f.txt", big);
            }
            mklink(LK(nm), tg, false, false);
        }
        rc = do_readlink(g_lsh, "/bg0", out, sizeof(out));
        check(rc == SHFL_VERR_ACCESS_DENIED && now_ms() - t0 < 2000,
              "walk step cap: eight 600-component link targets refused (rc=%d, %ld ms)", rc,
              now_ms() - t0);
        snprintf(tg, sizeof(tg), "%sreal/f.txt", big);
        mklink(LK("bg_ok"), tg, false, false);
        rc = do_readlink(g_lsh, "/bg_ok", out, sizeof(out));
        check(rc == 0 && !strcmp(out, "real/f.txt"), "walk step cap: one long target is fine");
    }
#else
    {   /* poc_lx: unrelated renames elsewhere on the host make openat2 return EAGAIN now and
         * then; READLINK retries, so (nearly) every call still answers */
        char ob[1400], x[1500], y[1500];
        shfl_thr_t th4;
        int ok2 = 0, refused2 = 0;
        jp(ob, sizeof(ob), g_lout, "unrelated");
        host_mkdir(ob);
        jp(x, sizeof(x), ob, "r1");
        jp(y, sizeof(y), ob, "r2");
        host_mkdir(x);
        snprintf(g_m2a, sizeof(g_m2a), "%s", x);
        snprintf(g_m2b, sizeof(g_m2b), "%s", y);
        mklink(LK("rn_up"), "real/f.txt", false, false);
        jp(p2, sizeof(p2), g_lsh, "real/deep/up2");
        mklink(p2, "../f.txt", false, false);
        g_lstop = 0;
        if (thr_start(&th4, m2_thread)) {
            for (int i = 0; i < 40000; i++) {
                if (do_readlink(g_lsh, "/real/deep/up2", out, sizeof(out)) == 0) {
                    ok2++;
                } else {
                    refused2++;
                }
            }
            g_lstop = 1;
            thr_join(th4);
            check(refused2 * 200 < ok2 + refused2,
                  "unrelated host renamer: %d answers, %d refusals of 40000 (EAGAIN retried)",
                  ok2, refused2);
        }
    }
#endif

    /* ---- the link swapped while it is read -------------------------------------- */
    {
        char *secs = getenv("SHFL_RACE_SECONDS");
        long dur = (secs ? atoi(secs) : 5) * 1000L, t0;
        unsigned long it = 0, in_ok = 0, refused = 0, bad = 0;
        shfl_thr_t th;

        /* (a) the link's target flips between inside and outside */
        jp(g_flip, sizeof(g_flip), g_lsh, "flip");
        jp(g_flip_in, sizeof(g_flip_in), g_lsh, "real");
        jp(g_flip_out, sizeof(g_flip_out), g_lout, "dir");
        if (mklink(g_flip, g_flip_in, true, false)) {
            g_lstop = 0;
            if (thr_start(&th, flip_link_thread)) {
                t0 = now_ms();
                while (now_ms() - t0 < dur) {
                    it++;
                    rc = do_readlink(g_lsh, "/flip", out, sizeof(out));
                    /* "real" is the inside target. On Linux the kernel itself sometimes
                     * resolves a symlink that is being replaced as its own directory (or
                     * even "/"; linux_kernel_symlink_swap_quirk.txt): that comes out as "."
                     * (inside the share) or is refused, never an object outside. */
                    if (rc == 0 && (!strcmp(out, "real") || !strcmp(out, "."))) {
                        in_ok++;
                    } else if (rc != 0) {
                        refused++;
                    } else {
                        bad++;
                        printf("   unexpected answer '%s'\n", out);
                    }
                }
                g_lstop = 1;
                thr_join(th);
                check(bad == 0 && it > 0,
                      "live: link flipped inside/outside while read (%lu calls: %lu answered "
                      "'real', %lu refused, %lu other)", it, in_ok, refused, bad);
            }
            host_rm_link(g_flip);
        } else {
            skip("link flip race (cannot create a directory symlink)");
        }

        /* (b) the directory that holds the link is swapped for a link to the outside */
        {
            char lp[1400];
            shfl_thr_t th2;
            jp(g_d, sizeof(g_d), g_lsh, "swapd");
            jp(g_d2, sizeof(g_d2), g_lsh, "swapd2");
            jp(g_dj, sizeof(g_dj), g_lsh, "swapj");
            host_mkdir(g_d);
            jp(lp, sizeof(lp), g_d, "l");
            mklink(lp, "../real", true, false);
            jp(p1, sizeof(p1), g_lout, "swapout");
            host_mkdir(p1);
            jp(lp, sizeof(lp), p1, "l");
            mklink(lp, g_lsh, true, false);       /* the outside "l" leads to the root */
            if (mklink(g_dj, p1, true, true)) {
                it = in_ok = refused = bad = 0;
                g_lstop = 0;
                if (thr_start(&th2, flip_dir_thread)) {
                    t0 = now_ms();
                    while (now_ms() - t0 < dur) {
                        it++;
                        rc = do_readlink(g_lsh, "/swapd/l", out, sizeof(out));
                        if (rc == 0 && !strcmp(out, "../real")) {
                            in_ok++;
                        } else if (rc != 0) {
                            refused++;
                        } else {
                            bad++;
                            printf("   unexpected answer '%s'\n", out);
                        }
                    }
                    g_lstop = 1;
                    thr_join(th2);
                    check(bad == 0 && it > 0,
                          "live: directory above the link swapped for a link to the outside "
                          "(%lu calls: %lu answered, %lu refused, %lu other)", it, in_ok,
                          refused, bad);
                }
            } else {
                skip("directory swap race (cannot create the outside link)");
            }
        }
    }
}

#ifndef _WIN32
/* L1 / PoC C: the share root renamed away and replaced by a link to / between the parent walk
 * and the end of READLINK; the walk's own root fd is used, so nothing can be answered for a
 * link that leads out of the share */
static char g_rs_sh[1300], g_rs_real[1300];
static void *rootswap_thread(void *arg)
{
    (void)arg;
    while (!g_lstop) {
        rename(g_rs_sh, g_rs_real);
        symlink("/", g_rs_sh);
        unlink(g_rs_sh);
        rename(g_rs_real, g_rs_sh);
    }
    return NULL;
}

static void test_rootswap(void)
{
    char base[1100], p1[1400], out[4200];
    shfl_thr_t th;
    long n = 0, leaks = 0, t0;
    jp(base, sizeof(base), g_root, "rootswap");
    host_mkdir(base);
    jp(g_rs_sh, sizeof(g_rs_sh), base, "share");
    snprintf(g_rs_real, sizeof(g_rs_real), "%s.real", g_rs_sh);
    host_mkdir(g_rs_sh);
    jp(p1, sizeof(p1), g_rs_sh, "ol");
    symlink("/etc/hostname", p1);
    jp(p1, sizeof(p1), g_rs_sh, "ol2");
    symlink("../../../../../../etc/hostname", p1);
    g_lstop = 0;
    if (thr_start(&th, rootswap_thread)) {
        t0 = now_ms();
        while (now_ms() - t0 < 2000) {
            if (do_readlink(g_rs_sh, "/ol", out, sizeof(out)) == 0 ||
                do_readlink(g_rs_sh, "/ol2", out, sizeof(out)) == 0) {
                leaks++;
            }
            n++;
        }
        g_lstop = 1;
        thr_join(th);
        check(leaks == 0, "share root swapped for a link to / during READLINK: no answer "
              "for outside links (%ld calls)", n);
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
    test_rel_path();
    test_links_inside();
#ifndef _WIN32
    test_rootswap();
#endif
#ifdef _WIN32
    test_races();
#endif
    printf("\nsummary: %d passed, %d skipped, %d failed\n", g_pass, g_skip, g_fail);
    return g_fail ? 1 : 0;
}
