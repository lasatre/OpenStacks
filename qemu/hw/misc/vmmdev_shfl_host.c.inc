/*
 * vmmdev_shfl_host.c.inc - host file access for the VBoxSharedFolders service.
 *
 * Included by vmmdev.c (the HGCM protocol side lives in vmmdev_shfl.c.inc) and by
 * qemu/tests/shfl_host_test.c (a standalone test). Plain C, no QEMU or glib
 * dependencies, so the test builds with nothing but a compiler.
 *
 * Every guest path is relative to a share root and must stay inside it:
 *   - shfl_path_parse() validates the guest's UTF-8 path and splits it into
 *     components: no "..", no NUL, bounded lengths; on Windows also no
 *     \ : * ? " < > | or control characters, no trailing dot/space and no device
 *     names (CON, NUL, COM1, ...). ':' covers drive letters and alternate data
 *     streams.
 *   - The parent directory of the target is opened from the root:
 *       Linux:   component by component with O_NOFOLLOW (any symlink in the path is
 *                refused, the openat2(RESOLVE_NO_SYMLINKS) equivalent);
 *       Windows: by path, then GetFinalPathNameByHandleW() of the opened parent must
 *                lie under the root's final path (junctions, symlinks, mount points
 *                and 8.3 names on intermediate components are all resolved by then).
 *   - The last component is never followed: Linux uses *at() calls relative to the
 *     parent fd with O_NOFOLLOW / AT_SYMLINK_NOFOLLOW; Windows opens
 *     <final parent>\<name> with FILE_FLAG_OPEN_REPARSE_POINT and never uses a
 *     disposition that creates or truncates through a link (CREATE_NEW +
 *     OPEN_REPARSE_POINT, truncation through the handle afterwards).
 *   - Symlinks/junctions are reported to the guest as symlinks (lstat semantics);
 *     opening one is refused, removing/renaming one acts on the link itself.
 *     shfl_host_readlink() answers only for a link whose final target lies under the
 *     root, with the path from the link's directory; no other call follows a link (the
 *     guest resolves hop by hop).
 * A read-only share is enforced by the protocol layer (VERR_WRITE_PROTECT) and also
 * here for remove/rename/create.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#include <stdint.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>
#ifdef _WIN32
# include <windows.h>
#else
# include <limits.h>
# include <fcntl.h>
# include <unistd.h>
# include <dirent.h>
# include <sys/stat.h>
# include <sys/statvfs.h>
# include <sys/syscall.h>
# include <sys/time.h>
#endif

/* ---- IPRT status codes (include/iprt/err.h) -------------------------------- */
#define SHFL_VINF_SUCCESS            0
#define SHFL_VERR_INVALID_PARAMETER  (-2)
#define SHFL_VERR_INVALID_HANDLE     (-4)
#define SHFL_VERR_NO_MEMORY          (-8)
#define SHFL_VERR_NOT_IMPLEMENTED    (-12)
#define SHFL_VERR_NOT_SUPPORTED      (-37)
#define SHFL_VERR_ACCESS_DENIED      (-38)
#define SHFL_VERR_BUFFER_OVERFLOW    (-41)
#define SHFL_VERR_FILE_NOT_FOUND     (-102)
#define SHFL_VERR_PATH_NOT_FOUND     (-103)
#define SHFL_VERR_INVALID_NAME       (-104)
#define SHFL_VERR_ALREADY_EXISTS     (-105)
#define SHFL_VERR_TOO_MANY_OPEN_FILES (-106)
#define SHFL_VERR_WRITE_PROTECT      (-113)
#define SHFL_VERR_SHARING_VIOLATION  (-114)
#define SHFL_VERR_NOT_SAME_DEVICE    (-119)
#define SHFL_VERR_FILENAME_TOO_LONG  (-120)
#define SHFL_VERR_DIR_NOT_EMPTY      (-125)
#define SHFL_VERR_NOT_A_DIRECTORY    (-126)
#define SHFL_VERR_IS_A_DIRECTORY     (-127)
#define SHFL_VERR_FILE_TOO_BIG       (-128)
#define SHFL_VERR_DISK_FULL          (-152)
#define SHFL_VERR_NO_MORE_FILES      (-201)
#define SHFL_VERR_DEV_IO_ERROR       (-250)

/* ---- SHFL constants (include/VBox/shflsvc.h) ------------------------------- */
#define SHFL_NO_RESULT        0
#define SHFL_PATH_NOT_FOUND   1
#define SHFL_FILE_NOT_FOUND   2
#define SHFL_FILE_EXISTS      3
#define SHFL_FILE_CREATED     4
#define SHFL_FILE_REPLACED    5

#define SHFL_CF_LOOKUP                 0x00000001
#define SHFL_CF_OPEN_TARGET_DIRECTORY  0x00000002
#define SHFL_CF_DIRECTORY              0x00000004
#define SHFL_CF_ACT_MASK_IF_EXISTS     0x000000F0
#define SHFL_CF_ACT_OPEN_IF_EXISTS     0x00000000
#define SHFL_CF_ACT_FAIL_IF_EXISTS     0x00000010
#define SHFL_CF_ACT_REPLACE_IF_EXISTS  0x00000020
#define SHFL_CF_ACT_OVERWRITE_IF_EXISTS 0x00000030
#define SHFL_CF_ACT_MASK_IF_NEW        0x00000F00
#define SHFL_CF_ACT_CREATE_IF_NEW      0x00000000
#define SHFL_CF_ACT_FAIL_IF_NEW        0x00000100
#define SHFL_CF_ACCESS_READ            0x00001000
#define SHFL_CF_ACCESS_WRITE           0x00002000
#define SHFL_CF_ACCESS_ATTR_WRITE      0x00020000
#define SHFL_CF_ACCESS_APPEND          0x00040000

#define SHFL_REMOVE_FILE      0x1
#define SHFL_REMOVE_DIR       0x2
#define SHFL_REMOVE_SYMLINK   0x4
#define SHFL_RENAME_FILE      0x1
#define SHFL_RENAME_DIR       0x2
#define SHFL_RENAME_REPLACE_IF_EXISTS 0x4

/* RTFS_* mode bits (include/iprt/fs.h): unix type/permissions, DOS attributes << 16 */
#define SHFL_RTFS_TYPE_MASK       0170000u
#define SHFL_RTFS_TYPE_DIRECTORY  0040000u
#define SHFL_RTFS_TYPE_FILE       0100000u
#define SHFL_RTFS_TYPE_SYMLINK    0120000u
#define SHFL_RTFS_DOS_SHIFT       16
#define SHFL_RTFS_DOS_READONLY    (0x01u << 16)
#define SHFL_RTFS_DOS_DIRECTORY   (0x10u << 16)

/* Limits: VBox guest paths are at most 4 KiB; NAME_MAX components. */
#define SHFL_MAX_PATH_BYTES  4095
#define SHFL_MAX_COMP_BYTES  255
#define SHFL_MAX_DEPTH       256
#define SHFL_DIRBUF          8192   /* one directory batch (Windows), freed at the end */

typedef struct ShflPath {
    char *buf;                     /* the path, separators replaced by NUL */
    char *comp[SHFL_MAX_DEPTH];
    int   n;                       /* 0 = the share root itself */
} ShflPath;

typedef struct ShflInfo {          /* SHFLFSOBJINFO, host-neutral */
    int64_t  size, alloc;
    int64_t  atime, mtime, ctime, btime;     /* ns since 1970-01-01 */
    uint32_t mode;                           /* RTFS_* */
    uint32_t nlink;
    uint64_t inode;
    uint32_t dev;
} ShflInfo;

typedef struct ShflVolInfo {
    int64_t  total, avail;
    uint32_t alloc_unit, sector, serial, max_comp;
} ShflVolInfo;

typedef struct ShflObj {           /* one open host object (SHFL handle) */
    bool is_dir;
    bool can_write;
    bool append;
    char *name_utf8;               /* last directory entry name handed out (dirs) */
#ifdef _WIN32
    HANDLE h;
    uint8_t *dbuf;                 /* FileIdBothDirectoryInfo batch */
    uint32_t dlen, dpos;
    bool dfirst, dend;
#else
    int fd;
    DIR *dir;
    bool pend_valid, dend;
    ShflInfo pend_info;
#endif
} ShflObj;

typedef struct ShflDirEnt {
    const char *name;              /* UTF-8, NUL-terminated, valid until the next call */
    size_t name_len;
    ShflInfo info;
} ShflDirEnt;

/* ------------------------------------------------------------------------- */
/* Path validation                                                           */
/* ------------------------------------------------------------------------- */

/* Strict UTF-8 (no overlongs, no surrogates, <= U+10FFFF). */
static bool shfl_utf8_valid(const unsigned char *s, size_t n, size_t *n16)
{
    size_t i = 0, units = 0;
    while (i < n) {
        unsigned c = s[i];
        uint32_t cp;
        int k;
        if (c < 0x80) {
            i++;
            units++;
            continue;
        } else if (c >= 0xc2 && c <= 0xdf) {
            k = 1; cp = c & 0x1f;
        } else if (c >= 0xe0 && c <= 0xef) {
            k = 2; cp = c & 0x0f;
        } else if (c >= 0xf0 && c <= 0xf4) {
            k = 3; cp = c & 0x07;
        } else {
            return false;
        }
        if (n - i <= (size_t)k) {
            return false;
        }
        for (int j = 1; j <= k; j++) {
            if ((s[i + j] & 0xc0) != 0x80) {
                return false;
            }
            cp = (cp << 6) | (s[i + j] & 0x3f);
        }
        if ((k == 2 && cp < 0x800) || (k == 3 && (cp < 0x10000 || cp > 0x10ffff)) ||
            (cp >= 0xd800 && cp <= 0xdfff)) {
            return false;
        }
        units += cp >= 0x10000 ? 2 : 1;
        i += k + 1;
    }
    if (n16) {
        *n16 = units;
    }
    return true;
}

#ifdef _WIN32
#define SHFL_HOST_WINDOWS_NAMES 1
#endif

/* Windows naming rules for one component (also usable on other hosts for tests). */
static inline bool shfl_win_name_ok(const char *c)
{
    static const char *const dev[] = { "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
                                       "CLOCK$" };
    size_t len = strlen(c), base;
    const unsigned char *u = (const unsigned char *)c;

    if (len == 0) {
        return false;
    }
    for (size_t i = 0; i < len; i++) {
        if (u[i] < 0x20 || strchr("<>:\"/\\|?*", u[i])) {
            return false;
        }
    }
    if (c[len - 1] == '.' || c[len - 1] == ' ') {
        return false;
    }
    /* device names, also with an extension ("nul.txt") or trailing spaces */
    base = strcspn(c, ".");
    while (base > 0 && c[base - 1] == ' ') {
        base--;
    }
    for (size_t d = 0; d < sizeof(dev) / sizeof(dev[0]); d++) {
        if (base == strlen(dev[d])) {
            size_t i;
            for (i = 0; i < base; i++) {
                char a = c[i], b = dev[d][i];
                if (a >= 'a' && a <= 'z') {
                    a -= 32;
                }
                if (a != b) {
                    break;
                }
            }
            if (i == base) {
                return false;
            }
        }
    }
    if (base >= 4 && base <= 5) {
        char p[4] = { c[0], c[1], c[2], 0 };
        for (int i = 0; i < 3; i++) {
            if (p[i] >= 'a' && p[i] <= 'z') {
                p[i] -= 32;
            }
        }
        if (!strcmp(p, "COM") || !strcmp(p, "LPT")) {
            /* COM0-9 / LPT0-9, and the superscripts 1-3 (U+00B9, U+00B2, U+00B3) */
            if (base == 4 && c[3] >= '0' && c[3] <= '9') {
                return false;
            }
            if (base == 5 && u[3] == 0xc2 && (u[4] == 0xb9 || u[4] == 0xb2 || u[4] == 0xb3)) {
                return false;
            }
        }
    }
    return true;
}

/*
 * Validate and split a guest path (UTF-8, '/'-separated, relative to the share
 * root, may start with '/'). len excludes the terminating NUL.
 */
static int shfl_path_parse(const char *s, size_t len, ShflPath *p)
{
    size_t n16;
    char *b;

    memset(p, 0, sizeof(*p));
    if (len > SHFL_MAX_PATH_BYTES) {
        return SHFL_VERR_FILENAME_TOO_LONG;
    }
    if (memchr(s, 0, len) != NULL) {
        return SHFL_VERR_INVALID_NAME;
    }
    if (!shfl_utf8_valid((const unsigned char *)s, len, &n16)) {
        return SHFL_VERR_INVALID_NAME;
    }
    b = malloc(len + 1);
    if (!b) {
        return SHFL_VERR_NO_MEMORY;
    }
    memcpy(b, s, len);
    b[len] = 0;
    p->buf = b;
    for (size_t i = 0; i <= len;) {
        size_t j = i;
        while (j < len && b[j] != '/') {
            j++;
        }
        b[j] = 0;
        if (j > i && !(j - i == 1 && b[i] == '.')) {
            char *c = b + i;
            size_t clen = j - i;
            if (clen == 2 && c[0] == '.' && c[1] == '.') {
                free(b);
                memset(p, 0, sizeof(*p));
                return SHFL_VERR_INVALID_NAME;
            }
#ifdef SHFL_HOST_WINDOWS_NAMES
            shfl_utf8_valid((const unsigned char *)c, clen, &n16);
            if (n16 > SHFL_MAX_COMP_BYTES) {
#else
            if (clen > SHFL_MAX_COMP_BYTES) {
#endif
                free(b);
                memset(p, 0, sizeof(*p));
                return SHFL_VERR_FILENAME_TOO_LONG;
            }
#ifdef SHFL_HOST_WINDOWS_NAMES
            if (!shfl_win_name_ok(c)) {
                free(b);
                memset(p, 0, sizeof(*p));
                return SHFL_VERR_INVALID_NAME;
            }
#endif
            if (p->n >= SHFL_MAX_DEPTH) {
                free(b);
                memset(p, 0, sizeof(*p));
                return SHFL_VERR_FILENAME_TOO_LONG;
            }
            p->comp[p->n++] = c;
        }
        i = j + 1;
    }
    return SHFL_VINF_SUCCESS;
}

static void shfl_path_free(ShflPath *p)
{
    free(p->buf);
    memset(p, 0, sizeof(*p));
}

/*
 * The relative path that leads from directory `par` to `tgt`, both root-relative,
 * '/'-separated, canonical (no ".", "..", empty or trailing-'/' components; "" is the
 * share root). This is what READLINK answers: the guest kernel resolves a relative link
 * target against the directory that holds the link, with its own ".." handling, and
 * since `par` is itself inside the share, the answer can never climb above the root.
 * Equal paths give ".". Returns 0, or SHFL_VERR_BUFFER_OVERFLOW.
 */
static int shfl_rel_path(const char *par, const char *tgt, char *out, size_t cap)
{
    size_t o = 0;
    bool first = true;

    /* skip the common leading components */
    for (;;) {
        const char *pe = strchr(par, '/'), *te = strchr(tgt, '/');
        size_t pl = pe ? (size_t)(pe - par) : strlen(par);
        size_t tl = te ? (size_t)(te - tgt) : strlen(tgt);
        if (pl == 0 || tl == 0 || pl != tl || memcmp(par, tgt, pl) != 0) {
            break;
        }
        par += pl + (pe ? 1 : 0);
        tgt += tl + (te ? 1 : 0);
    }
    /* par/tgt now point at the first differing component (or at the terminating NUL) */
    while (*par) {
        const char *pe = strchr(par, '/');
        if (o + (first ? 0 : 1) + 2 + 1 > cap) {
            return SHFL_VERR_BUFFER_OVERFLOW;
        }
        if (!first) {
            out[o++] = '/';
        }
        out[o++] = '.';
        out[o++] = '.';
        first = false;
        par = pe ? pe + 1 : par + strlen(par);
    }
    while (*tgt) {
        const char *te = strchr(tgt, '/');
        size_t tl = te ? (size_t)(te - tgt) : strlen(tgt);
        if (o + (first ? 0 : 1) + tl + 1 > cap) {
            return SHFL_VERR_BUFFER_OVERFLOW;
        }
        if (!first) {
            out[o++] = '/';
        }
        memcpy(out + o, tgt, tl);
        o += tl;
        first = false;
        tgt += tl + (te ? 1 : 0);
    }
    if (first) {
        if (cap < 2) {
            return SHFL_VERR_BUFFER_OVERFLOW;
        }
        out[o++] = '.';
    }
    out[o] = 0;
    return SHFL_VINF_SUCCESS;
}

static ShflObj *shfl_obj_new(void)
{
    ShflObj *o = calloc(1, sizeof(*o));
    if (o) {
#ifdef _WIN32
        o->h = INVALID_HANDLE_VALUE;
        o->dfirst = true;
#else
        o->fd = -1;
#endif
    }
    return o;
}

/* ========================================================================= */
#ifdef _WIN32
/* ========================================================================= */

/* not in every mingw header set */
#ifndef FILE_RENAME_FLAG_REPLACE_IF_EXISTS
#define FILE_RENAME_FLAG_REPLACE_IF_EXISTS 0x00000001
#define FILE_RENAME_FLAG_POSIX_SEMANTICS   0x00000002
#endif
#ifndef FILE_DISPOSITION_FLAG_DELETE
#define FILE_DISPOSITION_FLAG_DELETE                    0x00000001
#define FILE_DISPOSITION_FLAG_POSIX_SEMANTICS           0x00000002
#define FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE 0x00000010
#endif
#define SHFL_FileDispositionInfoEx ((FILE_INFO_BY_HANDLE_CLASS)21)
#define SHFL_FileRenameInfoEx      ((FILE_INFO_BY_HANDLE_CLASS)22)
typedef struct { DWORD Flags; } SHFL_FILE_DISPOSITION_INFO_EX;

#define SHFL_SHARE_ALL (FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)

static int shfl_err_win(DWORD e)
{
    switch (e) {
    case ERROR_FILE_NOT_FOUND:      return SHFL_VERR_FILE_NOT_FOUND;
    case ERROR_PATH_NOT_FOUND:
    case ERROR_BAD_NETPATH:
    case ERROR_BAD_NET_NAME:        return SHFL_VERR_PATH_NOT_FOUND;
    case ERROR_DIRECTORY:           return SHFL_VERR_NOT_A_DIRECTORY;
    case ERROR_ACCESS_DENIED:
    case ERROR_PRIVILEGE_NOT_HELD:  return SHFL_VERR_ACCESS_DENIED;
    case ERROR_SHARING_VIOLATION:
    case ERROR_LOCK_VIOLATION:      return SHFL_VERR_SHARING_VIOLATION;
    case ERROR_FILE_EXISTS:
    case ERROR_ALREADY_EXISTS:      return SHFL_VERR_ALREADY_EXISTS;
    case ERROR_DIR_NOT_EMPTY:       return SHFL_VERR_DIR_NOT_EMPTY;
    case ERROR_DISK_FULL:
    case ERROR_HANDLE_DISK_FULL:    return SHFL_VERR_DISK_FULL;
    case ERROR_FILENAME_EXCED_RANGE:
    case ERROR_BUFFER_OVERFLOW:     return SHFL_VERR_FILENAME_TOO_LONG;
    case ERROR_INVALID_NAME:
    case ERROR_BAD_PATHNAME:        return SHFL_VERR_INVALID_NAME;
    case ERROR_NOT_SAME_DEVICE:     return SHFL_VERR_NOT_SAME_DEVICE;
    case ERROR_TOO_MANY_OPEN_FILES: return SHFL_VERR_TOO_MANY_OPEN_FILES;
    case ERROR_WRITE_PROTECT:       return SHFL_VERR_WRITE_PROTECT;
    case ERROR_FILE_TOO_LARGE:      return SHFL_VERR_FILE_TOO_BIG;
    case ERROR_NOT_ENOUGH_MEMORY:
    case ERROR_OUTOFMEMORY:         return SHFL_VERR_NO_MEMORY;
    case ERROR_NOT_SUPPORTED:
    case ERROR_INVALID_FUNCTION:    return SHFL_VERR_NOT_SUPPORTED;
    case ERROR_INVALID_PARAMETER:
    case ERROR_NEGATIVE_SEEK:       return SHFL_VERR_INVALID_PARAMETER;
    case ERROR_NOT_READY:
    case ERROR_DEVICE_NOT_CONNECTED:
    case ERROR_DEV_NOT_EXIST:
    case ERROR_CRC:
    case ERROR_IO_DEVICE:           return SHFL_VERR_DEV_IO_ERROR;
    default:                        return SHFL_VERR_ACCESS_DENIED;
    }
}

static wchar_t *shfl_w_from_utf8(const char *s)
{
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s, -1, NULL, 0);
    wchar_t *w;
    if (n <= 0) {
        return NULL;
    }
    w = malloc((size_t)n * sizeof(wchar_t));
    if (w && MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s, -1, w, n) != n) {
        free(w);
        return NULL;
    }
    return w;
}

static char *shfl_utf8_from_w(const wchar_t *w, int wlen)
{
    int n = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, w, wlen, NULL, 0, NULL, NULL);
    char *s;
    if (n <= 0 && wlen != 0) {
        return NULL;
    }
    s = malloc((size_t)n + 1);
    if (!s) {
        return NULL;
    }
    if (wlen != 0 && WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, w, wlen, s, n,
                                         NULL, NULL) != n) {
        free(s);
        return NULL;
    }
    s[n] = 0;
    return s;
}

static wchar_t *shfl_wcat(const wchar_t *a, const wchar_t *sep, const wchar_t *b)
{
    size_t la = wcslen(a), ls = sep ? wcslen(sep) : 0, lb = b ? wcslen(b) : 0;
    wchar_t *r = malloc((la + ls + lb + 1) * sizeof(wchar_t));
    if (!r) {
        return NULL;
    }
    memcpy(r, a, la * sizeof(wchar_t));
    if (ls) {
        memcpy(r + la, sep, ls * sizeof(wchar_t));
    }
    if (lb) {
        memcpy(r + la + ls, b, lb * sizeof(wchar_t));
    }
    r[la + ls + lb] = 0;
    return r;
}

/* The configured share root as an absolute \\?\ path (trailing '\' only for X:\). */
static wchar_t *shfl_win_root_path(const char *root)
{
    wchar_t *w = shfl_w_from_utf8(root), *full, *r;
    DWORD n;
    size_t l;

    if (!w || !w[0]) {
        free(w);
        return NULL;
    }
    n = GetFullPathNameW(w, 0, NULL, NULL);
    if (n == 0) {
        free(w);
        return NULL;
    }
    full = malloc((n + 1) * sizeof(wchar_t));
    if (!full || GetFullPathNameW(w, n + 1, full, NULL) == 0) {
        free(w);
        free(full);
        return NULL;
    }
    free(w);
    if (!wcsncmp(full, L"\\\\?\\", 4)) {
        r = full;
    } else if (!wcsncmp(full, L"\\\\", 2)) {
        r = shfl_wcat(L"\\\\?\\UNC\\", NULL, full + 2);
        free(full);
    } else {
        r = shfl_wcat(L"\\\\?\\", NULL, full);
        free(full);
    }
    if (!r) {
        return NULL;
    }
    l = wcslen(r);
    while (l > 4 && r[l - 1] == L'\\' && !(l >= 2 && r[l - 2] == L':')) {
        r[--l] = 0;
    }
    return r;
}

static wchar_t *shfl_win_final(HANDLE h, DWORD vflags)
{
    DWORD n = GetFinalPathNameByHandleW(h, NULL, 0, FILE_NAME_NORMALIZED | vflags);
    wchar_t *buf;
    if (n == 0) {
        return NULL;
    }
    buf = malloc(((size_t)n + 1) * sizeof(wchar_t));
    if (!buf) {
        return NULL;
    }
    if (GetFinalPathNameByHandleW(h, buf, n + 1, FILE_NAME_NORMALIZED | vflags) == 0) {
        free(buf);
        return NULL;
    }
    return buf;
}

/* path lies at or below root (root without trailing '\'). Exact comparison: both
 * come from GetFinalPathNameByHandleW, which reports the names as stored, and a
 * case-insensitive match could accept a sibling in a case-sensitive directory. */
static bool shfl_win_under(const wchar_t *path, const wchar_t *root)
{
    size_t rl = wcslen(root), pl = wcslen(path);
    if (pl < rl || rl == 0) {
        return false;
    }
    if (wcsncmp(path, root, rl) != 0) {
        return false;
    }
    return pl == rl || path[rl] == L'\\';
}

static void shfl_strip_bs(wchar_t *p)
{
    size_t l = wcslen(p);
    while (l > 0 && p[l - 1] == L'\\') {
        p[--l] = 0;
    }
}

/* ---- NT relative opens (ntdll, resolved at run time) ----------------------------- */

typedef LONG SHFL_NTSTATUS;
typedef struct { USHORT Length, MaximumLength; PWSTR Buffer; } SHFL_USTR;
typedef struct {
    ULONG Length;
    HANDLE RootDirectory;
    SHFL_USTR *ObjectName;
    ULONG Attributes;
    PVOID SecurityDescriptor;
    PVOID SecurityQualityOfService;
} SHFL_OBJATTR;
typedef struct {
    union { SHFL_NTSTATUS Status; PVOID Pointer; } u;
    ULONG_PTR Information;
} SHFL_IOSB;
typedef SHFL_NTSTATUS (NTAPI *ShflNtCreateFileFn)(PHANDLE, ACCESS_MASK, SHFL_OBJATTR *,
                                                  SHFL_IOSB *, PLARGE_INTEGER, ULONG, ULONG,
                                                  ULONG, ULONG, PVOID, ULONG);
typedef ULONG (NTAPI *ShflNtStatusToDosFn)(SHFL_NTSTATUS);

#define SHFL_FILE_OPEN                 1
#define SHFL_FILE_CREATE               2
#define SHFL_FILE_DIRECTORY_FILE       0x00000001
#define SHFL_FILE_SYNCHRONOUS_IO_NONALERT 0x00000020
#define SHFL_FILE_NON_DIRECTORY_FILE   0x00000040
#define SHFL_FILE_OPEN_FOR_BACKUP_INTENT 0x00004000
#define SHFL_FILE_OPEN_REPARSE_POINT   0x00200000
#define SHFL_OBJ_CASE_INSENSITIVE      0x00000040
/* private opts bit: follow links in the name (READLINK's target check only; every other
 * open leaves the last component alone, FILE_OPEN_REPARSE_POINT) */
#define SHFL_NT_FOLLOW                 0x80000000u

/* The verified parent: no FILE_SHARE_DELETE, so nobody can rename or move it (and so
 * swap a junction in its place) while an operation runs relative to it. */
#define SHFL_SHARE_PARENT (FILE_SHARE_READ | FILE_SHARE_WRITE)
#define SHFL_PARENT_ACCESS (FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES | \
                            SYNCHRONIZE)

/*
 * Open `name` (one validated component; NULL or "" = `dir` itself) relative to the
 * directory handle `dir`, never through a path string: the object is looked up in the
 * directory the handle refers to, wherever that directory is now. The last component is
 * never followed (FILE_OPEN_REPARSE_POINT). opts adds FILE_DIRECTORY_FILE /
 * FILE_NON_DIRECTORY_FILE.
 */
static int shfl_nt_open(HANDLE dir, const wchar_t *name, ACCESS_MASK access, ULONG share,
                        ULONG disp, ULONG opts, HANDLE *out)
{
    static ShflNtCreateFileFn ntcreate;
    static ShflNtStatusToDosFn ntdos;
    SHFL_USTR us;
    SHFL_OBJATTR oa;
    SHFL_IOSB io;
    SHFL_NTSTATUS st;
    size_t l = name ? wcslen(name) : 0;
    ULONG rp = (opts & SHFL_NT_FOLLOW) ? 0 : SHFL_FILE_OPEN_REPARSE_POINT;

    opts &= ~(ULONG)SHFL_NT_FOLLOW;
    *out = INVALID_HANDLE_VALUE;
    if (!ntcreate) {
        HMODULE m = GetModuleHandleW(L"ntdll.dll");
        ntdos = m ? (ShflNtStatusToDosFn)(void *)GetProcAddress(m, "RtlNtStatusToDosError")
                  : NULL;
        ntcreate = m ? (ShflNtCreateFileFn)(void *)GetProcAddress(m, "NtCreateFile") : NULL;
        if (!ntcreate || !ntdos) {
            ntcreate = NULL;
            return SHFL_VERR_NOT_SUPPORTED;
        }
    }
    if (l > 32767) {
        return SHFL_VERR_FILENAME_TOO_LONG;
    }
    us.Length = us.MaximumLength = (USHORT)(l * sizeof(wchar_t));
    us.Buffer = (PWSTR)(name ? name : L"");
    memset(&oa, 0, sizeof(oa));
    oa.Length = sizeof(oa);
    oa.RootDirectory = dir;
    oa.ObjectName = &us;
    oa.Attributes = SHFL_OBJ_CASE_INSENSITIVE;
    memset(&io, 0, sizeof(io));
    st = ntcreate(out, access | SYNCHRONIZE, &oa, &io, NULL, FILE_ATTRIBUTE_NORMAL, share, disp,
                  opts | SHFL_FILE_SYNCHRONOUS_IO_NONALERT | SHFL_FILE_OPEN_FOR_BACKUP_INTENT |
                  rp, NULL, 0);
    if (st < 0) {
        *out = INVALID_HANDLE_VALUE;
        return shfl_err_win(ntdos(st));
    }
    return SHFL_VINF_SUCCESS;
}

typedef struct ShflWinTarget {
    HANDLE parent;          /* verified directory: the share root or the target's parent */
    wchar_t *name;          /* last component; NULL = the target is `parent` itself */
    wchar_t *rootcmp;       /* the root's final path, no trailing '\' */
    DWORD vflags;           /* VOLUME_NAME_DOS or _GUID (whichever the root has) */
} ShflWinTarget;

static void shfl_win_target_free(ShflWinTarget *t)
{
    if (t->parent && t->parent != INVALID_HANDLE_VALUE) {
        CloseHandle(t->parent);
    }
    free(t->name);
    free(t->rootcmp);
    memset(t, 0, sizeof(*t));
}

/* the object behind h still lies at or below the share root */
static bool shfl_win_handle_inside(const ShflWinTarget *t, HANDLE h)
{
    wchar_t *f = shfl_win_final(h, t->vflags);
    bool ok;
    if (!f) {
        return false;
    }
    shfl_strip_bs(f);
    ok = shfl_win_under(f, t->rootcmp);
    free(f);
    return ok;
}

/*
 * Resolve a validated path: open (and keep open) the directory that holds the target,
 * check with GetFinalPathNameByHandleW that it is under the root's final path, and hold
 * it without FILE_SHARE_DELETE. Every later step works relative to that handle
 * (shfl_nt_open), so renaming or swapping directories by path cannot redirect it.
 */
static int shfl_win_resolve(const char *root, const ShflPath *p, ShflWinTarget *t)
{
    wchar_t *root_w = NULL, *parent = NULL;
    HANDLE h;
    BY_HANDLE_FILE_INFORMATION bhi;
    int rc = SHFL_VINF_SUCCESS;

    memset(t, 0, sizeof(*t));
    t->parent = INVALID_HANDLE_VALUE;
    root_w = shfl_win_root_path(root);
    if (!root_w) {
        return SHFL_VERR_PATH_NOT_FOUND;
    }
    h = CreateFileW(root_w, SHFL_PARENT_ACCESS, SHFL_SHARE_PARENT, NULL, OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (h == INVALID_HANDLE_VALUE) {
        rc = shfl_err_win(GetLastError());
        if (rc == SHFL_VERR_FILE_NOT_FOUND) {
            rc = SHFL_VERR_PATH_NOT_FOUND;
        }
        goto out;
    }
    if (!GetFileInformationByHandle(h, &bhi) ||
        !(bhi.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) {
        CloseHandle(h);
        rc = SHFL_VERR_PATH_NOT_FOUND;
        goto out;
    }
    t->vflags = VOLUME_NAME_DOS;
    t->rootcmp = shfl_win_final(h, t->vflags);
    if (!t->rootcmp) {                 /* e.g. a volume without a drive letter */
        t->vflags = VOLUME_NAME_GUID;
        t->rootcmp = shfl_win_final(h, t->vflags);
    }
    if (!t->rootcmp) {
        CloseHandle(h);
        rc = SHFL_VERR_PATH_NOT_FOUND;
        goto out;
    }
    shfl_strip_bs(t->rootcmp);
    if (p->n <= 1) {
        t->parent = h;
    } else {
        CloseHandle(h);
        parent = shfl_wcat(root_w, NULL, NULL);
        for (int i = 0; parent && i < p->n - 1; i++) {
            wchar_t *c = shfl_w_from_utf8(p->comp[i]), *n2;
            if (!c) {
                rc = SHFL_VERR_INVALID_NAME;
                goto out;
            }
            n2 = shfl_wcat(parent, wcslen(parent) && parent[wcslen(parent) - 1] == L'\\'
                           ? NULL : L"\\", c);
            free(c);
            free(parent);
            parent = n2;
        }
        if (!parent) {
            rc = SHFL_VERR_NO_MEMORY;
            goto out;
        }
        h = CreateFileW(parent, SHFL_PARENT_ACCESS, SHFL_SHARE_PARENT, NULL, OPEN_EXISTING,
                        FILE_FLAG_BACKUP_SEMANTICS, NULL);
        if (h == INVALID_HANDLE_VALUE) {
            rc = shfl_err_win(GetLastError());
            if (rc == SHFL_VERR_FILE_NOT_FOUND || rc == SHFL_VERR_NOT_A_DIRECTORY) {
                rc = SHFL_VERR_PATH_NOT_FOUND;
            }
            goto out;
        }
        t->parent = h;
        if (!GetFileInformationByHandle(h, &bhi) ||
            !(bhi.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY)) {
            rc = SHFL_VERR_PATH_NOT_FOUND;
            goto out;
        }
        if (!shfl_win_handle_inside(t, h)) {
            /* a junction / symlink / mount point leads outside the share */
            rc = SHFL_VERR_ACCESS_DENIED;
            goto out;
        }
    }
    if (p->n >= 1) {
        t->name = shfl_w_from_utf8(p->comp[p->n - 1]);
        if (!t->name) {
            rc = SHFL_VERR_INVALID_NAME;
        }
    }
out:
    free(root_w);
    free(parent);
    if (rc) {
        shfl_win_target_free(t);
    }
    return rc;
}

/* Open the target itself relative to its verified parent and re-check where it is. */
static int shfl_win_open_target(const ShflWinTarget *t, ACCESS_MASK access, ULONG disp,
                                ULONG opts, HANDLE *out)
{
    int rc = shfl_nt_open(t->parent, t->name, access, SHFL_SHARE_ALL, disp, opts, out);
    if (rc) {
        return rc;
    }
    if (!shfl_win_handle_inside(t, *out)) {
        CloseHandle(*out);
        *out = INVALID_HANDLE_VALUE;
        return SHFL_VERR_ACCESS_DENIED;
    }
    return SHFL_VINF_SUCCESS;
}

static int64_t shfl_ft_ns(int64_t ft)
{
    return ft ? (ft - 116444736000000000LL) * 100 : 0;
}

static int64_t shfl_ns_ft(int64_t ns)
{
    return ns / 100 + 116444736000000000LL;
}

static bool shfl_tag_is_link(DWORD tag)
{
    return IsReparseTagNameSurrogate(tag);    /* symlinks, junctions, mount points */
}

static void shfl_win_fill(ShflInfo *i, DWORD attrs, DWORD tag, int64_t size, int64_t alloc,
                          int64_t ct, int64_t at, int64_t wt, int64_t cht, uint64_t id,
                          uint32_t nlink, uint32_t serial)
{
    memset(i, 0, sizeof(*i));
    i->size = size;
    i->alloc = alloc;
    i->btime = shfl_ft_ns(ct);
    i->atime = shfl_ft_ns(at);
    i->mtime = shfl_ft_ns(wt);
    i->ctime = shfl_ft_ns(cht ? cht : wt);
    if ((attrs & FILE_ATTRIBUTE_REPARSE_POINT) && shfl_tag_is_link(tag)) {
        i->mode = SHFL_RTFS_TYPE_SYMLINK | 0777;
    } else if (attrs & FILE_ATTRIBUTE_DIRECTORY) {
        i->mode = SHFL_RTFS_TYPE_DIRECTORY | 0777;
    } else {
        i->mode = SHFL_RTFS_TYPE_FILE | ((attrs & FILE_ATTRIBUTE_READONLY) ? 0555 : 0777);
    }
    i->mode |= (attrs & 0x7fffu) << SHFL_RTFS_DOS_SHIFT;
    i->nlink = nlink ? nlink : 1;
    i->inode = id;
    i->dev = serial;
}

static int shfl_win_stat_handle(HANDLE h, ShflInfo *info)
{
    BY_HANDLE_FILE_INFORMATION b;
    FILE_ATTRIBUTE_TAG_INFO tag = { 0 };
    FILE_BASIC_INFO basic;
    int64_t size, cht = 0;

    if (!GetFileInformationByHandle(h, &b)) {
        return shfl_err_win(GetLastError());
    }
    if (b.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) {
        GetFileInformationByHandleEx(h, FileAttributeTagInfo, &tag, sizeof(tag));
    }
    if (GetFileInformationByHandleEx(h, FileBasicInfo, &basic, sizeof(basic))) {
        cht = basic.ChangeTime.QuadPart;
    }
    size = ((int64_t)b.nFileSizeHigh << 32) | b.nFileSizeLow;
    shfl_win_fill(info, b.dwFileAttributes, tag.ReparseTag, size, (size + 4095) & ~4095LL,
                  ((int64_t)b.ftCreationTime.dwHighDateTime << 32) | b.ftCreationTime.dwLowDateTime,
                  ((int64_t)b.ftLastAccessTime.dwHighDateTime << 32) | b.ftLastAccessTime.dwLowDateTime,
                  ((int64_t)b.ftLastWriteTime.dwHighDateTime << 32) | b.ftLastWriteTime.dwLowDateTime,
                  cht, ((uint64_t)b.nFileIndexHigh << 32) | b.nFileIndexLow,
                  b.nNumberOfLinks, b.dwVolumeSerialNumber);
    return SHFL_VINF_SUCCESS;
}

static void shfl_host_close(ShflObj *o);

/* lstat-like: the object itself (never through a link), relative to the verified parent */
static int shfl_win_lstat(const ShflWinTarget *t, ShflInfo *info)
{
    HANDLE h;
    int rc;
    if (!t->name) {
        return shfl_win_stat_handle(t->parent, info);
    }
    rc = shfl_win_open_target(t, FILE_READ_ATTRIBUTES, SHFL_FILE_OPEN, 0, &h);
    if (rc) {
        return rc;
    }
    rc = shfl_win_stat_handle(h, info);
    CloseHandle(h);
    return rc;
}

static bool shfl_root_ok(const char *root)
{
    ShflPath p = { 0 };
    ShflWinTarget t;
    ShflInfo i;
    int rc = shfl_win_resolve(root, &p, &t);
    if (rc) {
        return false;
    }
    rc = shfl_win_lstat(&t, &i);
    shfl_win_target_free(&t);
    return rc == 0 && (i.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_DIRECTORY;
}

static int shfl_host_lookup(const char *root, const ShflPath *p, ShflInfo *info)
{
    ShflWinTarget t;
    int rc = shfl_win_resolve(root, p, &t);
    if (rc) {
        return rc;
    }
    rc = shfl_win_lstat(&t, info);
    shfl_win_target_free(&t);
    return rc;
}

/* final path f (already known to be under rootcmp) as a root-relative '/' UTF-8 path */
static char *shfl_win_rel_utf8(const wchar_t *f, const wchar_t *rootcmp)
{
    size_t rl = wcslen(rootcmp);
    const wchar_t *r = f + rl;
    wchar_t *tmp;
    char *u;
    size_t n;

    while (*r == L'\\') {
        r++;
    }
    tmp = _wcsdup(r);
    if (!tmp) {
        return NULL;
    }
    n = wcslen(tmp);
    while (n > 0 && tmp[n - 1] == L'\\') {
        tmp[--n] = 0;
    }
    for (size_t i = 0; i < n; i++) {
        if (tmp[i] == L'\\') {
            tmp[i] = L'/';
        }
    }
    u = shfl_utf8_from_w(tmp, (int)n);
    free(tmp);
    return u;
}

/*
 * SHFL_FN_READLINK. Host links are never followed by any other call: the guest asks
 * for the target here and resolves it itself, one hop (and one confined lookup) at a
 * time. A link is answered only if the object it finally leads to (every hop of a chain
 * followed, the open made relative to the verified parent) lies under the share root;
 * the answer is the relative path from the link's directory to that object, built from
 * the final path names of two opened handles, never from the link's own target text.
 * Links to the outside, dangling links and loops are refused.
 */
static int shfl_host_readlink(const char *root, const ShflPath *p, char *out, size_t cap)
{
    ShflWinTarget t;
    ShflInfo info;
    HANDLE lh = INVALID_HANDLE_VALUE, th = INVALID_HANDLE_VALUE;
    wchar_t *pf = NULL, *tf = NULL;
    char *pr = NULL, *tr = NULL;
    int rc;

    if (p->n < 1) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_win_resolve(root, p, &t);
    if (rc) {
        return rc;
    }
    rc = shfl_win_open_target(&t, FILE_READ_ATTRIBUTES, SHFL_FILE_OPEN, 0, &lh);
    if (!rc) {
        rc = shfl_win_stat_handle(lh, &info);
        CloseHandle(lh);
        if (!rc && (info.mode & SHFL_RTFS_TYPE_MASK) != SHFL_RTFS_TYPE_SYMLINK) {
            rc = SHFL_VERR_INVALID_PARAMETER;       /* not a link */
        }
    }
    if (rc) {
        goto out;
    }
    rc = shfl_nt_open(t.parent, t.name, FILE_READ_ATTRIBUTES, SHFL_SHARE_ALL, SHFL_FILE_OPEN,
                      SHFL_NT_FOLLOW, &th);
    if (rc) {
        if (rc == SHFL_VERR_FILE_NOT_FOUND || rc == SHFL_VERR_PATH_NOT_FOUND) {
            rc = SHFL_VERR_FILE_NOT_FOUND;          /* dangling */
        } else {
            rc = SHFL_VERR_ACCESS_DENIED;           /* loop, no access, ... */
        }
        goto out;
    }
    pf = shfl_win_final(t.parent, t.vflags);
    tf = shfl_win_final(th, t.vflags);
    if (!pf || !tf) {
        rc = SHFL_VERR_ACCESS_DENIED;
        goto out;
    }
    shfl_strip_bs(pf);
    shfl_strip_bs(tf);
    if (!shfl_win_under(pf, t.rootcmp) || !shfl_win_under(tf, t.rootcmp)) {
        rc = SHFL_VERR_ACCESS_DENIED;               /* leads outside the share */
        goto out;
    }
    pr = shfl_win_rel_utf8(pf, t.rootcmp);
    tr = shfl_win_rel_utf8(tf, t.rootcmp);
    if (!pr || !tr) {
        rc = SHFL_VERR_ACCESS_DENIED;
        goto out;
    }
    rc = shfl_rel_path(pr, tr, out, cap);
    if (!rc && _stricmp(out, p->comp[p->n - 1]) == 0) {
        /* the entry itself: it stopped being a link while we looked (or is a loop) */
        rc = SHFL_VERR_ACCESS_DENIED;
    }
out:
    free(pf);
    free(tf);
    free(pr);
    free(tr);
    if (th != INVALID_HANDLE_VALUE) {
        CloseHandle(th);
    }
    shfl_win_target_free(&t);
    return rc;
}

static int shfl_host_truncate(ShflObj *o, uint64_t size);

/*
 * SHFL_FN_CREATE without LOOKUP: open or create per CreateFlags. Returns an IPRT
 * status; "not found"/"exists" outcomes come back as *result with status 0.
 */
static int shfl_host_create(const char *root, bool ro, const ShflPath *p, uint32_t cf,
                            ShflObj **out, ShflInfo *info, uint32_t *result)
{
    ShflWinTarget t;
    ShflInfo cur;
    HANDLE h = INVALID_HANDLE_VALUE;
    int rc;
    bool exists, is_dir = false;
    uint32_t if_exists = cf & SHFL_CF_ACT_MASK_IF_EXISTS, if_new = cf & SHFL_CF_ACT_MASK_IF_NEW;
    bool wr = (cf & (SHFL_CF_ACCESS_WRITE | SHFL_CF_ACCESS_APPEND)) != 0;
    bool trunc = if_exists == SHFL_CF_ACT_REPLACE_IF_EXISTS ||
                 if_exists == SHFL_CF_ACT_OVERWRITE_IF_EXISTS;
    ACCESS_MASK access;

    *out = NULL;
    *result = SHFL_NO_RESULT;
    rc = shfl_win_resolve(root, p, &t);
    if (rc == SHFL_VERR_PATH_NOT_FOUND) {
        *result = SHFL_PATH_NOT_FOUND;
        return SHFL_VINF_SUCCESS;
    }
    if (rc) {
        return rc;
    }
    rc = shfl_win_lstat(&t, &cur);
    if (rc && rc != SHFL_VERR_FILE_NOT_FOUND) {
        if (rc == SHFL_VERR_PATH_NOT_FOUND) {
            *result = SHFL_PATH_NOT_FOUND;
            rc = SHFL_VINF_SUCCESS;
        }
        goto out;
    }
    exists = rc == 0;
    rc = SHFL_VINF_SUCCESS;

    /* VBox semantics: anything that may modify the share needs a writable share */
    if (ro && (trunc || if_new == SHFL_CF_ACT_CREATE_IF_NEW || wr ||
               (cf & SHFL_CF_ACCESS_ATTR_WRITE))) {
        rc = SHFL_VERR_WRITE_PROTECT;
        goto out;
    }

    if (exists) {
        uint32_t type = cur.mode & SHFL_RTFS_TYPE_MASK;
        if (type == SHFL_RTFS_TYPE_SYMLINK) {
            rc = SHFL_VERR_ACCESS_DENIED;          /* never open through a link */
            goto out;
        }
        is_dir = type == SHFL_RTFS_TYPE_DIRECTORY;
        if ((cf & SHFL_CF_DIRECTORY) && !is_dir) {
            rc = SHFL_VERR_NOT_A_DIRECTORY;
            goto out;
        }
        if (if_exists == SHFL_CF_ACT_FAIL_IF_EXISTS) {
            *info = cur;
            *result = SHFL_FILE_EXISTS;
            goto out;
        }
        if (is_dir) {
            access = FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES;
            if (cf & SHFL_CF_ACCESS_ATTR_WRITE) {
                access |= FILE_WRITE_ATTRIBUTES;
            }
        } else {
            access = FILE_READ_ATTRIBUTES;
            if ((cf & SHFL_CF_ACCESS_READ) || !wr) {
                access |= FILE_GENERIC_READ;
            }
            if (wr || trunc) {
                access |= FILE_GENERIC_WRITE;
            }
            if (cf & SHFL_CF_ACCESS_ATTR_WRITE) {
                access |= FILE_WRITE_ATTRIBUTES;
            }
        }
        rc = shfl_win_open_target(&t, access, SHFL_FILE_OPEN,
                                  is_dir ? SHFL_FILE_DIRECTORY_FILE : SHFL_FILE_NON_DIRECTORY_FILE,
                                  &h);
        if (rc) {
            goto out;
        }
        /* decide on the object actually opened (it may have changed since the lstat) */
        rc = shfl_win_stat_handle(h, &cur);
        if (rc || (cur.mode & SHFL_RTFS_TYPE_MASK) == SHFL_RTFS_TYPE_SYMLINK) {
            rc = rc ? rc : SHFL_VERR_ACCESS_DENIED;
            goto fail;
        }
        *result = SHFL_FILE_EXISTS;
    } else {
        if (if_new == SHFL_CF_ACT_FAIL_IF_NEW) {
            *result = SHFL_FILE_NOT_FOUND;
            goto out;
        }
        if (!t.name) {
            *result = SHFL_PATH_NOT_FOUND;
            goto out;
        }
        if (cf & SHFL_CF_DIRECTORY) {
            is_dir = true;
            access = FILE_LIST_DIRECTORY | FILE_TRAVERSE | FILE_READ_ATTRIBUTES |
                     FILE_WRITE_ATTRIBUTES;
            rc = shfl_nt_open(t.parent, t.name, access, SHFL_SHARE_ALL, SHFL_FILE_CREATE,
                              SHFL_FILE_DIRECTORY_FILE, &h);
        } else {
            access = FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES | FILE_GENERIC_WRITE;
            if ((cf & SHFL_CF_ACCESS_READ) || !wr) {
                access |= FILE_GENERIC_READ;
            }
            rc = shfl_nt_open(t.parent, t.name, access, SHFL_SHARE_ALL, SHFL_FILE_CREATE,
                              SHFL_FILE_NON_DIRECTORY_FILE, &h);
        }
        if (rc) {
            goto out;
        }
        if (!shfl_win_handle_inside(&t, h)) {
            /* cannot happen with the parent held; undo rather than leave it outside */
            FILE_DISPOSITION_INFO d = { TRUE };
            HANDLE hd;
            CloseHandle(h);
            h = INVALID_HANDLE_VALUE;
            if (shfl_nt_open(t.parent, t.name, DELETE, SHFL_SHARE_ALL, SHFL_FILE_OPEN, 0,
                             &hd) == 0) {
                SetFileInformationByHandle(hd, FileDispositionInfo, &d, sizeof(d));
                CloseHandle(hd);
            }
            rc = SHFL_VERR_ACCESS_DENIED;
            goto fail;
        }
        *result = SHFL_FILE_CREATED;
    }
    *out = shfl_obj_new();
    if (!*out) {
        rc = SHFL_VERR_NO_MEMORY;
        goto fail;
    }
    (*out)->h = h;
    (*out)->is_dir = is_dir;
    h = INVALID_HANDLE_VALUE;
    if (!is_dir && *result == SHFL_FILE_EXISTS && trunc) {
        rc = shfl_host_truncate(*out, 0);
        if (rc) {
            shfl_host_close(*out);
            *out = NULL;
            *result = SHFL_NO_RESULT;
            goto out;
        }
        *result = SHFL_FILE_REPLACED;
    }
    rc = shfl_win_stat_handle((*out)->h, info);
    if (rc) {
        shfl_host_close(*out);
        *out = NULL;
        *result = SHFL_NO_RESULT;
        goto out;
    }
    (*out)->can_write = !ro && !is_dir &&
                        (wr || *result == SHFL_FILE_CREATED || *result == SHFL_FILE_REPLACED);
    (*out)->append = (cf & SHFL_CF_ACCESS_APPEND) != 0;
    goto out;
fail:
    if (h != INVALID_HANDLE_VALUE) {
        CloseHandle(h);
    }
    *result = SHFL_NO_RESULT;
out:
    shfl_win_target_free(&t);
    return rc;
}

static void shfl_host_close(ShflObj *o)
{
    if (!o) {
        return;
    }
    if (o->h != INVALID_HANDLE_VALUE) {
        CloseHandle(o->h);
    }
    free(o->dbuf);
    free(o->name_utf8);
    free(o);
}

static int shfl_host_stat(ShflObj *o, ShflInfo *info)
{
    return shfl_win_stat_handle(o->h, info);
}

static int shfl_host_size(ShflObj *o, uint64_t *size)
{
    LARGE_INTEGER li;
    if (!GetFileSizeEx(o->h, &li)) {
        return shfl_err_win(GetLastError());
    }
    *size = (uint64_t)li.QuadPart;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_pread(ShflObj *o, uint64_t off, void *buf, uint32_t cb, uint32_t *got)
{
    uint32_t done = 0;
    *got = 0;
    while (done < cb) {
        OVERLAPPED ov;
        DWORD n = 0;
        uint64_t pos = off + done;
        memset(&ov, 0, sizeof(ov));
        ov.Offset = (DWORD)pos;
        ov.OffsetHigh = (DWORD)(pos >> 32);
        if (!ReadFile(o->h, (uint8_t *)buf + done, cb - done, &n, &ov)) {
            DWORD e = GetLastError();
            if (e == ERROR_HANDLE_EOF) {
                break;
            }
            if (done) {
                break;
            }
            return shfl_err_win(e);
        }
        if (n == 0) {
            break;
        }
        done += n;
    }
    *got = done;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_pwrite(ShflObj *o, uint64_t off, const void *buf, uint32_t cb,
                            uint32_t *put)
{
    uint32_t done = 0;
    *put = 0;
    while (done < cb) {
        OVERLAPPED ov;
        DWORD n = 0;
        uint64_t pos = off + done;
        memset(&ov, 0, sizeof(ov));
        ov.Offset = (DWORD)pos;
        ov.OffsetHigh = (DWORD)(pos >> 32);
        if (!WriteFile(o->h, (const uint8_t *)buf + done, cb - done, &n, &ov)) {
            if (done) {
                break;
            }
            return shfl_err_win(GetLastError());
        }
        if (n == 0) {
            break;
        }
        done += n;
    }
    *put = done;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_truncate(ShflObj *o, uint64_t size)
{
    FILE_END_OF_FILE_INFO eof;
    if (size > (uint64_t)INT64_MAX) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    eof.EndOfFile.QuadPart = (LONGLONG)size;
    if (!SetFileInformationByHandle(o->h, FileEndOfFileInfo, &eof, sizeof(eof))) {
        return shfl_err_win(GetLastError());
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_flush(ShflObj *o)
{
    if (o->can_write && !FlushFileBuffers(o->h)) {
        return shfl_err_win(GetLastError());
    }
    return SHFL_VINF_SUCCESS;
}

/* times in ns since 1970; 0 = leave unchanged */
static int shfl_host_set_times(ShflObj *o, int64_t atime, int64_t mtime)
{
    FILE_BASIC_INFO b;
    memset(&b, 0, sizeof(b));          /* 0 = do not change, attributes 0 = unchanged */
    if (atime) {
        b.LastAccessTime.QuadPart = shfl_ns_ft(atime);
    }
    if (mtime) {
        b.LastWriteTime.QuadPart = shfl_ns_ft(mtime);
    }
    if (!atime && !mtime) {
        return SHFL_VINF_SUCCESS;
    }
    if (!SetFileInformationByHandle(o->h, FileBasicInfo, &b, sizeof(b))) {
        return shfl_err_win(GetLastError());
    }
    return SHFL_VINF_SUCCESS;
}

/* Directory listing through the handle (GetFileInformationByHandleEx). */
static int shfl_host_dir_peek(ShflObj *o, bool restart, ShflDirEnt *e)
{
    if (!o->is_dir) {
        return SHFL_VERR_INVALID_HANDLE;
    }
    if (restart) {
        o->dfirst = true;
        o->dend = false;
        o->dlen = o->dpos = 0;
    }
    if (!o->dbuf) {
        o->dbuf = malloc(SHFL_DIRBUF);
        if (!o->dbuf) {
            return SHFL_VERR_NO_MEMORY;
        }
    }
    for (;;) {
        FILE_ID_BOTH_DIR_INFO *d;
        char *name;
        if (o->dpos >= o->dlen) {
            if (o->dend) {
                return SHFL_VERR_NO_MORE_FILES;
            }
            if (!o->dbuf) {
                o->dbuf = malloc(SHFL_DIRBUF);
                if (!o->dbuf) {
                    return SHFL_VERR_NO_MEMORY;
                }
            }
            if (!GetFileInformationByHandleEx(o->h, o->dfirst ? FileIdBothDirectoryRestartInfo
                                                             : FileIdBothDirectoryInfo,
                                              o->dbuf, SHFL_DIRBUF)) {
                DWORD err = GetLastError();
                o->dlen = o->dpos = 0;
                if (err == ERROR_NO_MORE_FILES) {
                    o->dend = true;
                    free(o->dbuf);           /* listing done: give the buffer back */
                    o->dbuf = NULL;
                    return SHFL_VERR_NO_MORE_FILES;
                }
                return shfl_err_win(err);
            }
            o->dfirst = false;
            o->dlen = SHFL_DIRBUF;
            o->dpos = 0;
        }
        d = (FILE_ID_BOTH_DIR_INFO *)(o->dbuf + o->dpos);
        if (!(d->FileNameLength == 2 && d->FileName[0] == L'.') &&
            !(d->FileNameLength == 4 && d->FileName[0] == L'.' && d->FileName[1] == L'.')) {
            name = shfl_utf8_from_w(d->FileName, (int)(d->FileNameLength / 2));
            if (name && strlen(name) <= SHFL_MAX_COMP_BYTES * 3) {
                free(o->name_utf8);
                o->name_utf8 = name;
                e->name = name;
                e->name_len = strlen(name);
                shfl_win_fill(&e->info, d->FileAttributes, d->EaSize /* reparse tag */,
                              d->EndOfFile.QuadPart, d->AllocationSize.QuadPart,
                              d->CreationTime.QuadPart, d->LastAccessTime.QuadPart,
                              d->LastWriteTime.QuadPart, d->ChangeTime.QuadPart,
                              (uint64_t)d->FileId.QuadPart, 1, 0);
                return SHFL_VINF_SUCCESS;
            }
            free(name);            /* not representable as UTF-8: skip */
        }
        if (d->NextEntryOffset == 0) {
            o->dpos = o->dlen;
        } else {
            o->dpos += d->NextEntryOffset;
        }
    }
}

static void shfl_host_dir_next(ShflObj *o)
{
    FILE_ID_BOTH_DIR_INFO *d;
    if (!o->dbuf || o->dpos >= o->dlen) {
        return;
    }
    d = (FILE_ID_BOTH_DIR_INFO *)(o->dbuf + o->dpos);
    if (d->NextEntryOffset == 0) {
        o->dpos = o->dlen;
    } else {
        o->dpos += d->NextEntryOffset;
    }
}

/* Open the target itself (not through a link) for deletion or rename, relative to its
 * verified parent. */
static int shfl_win_open_for_change(const ShflWinTarget *t, HANDLE *ph)
{
    int rc = shfl_win_open_target(t, DELETE | FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES,
                                  SHFL_FILE_OPEN, 0, ph);
    if (rc == SHFL_VERR_ACCESS_DENIED) {
        rc = shfl_win_open_target(t, DELETE | FILE_READ_ATTRIBUTES, SHFL_FILE_OPEN, 0, ph);
    }
    return rc;
}

static int shfl_host_remove(const char *root, bool ro, const ShflPath *p, uint32_t flags)
{
    ShflWinTarget t;
    ShflInfo cur;
    HANDLE h;
    int rc;
    uint32_t type;

    if (ro) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    if (p->n == 0) {
        return SHFL_VERR_ACCESS_DENIED;
    }
    rc = shfl_win_resolve(root, p, &t);
    if (rc) {
        return rc;
    }
    rc = shfl_win_open_for_change(&t, &h);
    if (rc) {
        goto out;
    }
    rc = shfl_win_stat_handle(h, &cur);        /* the object we will actually delete */
    if (rc) {
        goto close;
    }
    type = cur.mode & SHFL_RTFS_TYPE_MASK;
    if (type == SHFL_RTFS_TYPE_DIRECTORY && !(flags & SHFL_REMOVE_DIR)) {
        rc = SHFL_VERR_IS_A_DIRECTORY;
        goto close;
    }
    if (type == SHFL_RTFS_TYPE_FILE && !(flags & SHFL_REMOVE_FILE)) {
        rc = SHFL_VERR_NOT_A_DIRECTORY;
        goto close;
    }
    {
        SHFL_FILE_DISPOSITION_INFO_EX dx = {
            FILE_DISPOSITION_FLAG_DELETE | FILE_DISPOSITION_FLAG_POSIX_SEMANTICS |
            FILE_DISPOSITION_FLAG_IGNORE_READONLY_ATTRIBUTE };
        if (!SetFileInformationByHandle(h, SHFL_FileDispositionInfoEx, &dx, sizeof(dx))) {
            /* FAT/exFAT and older Windows: classic delete, read-only bit cleared first and
             * put back if the delete still fails */
            FILE_DISPOSITION_INFO d = { TRUE };
            FILE_BASIC_INFO b;
            bool cleared = false;
            if (cur.mode & SHFL_RTFS_DOS_READONLY) {
                DWORD keep = (cur.mode >> SHFL_RTFS_DOS_SHIFT) &
                             (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM |
                              FILE_ATTRIBUTE_ARCHIVE | FILE_ATTRIBUTE_NOT_CONTENT_INDEXED);
                memset(&b, 0, sizeof(b));            /* zero times = unchanged */
                b.FileAttributes = keep ? keep : FILE_ATTRIBUTE_NORMAL;
                cleared = SetFileInformationByHandle(h, FileBasicInfo, &b, sizeof(b));
            }
            if (!SetFileInformationByHandle(h, FileDispositionInfo, &d, sizeof(d))) {
                rc = shfl_err_win(GetLastError());
                if (cleared) {
                    memset(&b, 0, sizeof(b));
                    b.FileAttributes = ((cur.mode >> SHFL_RTFS_DOS_SHIFT) & 0x7fff) &
                                       ~FILE_ATTRIBUTE_DIRECTORY;
                    if (!b.FileAttributes) {
                        b.FileAttributes = FILE_ATTRIBUTE_NORMAL;
                    }
                    SetFileInformationByHandle(h, FileBasicInfo, &b, sizeof(b));
                }
            }
        }
    }
close:
    CloseHandle(h);
out:
    shfl_win_target_free(&t);
    return rc;
}

static int shfl_host_rename(const char *root, bool ro, const ShflPath *src,
                            const ShflPath *dst, uint32_t flags)
{
    ShflWinTarget s, d;
    ShflInfo cur, dcur;
    HANDLE h = INVALID_HANDLE_VALUE;
    int rc;
    size_t dl, sz;
    uint8_t *ri = NULL;
    bool replace = (flags & SHFL_RENAME_REPLACE_IF_EXISTS) != 0;

    if (ro) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    if (src->n == 0 || dst->n == 0) {
        return SHFL_VERR_ACCESS_DENIED;
    }
    rc = shfl_win_resolve(root, src, &s);
    if (rc) {
        return rc;
    }
    rc = shfl_win_resolve(root, dst, &d);
    if (rc) {
        shfl_win_target_free(&s);
        return rc;
    }
    rc = shfl_win_open_for_change(&s, &h);
    if (rc) {
        goto out;
    }
    rc = shfl_win_stat_handle(h, &cur);
    if (rc) {
        goto out;
    }
    if (!replace && shfl_win_lstat(&d, &dcur) == 0 &&
        !(dcur.inode == cur.inode && dcur.dev == cur.dev)) {   /* case-only rename is fine */
        rc = SHFL_VERR_ALREADY_EXISTS;
        goto out;
    }
    /* FILE_RENAME_INFO: union{BOOLEAN ReplaceIfExists; DWORD Flags}, HANDLE RootDirectory,
     * DWORD FileNameLength, WCHAR FileName[]: the new name is relative to the verified
     * destination parent, never a path string */
    dl = wcslen(d.name) * sizeof(wchar_t);
    sz = sizeof(FILE_RENAME_INFO) + dl + sizeof(wchar_t);
    ri = calloc(1, sz);
    if (!ri) {
        rc = SHFL_VERR_NO_MEMORY;
        goto out;
    }
    {
        FILE_RENAME_INFO *r = (FILE_RENAME_INFO *)ri;
        DWORD *pflags = (DWORD *)ri;              /* the Ex variant's Flags overlay */
        r->RootDirectory = d.parent;
        r->FileNameLength = (DWORD)dl;
        memcpy(r->FileName, d.name, dl);
        /* NtSetInformationFile: the Win32 wrapper rejects a RootDirectory-relative name */
        typedef SHFL_NTSTATUS (NTAPI *SetInfoFn)(HANDLE, SHFL_IOSB *, PVOID, ULONG, int);
        typedef ULONG (NTAPI *ToDosFn)(SHFL_NTSTATUS);
        HMODULE m = GetModuleHandleW(L"ntdll.dll");
        SetInfoFn setinfo = m ? (SetInfoFn)(void *)GetProcAddress(m, "NtSetInformationFile")
                              : NULL;
        ToDosFn todos = m ? (ToDosFn)(void *)GetProcAddress(m, "RtlNtStatusToDosError") : NULL;
        SHFL_IOSB io;
        SHFL_NTSTATUS st;
        if (!setinfo || !todos) {
            rc = SHFL_VERR_NOT_SUPPORTED;
            goto out;
        }
        *pflags = FILE_RENAME_FLAG_POSIX_SEMANTICS |
                  (replace ? FILE_RENAME_FLAG_REPLACE_IF_EXISTS : 0);
        st = setinfo(h, &io, ri, (ULONG)sz, 65 /* FileRenameInformationEx */);
        if (st < 0) {
            *pflags = 0;
            r->ReplaceIfExists = replace ? TRUE : FALSE;
            st = setinfo(h, &io, ri, (ULONG)sz, 10 /* FileRenameInformation */);
            if (st < 0) {
                rc = shfl_err_win(todos(st));
            }
        }
    }
out:
    if (h != INVALID_HANDLE_VALUE) {
        CloseHandle(h);
    }
    free(ri);
    shfl_win_target_free(&s);
    shfl_win_target_free(&d);
    return rc;
}

static int shfl_host_volinfo(const char *root, bool ro, ShflVolInfo *v)
{
    wchar_t *rp = shfl_win_root_path(root), *dirp;
    ULARGE_INTEGER avail, total, freeb;
    HANDLE h;
    BY_HANDLE_FILE_INFORMATION b;

    memset(v, 0, sizeof(*v));
    if (!rp) {
        return SHFL_VERR_PATH_NOT_FOUND;
    }
    dirp = shfl_wcat(rp, rp[wcslen(rp) - 1] == L'\\' ? NULL : L"\\", NULL);
    free(rp);
    if (!dirp) {
        return SHFL_VERR_NO_MEMORY;
    }
    if (!GetDiskFreeSpaceExW(dirp, &avail, &total, &freeb)) {
        int rc = shfl_err_win(GetLastError());
        free(dirp);
        return rc;
    }
    v->total = (int64_t)total.QuadPart;
    v->avail = (int64_t)avail.QuadPart;
    v->alloc_unit = 4096;
    v->sector = 512;
    v->max_comp = 255;
    h = CreateFileW(dirp, FILE_READ_ATTRIBUTES, SHFL_SHARE_ALL, NULL, OPEN_EXISTING,
                    FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (h != INVALID_HANDLE_VALUE) {
        if (GetFileInformationByHandle(h, &b)) {
            v->serial = b.dwVolumeSerialNumber;
        }
        CloseHandle(h);
    }
    free(dirp);
    (void)ro;
    return SHFL_VINF_SUCCESS;
}

/* ========================================================================= */
#else   /* POSIX (Linux) */
/* ========================================================================= */

#ifndef O_PATH
# define O_PATH O_RDONLY
#endif
#ifndef O_CLOEXEC
# define O_CLOEXEC 0
#endif

static int shfl_err_errno(int e)
{
    switch (e) {
    case ENOENT:       return SHFL_VERR_FILE_NOT_FOUND;
    case ENOTDIR:      return SHFL_VERR_NOT_A_DIRECTORY;
    case EISDIR:       return SHFL_VERR_IS_A_DIRECTORY;
    case EACCES:
    case EPERM:
    case ELOOP:        return SHFL_VERR_ACCESS_DENIED;
    case EEXIST:       return SHFL_VERR_ALREADY_EXISTS;
    case ENOTEMPTY:    return SHFL_VERR_DIR_NOT_EMPTY;
    case ENOSPC:
#ifdef EDQUOT
    case EDQUOT:
#endif
                       return SHFL_VERR_DISK_FULL;
    case ENAMETOOLONG: return SHFL_VERR_FILENAME_TOO_LONG;
    case EXDEV:        return SHFL_VERR_NOT_SAME_DEVICE;
    case EMFILE:
    case ENFILE:       return SHFL_VERR_TOO_MANY_OPEN_FILES;
    case EROFS:        return SHFL_VERR_WRITE_PROTECT;
    case EFBIG:        return SHFL_VERR_FILE_TOO_BIG;
    case ENOMEM:       return SHFL_VERR_NO_MEMORY;
    case EBADF:        return SHFL_VERR_INVALID_HANDLE;
    case EINVAL:       return SHFL_VERR_INVALID_PARAMETER;
    case ENOSYS:
    case EOPNOTSUPP:   return SHFL_VERR_NOT_SUPPORTED;
    case EIO:
    case ENXIO:
    case ENODEV:       return SHFL_VERR_DEV_IO_ERROR;
    case EBUSY:
    case ETXTBSY:      return SHFL_VERR_SHARING_VIOLATION;
    default:           return SHFL_VERR_ACCESS_DENIED;
    }
}

static int64_t shfl_ts(const struct timespec *t)
{
    return (int64_t)t->tv_sec * 1000000000LL + t->tv_nsec;
}

static void shfl_lx_fill(ShflInfo *i, const struct stat *st)
{
    memset(i, 0, sizeof(*i));
    i->size = st->st_size;
    i->alloc = (int64_t)st->st_blocks * 512;
    i->atime = shfl_ts(&st->st_atim);
    i->mtime = shfl_ts(&st->st_mtim);
    i->ctime = shfl_ts(&st->st_ctim);
    i->btime = i->ctime;
    /* S_IF* and RTFS_TYPE_* use the same octal values */
    i->mode = ((uint32_t)st->st_mode & (SHFL_RTFS_TYPE_MASK | 07777));
    if (S_ISDIR(st->st_mode)) {
        i->mode |= SHFL_RTFS_DOS_DIRECTORY;
    }
    i->nlink = (uint32_t)st->st_nlink;
    i->inode = (uint64_t)st->st_ino;
    i->dev = (uint32_t)st->st_dev;
}

/*
 * Open the parent directory of the target, component by component from the root,
 * refusing any symlink on the way (O_NOFOLLOW). Returns an O_PATH fd; for the root
 * itself (n == 0) the root's fd. *last = the last component, or NULL for the root.
 */
static int shfl_lx_parent(const char *root, const ShflPath *p, int *pfd, const char **last)
{
    int fd = open(root, O_PATH | O_DIRECTORY | O_CLOEXEC);
    struct stat st;

    *pfd = -1;
    *last = NULL;
    if (fd < 0) {
        return SHFL_VERR_PATH_NOT_FOUND;
    }
    for (int i = 0; i < p->n - 1; i++) {
        int nfd = openat(fd, p->comp[i], O_PATH | O_NOFOLLOW | O_CLOEXEC);
        int e = errno;
        close(fd);
        if (nfd < 0) {
            return (e == ENOENT || e == ENOTDIR) ? SHFL_VERR_PATH_NOT_FOUND : shfl_err_errno(e);
        }
        if (fstat(nfd, &st) != 0) {
            e = errno;
            close(nfd);
            return shfl_err_errno(e);
        }
        if (S_ISLNK(st.st_mode)) {           /* a symlink in the middle: refused */
            close(nfd);
            return SHFL_VERR_ACCESS_DENIED;
        }
        if (!S_ISDIR(st.st_mode)) {
            close(nfd);
            return SHFL_VERR_PATH_NOT_FOUND;
        }
        fd = nfd;
    }
    *pfd = fd;
    *last = p->n ? p->comp[p->n - 1] : NULL;
    return SHFL_VINF_SUCCESS;
}

static int shfl_lx_lstat(int dfd, const char *name, struct stat *st)
{
    int r = name ? fstatat(dfd, name, st, AT_SYMLINK_NOFOLLOW) : fstat(dfd, st);
    return r == 0 ? SHFL_VINF_SUCCESS : shfl_err_errno(errno);
}

static bool shfl_root_ok(const char *root)
{
    struct stat st;
    return root && root[0] && stat(root, &st) == 0 && S_ISDIR(st.st_mode);
}

static int shfl_host_lookup(const char *root, const ShflPath *p, ShflInfo *info)
{
    int dfd, rc;
    const char *last;
    struct stat st;

    rc = shfl_lx_parent(root, p, &dfd, &last);
    if (rc) {
        return rc;
    }
    rc = shfl_lx_lstat(dfd, last, &st);
    close(dfd);
    if (!rc) {
        shfl_lx_fill(info, &st);
    }
    return rc;
}

/* the kernel's canonical path of an open (O_PATH) fd; fails for unlinked objects */
static bool shfl_lx_fdpath(int fd, char *buf, size_t cap)
{
    char l[48];
    ssize_t n;
    static const char gone[] = " (deleted)";

    snprintf(l, sizeof(l), "/proc/self/fd/%d", fd);
    n = readlink(l, buf, cap - 1);
    if (n <= 0 || (size_t)n >= cap - 1 || buf[0] != '/') {
        return false;
    }
    buf[n] = 0;
    if ((size_t)n > sizeof(gone) - 1 && !strcmp(buf + n - (sizeof(gone) - 1), gone)) {
        return false;
    }
    return true;
}

/* path under rootreal (canonical absolute paths): the root-relative remainder, else NULL */
static const char *shfl_lx_under(const char *path, const char *rootreal)
{
    size_t rl = strlen(rootreal), pl = strlen(path);

    while (rl > 1 && rootreal[rl - 1] == '/') {
        rl--;
    }
    if (rl == 1 && rootreal[0] == '/') {     /* the share is the whole file system */
        return path[0] == '/' ? path + 1 : NULL;
    }
    if (pl < rl || strncmp(path, rootreal, rl) != 0) {
        return NULL;
    }
    if (path[rl] == 0) {
        return path + rl;
    }
    return path[rl] == '/' ? path + rl + 1 : NULL;
}

/*
 * SHFL_FN_READLINK (see the Windows version for the model): the guest gets a path
 * relative to the link's directory, and only when the object the link finally leads to
 * (chains followed, ".." and absolute targets as the kernel resolves them) is under the
 * share root's real path. The link is opened relative to the walked parent fd, so a
 * concurrent rename above it cannot redirect the question; the answer is built from the
 * kernel's own path names of two O_PATH fds. No other call ever follows a link.
 */
static int shfl_host_readlink(const char *root, const ShflPath *p, char *out, size_t cap)
{
    char rootreal[PATH_MAX + 1], parreal[PATH_MAX + 1], tgtreal[PATH_MAX + 1];
    const char *last, *pr, *tr;
    struct stat st;
    int dfd = -1, rfd = -1, tfd = -1, rc;

    if (p->n < 1) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_lx_parent(root, p, &dfd, &last);
    if (rc) {
        return rc;
    }
    rc = shfl_lx_lstat(dfd, last, &st);
    if (rc) {
        goto out;
    }
    if (!S_ISLNK(st.st_mode)) {
        rc = SHFL_VERR_INVALID_PARAMETER;
        goto out;
    }
    /* link followed: an O_PATH open has no side effects on the target */
    tfd = openat(dfd, last, O_PATH | O_CLOEXEC);
    if (tfd < 0) {
        rc = (errno == ENOENT || errno == ENOTDIR) ? SHFL_VERR_FILE_NOT_FOUND
                                                    : SHFL_VERR_ACCESS_DENIED;
        goto out;
    }
    {   /* still the same link? (a link being unlinked can resolve to nonsense meanwhile) */
        struct stat st2;
        if (fstatat(dfd, last, &st2, AT_SYMLINK_NOFOLLOW) != 0 || !S_ISLNK(st2.st_mode) ||
            st2.st_ino != st.st_ino || st2.st_dev != st.st_dev) {
            rc = SHFL_VERR_ACCESS_DENIED;
            goto out;
        }
    }
    rfd = open(root, O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (rfd < 0 || !shfl_lx_fdpath(rfd, rootreal, sizeof(rootreal)) ||
        !shfl_lx_fdpath(dfd, parreal, sizeof(parreal)) ||
        !shfl_lx_fdpath(tfd, tgtreal, sizeof(tgtreal))) {
        rc = SHFL_VERR_ACCESS_DENIED;
        goto out;
    }
    pr = shfl_lx_under(parreal, rootreal);
    tr = shfl_lx_under(tgtreal, rootreal);
    if (!pr || !tr) {
        rc = SHFL_VERR_ACCESS_DENIED;            /* leads outside the share */
        goto out;
    }
    if (!shfl_utf8_valid((const unsigned char *)tr, strlen(tr), &(size_t){ 0 }) ||
        !shfl_utf8_valid((const unsigned char *)pr, strlen(pr), &(size_t){ 0 })) {
        rc = SHFL_VERR_ACCESS_DENIED;
        goto out;
    }
    rc = shfl_rel_path(pr, tr, out, cap);
    if (!rc && !strcmp(out, last)) {
        /* the entry itself: it stopped being a link while we looked (or is a loop) */
        rc = SHFL_VERR_ACCESS_DENIED;
    }
out:
    if (dfd >= 0) {
        close(dfd);
    }
    if (rfd >= 0) {
        close(rfd);
    }
    if (tfd >= 0) {
        close(tfd);
    }
    return rc;
}

static int shfl_host_truncate(ShflObj *o, uint64_t size);

static int shfl_host_create(const char *root, bool ro, const ShflPath *p, uint32_t cf,
                            ShflObj **out, ShflInfo *info, uint32_t *result)
{
    int dfd, rc, fd = -1, flags;
    const char *last;
    struct stat st;
    bool exists, is_dir = false;
    uint32_t if_exists = cf & SHFL_CF_ACT_MASK_IF_EXISTS, if_new = cf & SHFL_CF_ACT_MASK_IF_NEW;
    bool wr = (cf & (SHFL_CF_ACCESS_WRITE | SHFL_CF_ACCESS_APPEND)) != 0;
    bool rd = (cf & SHFL_CF_ACCESS_READ) || !wr;

    *out = NULL;
    *result = SHFL_NO_RESULT;
    rc = shfl_lx_parent(root, p, &dfd, &last);
    if (rc == SHFL_VERR_PATH_NOT_FOUND) {
        *result = SHFL_PATH_NOT_FOUND;
        return SHFL_VINF_SUCCESS;
    }
    if (rc) {
        return rc;
    }
    rc = shfl_lx_lstat(dfd, last, &st);
    if (rc && rc != SHFL_VERR_FILE_NOT_FOUND) {
        goto out;
    }
    exists = rc == 0;
    rc = SHFL_VINF_SUCCESS;

    if (ro && (if_exists == SHFL_CF_ACT_REPLACE_IF_EXISTS ||
               if_exists == SHFL_CF_ACT_OVERWRITE_IF_EXISTS ||
               if_new == SHFL_CF_ACT_CREATE_IF_NEW || wr ||
               (cf & SHFL_CF_ACCESS_ATTR_WRITE))) {
        rc = SHFL_VERR_WRITE_PROTECT;
        goto out;
    }
    if (exists) {
        if (S_ISLNK(st.st_mode)) {
            rc = SHFL_VERR_ACCESS_DENIED;
            goto out;
        }
        if (!S_ISDIR(st.st_mode) && !S_ISREG(st.st_mode)) {
            rc = SHFL_VERR_ACCESS_DENIED;          /* fifos/devices/sockets: never opened */
            goto out;
        }
        is_dir = S_ISDIR(st.st_mode);
        if ((cf & SHFL_CF_DIRECTORY) && !is_dir) {
            rc = SHFL_VERR_NOT_A_DIRECTORY;
            goto out;
        }
        if (if_exists == SHFL_CF_ACT_FAIL_IF_EXISTS) {
            shfl_lx_fill(info, &st);
            *result = SHFL_FILE_EXISTS;
            goto out;
        }
        if (is_dir) {
            flags = O_RDONLY | O_DIRECTORY;
        } else if (wr || if_exists == SHFL_CF_ACT_REPLACE_IF_EXISTS ||
                   if_exists == SHFL_CF_ACT_OVERWRITE_IF_EXISTS) {
            flags = rd ? O_RDWR : O_WRONLY;
        } else {
            flags = O_RDONLY;
        }
        flags |= O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK;
        fd = last ? openat(dfd, last, flags) : openat(dfd, ".", flags);
        if (fd < 0) {
            rc = shfl_err_errno(errno);
            goto out;
        }
        *result = SHFL_FILE_EXISTS;
    } else {
        if (if_new == SHFL_CF_ACT_FAIL_IF_NEW) {
            *result = SHFL_FILE_NOT_FOUND;
            goto out;
        }
        if (!last) {
            *result = SHFL_PATH_NOT_FOUND;
            goto out;
        }
        if (cf & SHFL_CF_DIRECTORY) {
            if (mkdirat(dfd, last, 0777) != 0) {
                rc = shfl_err_errno(errno);
                goto out;
            }
            fd = openat(dfd, last, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
            is_dir = true;
        } else {
            flags = (rd ? O_RDWR : O_WRONLY) | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC;
            fd = openat(dfd, last, flags, 0666);
        }
        if (fd < 0) {
            rc = shfl_err_errno(errno);
            goto out;
        }
        *result = SHFL_FILE_CREATED;
    }
    /* clear O_NONBLOCK again (it only guarded against odd files during the open) */
    {
        int fl = fcntl(fd, F_GETFL);
        if (fl >= 0) {
            fcntl(fd, F_SETFL, fl & ~O_NONBLOCK);
        }
    }
    if (fstat(fd, &st) != 0 || !(S_ISDIR(st.st_mode) || S_ISREG(st.st_mode))) {
        rc = SHFL_VERR_ACCESS_DENIED;
        close(fd);
        *result = SHFL_NO_RESULT;
        goto out;
    }
    *out = shfl_obj_new();
    if (!*out) {
        close(fd);
        rc = SHFL_VERR_NO_MEMORY;
        *result = SHFL_NO_RESULT;
        goto out;
    }
    (*out)->fd = fd;
    (*out)->is_dir = S_ISDIR(st.st_mode);
    (*out)->append = (cf & SHFL_CF_ACCESS_APPEND) != 0;
    (*out)->can_write = !ro && !(*out)->is_dir &&
                        (wr || *result == SHFL_FILE_CREATED ||
                         if_exists == SHFL_CF_ACT_REPLACE_IF_EXISTS ||
                         if_exists == SHFL_CF_ACT_OVERWRITE_IF_EXISTS);
    if (*result == SHFL_FILE_EXISTS && !(*out)->is_dir &&
        (if_exists == SHFL_CF_ACT_REPLACE_IF_EXISTS ||
         if_exists == SHFL_CF_ACT_OVERWRITE_IF_EXISTS)) {
        rc = shfl_host_truncate(*out, 0);
        if (rc) {
            close(fd);
            free(*out);
            *out = NULL;
            *result = SHFL_NO_RESULT;
            goto out;
        }
        fstat(fd, &st);
        *result = SHFL_FILE_REPLACED;
    }
    shfl_lx_fill(info, &st);
out:
    close(dfd);
    return rc;
}

static void shfl_host_close(ShflObj *o)
{
    if (!o) {
        return;
    }
    if (o->dir) {
        closedir(o->dir);
    }
    if (o->fd >= 0) {
        close(o->fd);
    }
    free(o->name_utf8);
    free(o);
}

static int shfl_host_stat(ShflObj *o, ShflInfo *info)
{
    struct stat st;
    if (fstat(o->fd, &st) != 0) {
        return shfl_err_errno(errno);
    }
    shfl_lx_fill(info, &st);
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_size(ShflObj *o, uint64_t *size)
{
    struct stat st;
    if (fstat(o->fd, &st) != 0) {
        return shfl_err_errno(errno);
    }
    *size = (uint64_t)st.st_size;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_pread(ShflObj *o, uint64_t off, void *buf, uint32_t cb, uint32_t *got)
{
    uint32_t done = 0;
    *got = 0;
    while (done < cb) {
        ssize_t n = pread(o->fd, (uint8_t *)buf + done, cb - done, (off_t)(off + done));
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (done) {
                break;
            }
            return shfl_err_errno(errno);
        }
        if (n == 0) {
            break;
        }
        done += (uint32_t)n;
    }
    *got = done;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_pwrite(ShflObj *o, uint64_t off, const void *buf, uint32_t cb,
                            uint32_t *put)
{
    uint32_t done = 0;
    *put = 0;
    while (done < cb) {
        ssize_t n = pwrite(o->fd, (const uint8_t *)buf + done, cb - done, (off_t)(off + done));
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (done) {
                break;
            }
            return shfl_err_errno(errno);
        }
        if (n == 0) {
            break;
        }
        done += (uint32_t)n;
    }
    *put = done;
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_truncate(ShflObj *o, uint64_t size)
{
    if (size > (uint64_t)INT64_MAX) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (ftruncate(o->fd, (off_t)size) != 0) {
        return shfl_err_errno(errno);
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_flush(ShflObj *o)
{
    if (o->can_write && fsync(o->fd) != 0) {
        return shfl_err_errno(errno);
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_set_times(ShflObj *o, int64_t atime, int64_t mtime)
{
    struct timespec ts[2];
    if (!atime && !mtime) {
        return SHFL_VINF_SUCCESS;
    }
    ts[0].tv_sec = atime / 1000000000LL;
    ts[0].tv_nsec = atime % 1000000000LL;
    ts[1].tv_sec = mtime / 1000000000LL;
    ts[1].tv_nsec = mtime % 1000000000LL;
    if (ts[0].tv_nsec < 0 || ts[1].tv_nsec < 0) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (!atime) {
        ts[0].tv_nsec = UTIME_OMIT;
    }
    if (!mtime) {
        ts[1].tv_nsec = UTIME_OMIT;
    }
    if (futimens(o->fd, ts) != 0) {
        return shfl_err_errno(errno);
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_host_dir_peek(ShflObj *o, bool restart, ShflDirEnt *e)
{
    if (!o->is_dir) {
        return SHFL_VERR_INVALID_HANDLE;
    }
    if (o->dend && !restart) {
        return SHFL_VERR_NO_MORE_FILES;       /* the DIR was already released */
    }
    if (!o->dir) {
        int fd2 = fcntl(o->fd, F_DUPFD_CLOEXEC, 0);
        if (fd2 < 0) {
            return shfl_err_errno(errno);
        }
        o->dir = fdopendir(fd2);
        if (!o->dir) {
            int e2 = errno;
            close(fd2);
            return shfl_err_errno(e2);
        }
    }
    if (restart) {
        rewinddir(o->dir);
        o->pend_valid = false;
        o->dend = false;
    }
    if (o->dend) {
        return SHFL_VERR_NO_MORE_FILES;
    }
    if (o->pend_valid) {
        e->name = o->name_utf8;
        e->name_len = strlen(o->name_utf8);
        e->info = o->pend_info;
        return SHFL_VINF_SUCCESS;
    }
    for (;;) {
        struct dirent *d;
        struct stat st;
        size_t len;
        if (o->dend) {
            return SHFL_VERR_NO_MORE_FILES;
        }
        errno = 0;
        d = readdir(o->dir);
        if (!d) {
            if (errno) {
                return shfl_err_errno(errno);
            }
            o->dend = true;
            closedir(o->dir);           /* listing done: release the fd and the buffer */
            o->dir = NULL;
            return SHFL_VERR_NO_MORE_FILES;
        }
        if (!strcmp(d->d_name, ".") || !strcmp(d->d_name, "..")) {
            continue;
        }
        len = strlen(d->d_name);
        if (len > SHFL_MAX_COMP_BYTES ||
            !shfl_utf8_valid((const unsigned char *)d->d_name, len, NULL)) {
            continue;                 /* not reachable through a valid guest path */
        }
        if (fstatat(dirfd(o->dir), d->d_name, &st, AT_SYMLINK_NOFOLLOW) != 0) {
            continue;                 /* vanished meanwhile */
        }
        free(o->name_utf8);
        o->name_utf8 = strdup(d->d_name);
        if (!o->name_utf8) {
            return SHFL_VERR_NO_MEMORY;
        }
        shfl_lx_fill(&o->pend_info, &st);
        o->pend_valid = true;
        e->name = o->name_utf8;
        e->name_len = len;
        e->info = o->pend_info;
        return SHFL_VINF_SUCCESS;
    }
}

static void shfl_host_dir_next(ShflObj *o)
{
    o->pend_valid = false;
}

static int shfl_host_remove(const char *root, bool ro, const ShflPath *p, uint32_t flags)
{
    int dfd, rc;
    const char *last;
    struct stat st;

    if (ro) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    if (p->n == 0) {
        return SHFL_VERR_ACCESS_DENIED;
    }
    rc = shfl_lx_parent(root, p, &dfd, &last);
    if (rc) {
        return rc;
    }
    rc = shfl_lx_lstat(dfd, last, &st);
    if (!rc) {
        if (S_ISDIR(st.st_mode) && !(flags & SHFL_REMOVE_DIR)) {
            rc = SHFL_VERR_IS_A_DIRECTORY;
        } else if (S_ISREG(st.st_mode) && !(flags & SHFL_REMOVE_FILE)) {
            rc = SHFL_VERR_NOT_A_DIRECTORY;
        } else if (unlinkat(dfd, last, S_ISDIR(st.st_mode) ? AT_REMOVEDIR : 0) != 0) {
            rc = shfl_err_errno(errno);
        }
    }
    close(dfd);
    return rc;
}

static int shfl_host_rename(const char *root, bool ro, const ShflPath *src,
                            const ShflPath *dst, uint32_t flags)
{
    int sfd = -1, dfd = -1, rc;
    const char *slast, *dlast;
    struct stat st, dst_st;
    bool replace = (flags & SHFL_RENAME_REPLACE_IF_EXISTS) != 0;

    if (ro) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    if (src->n == 0 || dst->n == 0) {
        return SHFL_VERR_ACCESS_DENIED;
    }
    rc = shfl_lx_parent(root, src, &sfd, &slast);
    if (rc) {
        return rc;
    }
    rc = shfl_lx_lstat(sfd, slast, &st);
    if (rc) {
        goto out;
    }
    rc = shfl_lx_parent(root, dst, &dfd, &dlast);
    if (rc) {
        goto out;
    }
#if defined(SYS_renameat2)
    if (syscall(SYS_renameat2, sfd, slast, dfd, dlast, replace ? 0 : 1 /* NOREPLACE */) == 0) {
        goto out;
    }
    if (errno != ENOSYS && errno != EINVAL) {
        rc = shfl_err_errno(errno);
        goto out;
    }
#endif
    if (!replace && fstatat(dfd, dlast, &dst_st, AT_SYMLINK_NOFOLLOW) == 0) {
        rc = SHFL_VERR_ALREADY_EXISTS;
        goto out;
    }
    if (renameat(sfd, slast, dfd, dlast) != 0) {
        rc = shfl_err_errno(errno);
    }
out:
    if (sfd >= 0) {
        close(sfd);
    }
    if (dfd >= 0) {
        close(dfd);
    }
    return rc;
}

static int shfl_host_volinfo(const char *root, bool ro, ShflVolInfo *v)
{
    struct statvfs s;
    memset(v, 0, sizeof(*v));
    if (statvfs(root, &s) != 0) {
        return shfl_err_errno(errno);
    }
    v->alloc_unit = (uint32_t)(s.f_frsize ? s.f_frsize : s.f_bsize);
    v->total = (int64_t)s.f_blocks * v->alloc_unit;
    v->avail = (int64_t)s.f_bavail * v->alloc_unit;
    v->sector = 512;
    v->serial = (uint32_t)s.f_fsid;
    v->max_comp = (uint32_t)(s.f_namemax ? s.f_namemax : 255);
    (void)ro;
    return SHFL_VINF_SUCCESS;
}

#endif /* POSIX */
