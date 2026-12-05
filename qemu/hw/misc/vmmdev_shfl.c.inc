/*
 * vmmdev_shfl.c.inc - the VBoxSharedFolders HGCM service (host side), for the
 * VirtualBox 6.1.36 vboxsf.ko every BlueStacks 5 image loads. Included by vmmdev.c
 * after the HGCM parameter accessors; host file access is vmmdev_shfl_host.c.inc.
 *
 * Wire formats: docs/re/storage_spec.md section 2 (shflsvc.h,
 * VBoxGuestLibSharedFoldersInline.h of the exact guest build). Semantics follow VBox's
 * vbsf.cpp: CREATE reports "not found"/"exists" in SHFLCREATEPARMS.Result with
 * status 0, LIST returns VERR_NO_MORE_FILES when exhausted, a read-only share answers
 * every modifying call with VERR_WRITE_PROTECT.
 *
 * Phase 1: every call runs synchronously in the port write, on the vCPU thread that
 * issued it, without the BQL (vmmdev.c), serialized by the device lock. A slow host
 * operation blocks that vCPU only. Slow calls are logged with their duration (NOTES
 * 10ab has the measurements).
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */

#define SHFL_FN_QUERY_MAPPINGS      1
#define SHFL_FN_QUERY_MAP_NAME      2
#define SHFL_FN_CREATE              3
#define SHFL_FN_CLOSE               4
#define SHFL_FN_READ                5
#define SHFL_FN_WRITE               6
#define SHFL_FN_LOCK                7
#define SHFL_FN_LIST                8
#define SHFL_FN_INFORMATION         9
#define SHFL_FN_REMOVE              11
#define SHFL_FN_MAP_FOLDER_OLD      12
#define SHFL_FN_UNMAP_FOLDER        13
#define SHFL_FN_RENAME              14
#define SHFL_FN_FLUSH               15
#define SHFL_FN_SET_UTF8            16
#define SHFL_FN_MAP_FOLDER          17
#define SHFL_FN_READLINK            18
#define SHFL_FN_SYMLINK             19
#define SHFL_FN_SET_SYMLINKS        20
#define SHFL_FN_SET_FILE_SIZE       24
#define SHFL_FN_QUERY_FEATURES      25

/* QUERY_FEATURES answer: WRITE_UPDATES_OFFSET (WRITE returns the new offset, which
 * append needs) like BlueStacks; last function 24 = no COPY_FILE_PART, so the guest
 * uses its generic copy path. */
#define SHFL_FEATURES_REPORTED      UINT64_C(1)
#define SHFL_LAST_FN_REPORTED       24

#define SHFL_HANDLE_NIL             UINT64_MAX
#define SHFL_MAX_HANDLES            1024    /* per client */
#define SHFL_MAX_HANDLES_TOTAL      1536    /* all clients: host fds/handles are finite */
#define SHFL_FD_RESERVE             512     /* POSIX: fds left to the rest of QEMU */
#define SHFL_MIN_HANDLES_TOTAL      64
#define SHFL_MAX_CLIENTS            8       /* vboxsf uses one; the rest are tools */

static unsigned g_shfl_open_handles;

/*
 * Read-only shares: BlueStacks' mountsf mounts BstSharedFolder "rw" and retries "ro" only
 * if that fails, and MAP_FOLDER does not say which one the guest wants. So the first MAP
 * of a read-only share that is not mapped at all is refused (VERR_WRITE_PROTECT, a failed
 * mount for mountsf) and the next one is let through: the retry. The slot is armed again
 * when its last mapping goes away (UNMAP, client disconnect, device reset). Only the
 * guest's mount flags change: the host refuses every write to a read-only share anyway.
 */
static unsigned g_shfl_map_total[VMMDEV_SF_SLOTS];     /* mappings, all clients */
static bool g_shfl_ro_refused[VMMDEV_SF_SLOTS];        /* the rw attempt was answered */

static void shfl_map_unref(uint32_t root)
{
    if (g_shfl_map_total[root] && --g_shfl_map_total[root] == 0) {
        g_shfl_ro_refused[root] = false;
    }
}
static unsigned g_shfl_max_total = SHFL_MAX_HANDLES_TOTAL;   /* shfl_limits_init */

#ifndef _WIN32
#include <sys/resource.h>
#endif

/* POSIX hosts hold one fd per open guest handle. QEMU raised its soft RLIMIT_NOFILE to the
 * hard limit at start (os_setup_limits), so a low `ulimit -n` (1024) is not the cap; but
 * when the hard limit itself is low, keep SHFL_FD_RESERVE fds for the rest of QEMU (sockets,
 * gfxstream, eventfds) and refuse guest opens with "too many open files" at our own cap
 * instead of letting EMFILE hit whichever part of QEMU opens a file next (NOTES 10af.6).
 * Windows: handles are not limited this way. Called at realize, before any guest call. */
static void shfl_limits_init(void)
{
#ifndef _WIN32
    struct rlimit rl;

    if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur != RLIM_INFINITY &&
        rl.rlim_cur < (rlim_t)SHFL_MAX_HANDLES_TOTAL + SHFL_FD_RESERVE) {
        rlim_t room = rl.rlim_cur > SHFL_FD_RESERVE ? rl.rlim_cur - SHFL_FD_RESERVE : 0;
        g_shfl_max_total = MAX(SHFL_MIN_HANDLES_TOTAL, (unsigned)room);
        fprintf(stderr, "[vmmdev] open-file limit %llu: shared folder handles capped at %u\n",
                (unsigned long long)rl.rlim_cur, g_shfl_max_total);
    }
#endif
}

#define SHFL_INFO_SET               0x1
#define SHFL_INFO_SIZE              0x4
#define SHFL_INFO_FILE              0x8
#define SHFL_INFO_VOLUME            0x10
#define SHFL_LIST_RETURN_ONE        1
#define SHFL_LIST_RESTART           2

#define SHFL_OBJINFO_SIZE           92
#define SHFL_CREATEPARMS_SIZE       108
#define SHFL_VOLINFO_SIZE           40
#define SHFL_DIRINFO_NAME_OFF       126     /* SHFLDIRINFO.name.String */

typedef struct ShflHandleEnt {
    uint64_t id;
    uint32_t root;
    ShflObj *obj;
} ShflHandleEnt;

typedef struct ShflClient {
    bool utf8;
    bool symlinks;
    uint32_t map_refs[VMMDEV_SF_SLOTS];
    GHashTable *handles;            /* &ent->id -> ShflHandleEnt */
    uint64_t next_id;
} ShflClient;

static void shfl_handle_free(gpointer p)
{
    ShflHandleEnt *e = p;
    shfl_host_close(e->obj);
    g_free(e);
    g_shfl_open_handles--;
}

static ShflClient *shfl_client_new(void)
{
    ShflClient *cl = g_new0(ShflClient, 1);
    cl->handles = g_hash_table_new_full(g_int64_hash, g_int64_equal, NULL, shfl_handle_free);
    return cl;
}

static void shfl_client_free(ShflClient *cl)
{
    if (cl) {
        for (uint32_t i = 0; i < VMMDEV_SF_SLOTS; i++) {
            while (cl->map_refs[i]) {
                cl->map_refs[i]--;
                shfl_map_unref(i);
            }
        }
        g_hash_table_destroy(cl->handles);
        g_free(cl);
    }
}

static bool shfl_handle_room(ShflClient *cl)
{
    return g_hash_table_size(cl->handles) < SHFL_MAX_HANDLES &&
           g_shfl_open_handles < g_shfl_max_total;
}

static uint64_t shfl_handle_add(ShflClient *cl, uint32_t root, ShflObj *o)
{
    ShflHandleEnt *e;

    if (!shfl_handle_room(cl)) {
        return SHFL_HANDLE_NIL;
    }
    g_shfl_open_handles++;
    e = g_new0(ShflHandleEnt, 1);
    do {
        e->id = ++cl->next_id;
        if (e->id == 0 || e->id == SHFL_HANDLE_NIL) {
            cl->next_id = 0;
            e->id = ++cl->next_id;
        }
    } while (g_hash_table_contains(cl->handles, &e->id));
    e->root = root;
    e->obj = o;
    g_hash_table_insert(cl->handles, &e->id, e);
    return e->id;
}

static ShflHandleEnt *shfl_handle_get(ShflClient *cl, uint32_t root, uint64_t id)
{
    ShflHandleEnt *e = g_hash_table_lookup(cl->handles, &id);
    return (e && e->root == root) ? e : NULL;
}

static gboolean shfl_handle_is_root(gpointer k, gpointer v, gpointer root)
{
    return ((ShflHandleEnt *)v)->root == GPOINTER_TO_UINT(root);
}

/* ---- logging ---------------------------------------------------------------- */

typedef struct ShflStats {
    uint64_t calls, errors, bytes_read, bytes_written;
    int64_t max_us[32];
} ShflStats;

static ShflStats g_shfl_stats;

static const char *shfl_fn_name(uint32_t fn)
{
    static const char *const n[] = {
        "?", "QUERY_MAPPINGS", "QUERY_MAP_NAME", "CREATE", "CLOSE", "READ", "WRITE", "LOCK",
        "LIST", "INFORMATION", "?10", "REMOVE", "MAP_FOLDER_OLD", "UNMAP_FOLDER", "RENAME",
        "FLUSH", "SET_UTF8", "MAP_FOLDER", "READLINK", "SYMLINK", "SET_SYMLINKS",
        "QUERY_MAP_INFO", "WAIT_FOR_MAPPINGS_CHANGES", "CANCEL_MAPPINGS_CHANGES_WAITS",
        "SET_FILE_SIZE", "QUERY_FEATURES", "COPY_FILE", "COPY_FILE_PART", "CLOSE_AND_REMOVE",
        "SET_ERROR_STYLE" };
    return fn < G_N_ELEMENTS(n) ? n[fn] : "?";
}

static bool shfl_trace(void)
{
    static int t = -1;
    if (t < 0) {
        t = getenv("VMMDEV_TRACE_SHFL") != NULL;
    }
    return t;
}

/* ---- share / string helpers --------------------------------------------------- */

static int shfl_root_check(VMMDevState *s, ShflClient *cl, uint32_t root)
{
    if (root >= VMMDEV_SF_SLOTS || !s->sf_name[root] || !s->sf_name[root][0] ||
        !s->sf_path[root] || cl->map_refs[root] == 0) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    return SHFL_VINF_SUCCESS;
}

/* SHFLSTRING {u16 u16Size; u16 u16Length; data} from a buffer parameter -> UTF-8 */
static int shfl_get_string(HgcmCtx *c, ShflClient *cl, uint32_t i, char **out, size_t *len)
{
    HgcmBuf b;
    uint8_t hdr[4];
    uint16_t usize, ulen;
    int rc = hgcm_buf(c, i, &b);

    *out = NULL;
    *len = 0;
    if (rc) {
        return rc;
    }
    if (b.size < 4 || !hgcm_buf_read(c, &b, 0, hdr, 4)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    usize = lduw_le_p(hdr);
    ulen = lduw_le_p(hdr + 2);
    if (usize > b.size - 4) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (cl->utf8) {
        char *s;
        if (ulen >= usize) {                 /* room for the terminator, as VBox checks */
            return SHFL_VERR_INVALID_PARAMETER;
        }
        s = g_malloc(ulen + 1u);
        if (!hgcm_buf_read(c, &b, 4, s, ulen)) {
            g_free(s);
            return SHFL_VERR_INVALID_PARAMETER;
        }
        s[ulen] = 0;
        *out = s;
        *len = ulen;
    } else {                                 /* UTF-16 (only before SET_UTF8) */
        gunichar2 *w;
        glong n;
        if ((ulen & 1) || ulen + 2u > usize) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        w = g_malloc(ulen + 2u);
        if (!hgcm_buf_read(c, &b, 4, w, ulen)) {
            g_free(w);
            return SHFL_VERR_INVALID_PARAMETER;
        }
        *out = g_utf16_to_utf8(w, ulen / 2, NULL, &n, NULL);
        g_free(w);
        if (!*out) {
            return SHFL_VERR_INVALID_NAME;
        }
        *len = (size_t)n;
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_get_path(HgcmCtx *c, ShflClient *cl, uint32_t i, ShflPath *p)
{
    char *s;
    size_t len;
    int rc = shfl_get_string(c, cl, i, &s, &len);
    if (rc) {
        memset(p, 0, sizeof(*p));
        return rc;
    }
    rc = shfl_path_parse(s, len, p);
    g_free(s);
    return rc;
}

static void shfl_put_info(uint8_t *b, const ShflInfo *i)
{
    memset(b, 0, SHFL_OBJINFO_SIZE);
    stq_le_p(b + 0, (uint64_t)i->size);
    stq_le_p(b + 8, (uint64_t)i->alloc);
    stq_le_p(b + 16, (uint64_t)i->atime);
    stq_le_p(b + 24, (uint64_t)i->mtime);
    stq_le_p(b + 32, (uint64_t)i->ctime);
    stq_le_p(b + 40, (uint64_t)i->btime);
    stl_le_p(b + 48, i->mode);
    stl_le_p(b + 52, 2);                     /* RTFSOBJATTRADD_UNIX */
    stl_le_p(b + 64, i->nlink);              /* uid/gid (56/60) stay 0 */
    stl_le_p(b + 68, i->dev);
    stq_le_p(b + 72, i->inode);
}

/* ---- functions ------------------------------------------------------------------ */

static int shfl_fn_map_folder(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    char esc[300];
    char *name;
    size_t len;
    int rc;

    if (c->cparms != 4) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_get_string(c, cl, 0, &name, &len);
    if (rc) {
        return rc;
    }
    snprintf(log, ln, "name='%s'", vmmdev_esc(name, esc, sizeof(esc)));
    rc = SHFL_VERR_FILE_NOT_FOUND;           /* "share not found" (guest: -ENXIO) */
    for (uint32_t i = 0; i < VMMDEV_SF_SLOTS; i++) {
        if (s->sf_name[i] && s->sf_name[i][0] && s->sf_path[i] &&
            g_ascii_strcasecmp(s->sf_name[i], name) == 0) {
            if (!shfl_root_ok(s->sf_path[i])) {
                /* configured but missing (unplugged removable drive) */
                fprintf(stderr, "[vmmdev] shfl MAP '%s': host folder missing\n",
                        vmmdev_esc(name, esc, sizeof(esc)));
                break;
            }
            if (s->sf_ro[i] && g_shfl_map_total[i] == 0 && !g_shfl_ro_refused[i]) {
                g_shfl_ro_refused[i] = true;     /* mountsf's rw attempt: it retries ro */
                fprintf(stderr, "[vmmdev] shfl MAP '%s': read-only share, first (rw) attempt "
                        "refused so mountsf retries ro\n", vmmdev_esc(name, esc, sizeof(esc)));
                snprintf(log, ln, "name='%s' -> refused (read-only share, rw attempt)",
                         vmmdev_esc(name, esc, sizeof(esc)));
                rc = SHFL_VERR_WRITE_PROTECT;
                break;
            }
            cl->map_refs[i]++;
            g_shfl_map_total[i]++;
            hgcm_set_u32(c, 1, i);
            snprintf(log, ln, "name='%s' -> root=%u%s", vmmdev_esc(name, esc, sizeof(esc)), i,
                     s->sf_ro[i] ? " (ro)" : "");
            rc = SHFL_VINF_SUCCESS;
            break;
        }
    }
    g_free(name);
    return rc;
}

static int shfl_fn_create(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, cf, result = SHFL_NO_RESULT;
    HgcmBuf pb;
    uint8_t parms[SHFL_CREATEPARMS_SIZE];
    ShflPath path;
    ShflInfo info;
    ShflObj *obj = NULL;
    uint64_t handle = SHFL_HANDLE_NIL;
    int rc;

    if (c->cparms != 3 || !hgcm_u32(c, 0, &root)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_root_check(s, cl, root);
    if (rc) {
        return rc;
    }
    rc = hgcm_buf(c, 2, &pb);
    if (rc || pb.size < SHFL_CREATEPARMS_SIZE ||
        !hgcm_buf_read(c, &pb, 0, parms, SHFL_CREATEPARMS_SIZE)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    cf = ldl_le_p(parms + 12);
    rc = shfl_get_path(c, cl, 1, &path);
    if (rc) {
        snprintf(log, ln, "flags=%#x (bad path)", cf);
        return rc;
    }
    memset(&info, 0, sizeof(info));
    if (cf & SHFL_CF_LOOKUP) {
        rc = shfl_host_lookup(s->sf_path[root], &path, &info);
        if (rc == 0) {
            result = SHFL_FILE_EXISTS;
        } else if (rc == SHFL_VERR_FILE_NOT_FOUND) {
            result = SHFL_FILE_NOT_FOUND;
            rc = 0;
        } else if (rc == SHFL_VERR_PATH_NOT_FOUND) {
            result = SHFL_PATH_NOT_FOUND;
            rc = 0;
        }
    } else if (!shfl_handle_room(cl)) {
        rc = SHFL_VERR_TOO_MANY_OPEN_FILES;       /* before anything is created/truncated */
    } else {
        rc = shfl_host_create(s->sf_path[root], s->sf_ro[root], &path, cf, &obj, &info, &result);
        if (rc == 0 && obj) {
            handle = shfl_handle_add(cl, root, obj);
            if (handle == SHFL_HANDLE_NIL) {
                shfl_host_close(obj);
                rc = SHFL_VERR_TOO_MANY_OPEN_FILES;
                result = SHFL_NO_RESULT;
            }
        }
    }
    if (shfl_trace() || g_shfl_stats.calls < 400) {
        GString *g = g_string_new(NULL);
        for (int i = 0; i < path.n; i++) {
            g_string_append_c(g, '/');
            g_string_append(g, path.comp[i]);
        }
        char *esc = g_malloc(g->len * 4 + 8);
        snprintf(log, ln, "root=%u '%s' flags=%#x -> result=%u handle=%#" PRIx64, root,
                 g->len ? vmmdev_esc(g->str, esc, g->len * 4 + 8) : "/", cf, result, handle);
        g_free(esc);
        g_string_free(g, true);
    }
    shfl_path_free(&path);
    stq_le_p(parms + 0, handle);
    stl_le_p(parms + 8, result);
    if (rc == 0 && result != SHFL_PATH_NOT_FOUND && result != SHFL_FILE_NOT_FOUND) {
        shfl_put_info(parms + 16, &info);
    }
    if (!hgcm_buf_write(c, &pb, 0, parms, SHFL_CREATEPARMS_SIZE)) {
        if (handle != SHFL_HANDLE_NIL) {
            g_hash_table_remove(cl->handles, &handle);
        }
        return SHFL_VERR_INVALID_PARAMETER;
    }
    return rc;
}

static int shfl_fn_close(VMMDevState *s, ShflClient *cl, HgcmCtx *c)
{
    uint32_t root;
    uint64_t h;
    ShflHandleEnt *e;

    if (c->cparms != 2 || !hgcm_u32(c, 0, &root) || !hgcm_u64(c, 1, &h)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    e = shfl_handle_get(cl, root, h);
    if (!e) {
        return SHFL_VERR_INVALID_HANDLE;
    }
    g_hash_table_remove(cl->handles, &h);
    return SHFL_VINF_SUCCESS;
}

/* common checks for handle calls: root mapped, handle of this client and root */
static int shfl_handle_arg(VMMDevState *s, ShflClient *cl, HgcmCtx *c, uint32_t *root,
                           ShflHandleEnt **pe, bool want_dir, bool want_file)
{
    uint64_t h;
    int rc;
    if (!hgcm_u32(c, 0, root) || !hgcm_u64(c, 1, &h)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_root_check(s, cl, *root);
    if (rc) {
        return rc;
    }
    *pe = shfl_handle_get(cl, *root, h);
    if (!*pe || (want_dir && !(*pe)->obj->is_dir) || (want_file && (*pe)->obj->is_dir)) {
        return SHFL_VERR_INVALID_HANDLE;
    }
    return SHFL_VINF_SUCCESS;
}

static int shfl_fn_read(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, cb, got = 0;
    uint64_t off;
    ShflHandleEnt *e;
    HgcmBuf b;
    uint8_t *data;
    int rc;

    if (c->cparms != 5) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_handle_arg(s, cl, c, &root, &e, false, true);
    if (rc) {
        return rc;
    }
    if (!hgcm_u64(c, 2, &off) || !hgcm_u32(c, 3, &cb) || hgcm_buf(c, 4, &b)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (off > (uint64_t)INT64_MAX) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    cb = MIN(cb, b.size);
    data = g_try_malloc(MAX(cb, 1u));
    if (!data) {
        return SHFL_VERR_NO_MEMORY;
    }
    rc = shfl_host_pread(e->obj, off, data, cb, &got);
    if (rc == 0 && got && !hgcm_buf_write(c, &b, 0, data, got)) {
        rc = SHFL_VERR_INVALID_PARAMETER;    /* the guest's buffer is not RAM */
    }
    g_free(data);
    if (rc == 0) {
        hgcm_set_u32(c, 3, got);
        g_shfl_stats.bytes_read += got;
    }
    snprintf(log, ln, "off=%" PRIu64 " cb=%u -> %u", off, cb, got);
    return rc;
}

static int shfl_fn_write(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, cb, put = 0;
    uint64_t off;
    ShflHandleEnt *e;
    HgcmBuf b;
    uint8_t *data;
    int rc;

    if (c->cparms != 5) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_handle_arg(s, cl, c, &root, &e, false, true);
    if (rc) {
        return rc;
    }
    if (s->sf_ro[root]) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    if (!e->obj->can_write) {
        return SHFL_VERR_ACCESS_DENIED;
    }
    if (!hgcm_u64(c, 2, &off) || !hgcm_u32(c, 3, &cb) || hgcm_buf(c, 4, &b)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    cb = MIN(cb, b.size);
    if (e->obj->append) {
        rc = shfl_host_size(e->obj, &off);
        if (rc) {
            return rc;
        }
    }
    if (off > (uint64_t)INT64_MAX - cb) {
        return SHFL_VERR_FILE_TOO_BIG;
    }
    data = g_try_malloc(MAX(cb, 1u));
    if (!data) {
        return SHFL_VERR_NO_MEMORY;
    }
    if (cb && !hgcm_buf_read(c, &b, 0, data, cb)) {
        g_free(data);
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_host_pwrite(e->obj, off, data, cb, &put);
    g_free(data);
    if (rc == 0) {
        hgcm_set_u32(c, 3, put);
        hgcm_set_u64(c, 2, off + put);       /* SHFL_FEATURE_WRITE_UPDATES_OFFSET */
        g_shfl_stats.bytes_written += put;
    }
    snprintf(log, ln, "off=%" PRIu64 " cb=%u -> %u%s", off, cb, put,
             e->obj->append ? " (append)" : "");
    return rc;
}

static int shfl_fn_list(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, flags, cb, pos = 0, count = 0, more = 0;
    ShflHandleEnt *e;
    HgcmBuf fb, b;
    ShflDirEnt de;
    uint8_t *out;
    bool restart;
    int rc;

    if (c->cparms != 8) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_handle_arg(s, cl, c, &root, &e, true, false);
    if (rc) {
        return rc;
    }
    if (!hgcm_u32(c, 2, &flags) || !hgcm_u32(c, 3, &cb) || hgcm_buf(c, 4, &fb) ||
        hgcm_buf(c, 5, &b)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (fb.size > 4) {
        uint8_t h[4];
        if (!hgcm_buf_read(c, &fb, 0, h, 4)) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        if (lduw_le_p(h + 2) != 0) {
            return SHFL_VERR_NOT_SUPPORTED;  /* wildcard filters: Linux guests never send */
        }
    }
    if (!cl->utf8) {
        return SHFL_VERR_NOT_SUPPORTED;
    }
    cb = MIN(cb, b.size);
    out = g_try_malloc0(MAX(cb, 1u));
    if (!out) {
        return SHFL_VERR_NO_MEMORY;
    }
    restart = (flags & SHFL_LIST_RESTART) != 0;
    for (;;) {
        uint32_t need;
        uint8_t *d;
        rc = shfl_host_dir_peek(e->obj, restart, &de);
        restart = false;
        if (rc == SHFL_VERR_NO_MORE_FILES) {
            rc = 0;
            more = 0;
            break;
        }
        if (rc) {
            more = 1;
            break;
        }
        need = SHFL_DIRINFO_NAME_OFF + (uint32_t)de.name_len + 1;
        if (pos + need > cb || de.name_len > 0xfffe) {
            more = 1;
            break;
        }
        d = out + pos;
        shfl_put_info(d, &de.info);
        /* cucShortName (92) and uszShortName[14] (94) stay zero */
        stw_le_p(d + 122, (uint16_t)(de.name_len + 1));
        stw_le_p(d + 124, (uint16_t)de.name_len);
        memcpy(d + SHFL_DIRINFO_NAME_OFF, de.name, de.name_len);
        pos += need;
        count++;
        shfl_host_dir_next(e->obj);
        if (flags & SHFL_LIST_RETURN_ONE) {
            more = shfl_host_dir_peek(e->obj, false, &de) == 0;
            break;
        }
    }
    if (count == 0) {
        g_free(out);
        if (rc) {
            return rc;
        }
        hgcm_set_u32(c, 3, 0);
        hgcm_set_u32(c, 6, more);
        hgcm_set_u32(c, 7, 0);
        snprintf(log, ln, "-> no entries (more=%u)", more);
        return more ? SHFL_VERR_BUFFER_OVERFLOW : SHFL_VERR_NO_MORE_FILES;
    }
    if (!hgcm_buf_write(c, &b, 0, out, pos)) {
        g_free(out);
        return SHFL_VERR_INVALID_PARAMETER;
    }
    g_free(out);
    hgcm_set_u32(c, 3, pos);
    hgcm_set_u32(c, 6, more);
    hgcm_set_u32(c, 7, count);
    snprintf(log, ln, "-> %u entries, %u B, more=%u", count, pos, more);
    return SHFL_VINF_SUCCESS;
}

static int shfl_fn_information(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log,
                               size_t ln)
{
    uint32_t root, flags, cb;
    uint64_t h;
    ShflHandleEnt *e = NULL;
    HgcmBuf b;
    uint8_t buf[SHFL_OBJINFO_SIZE];
    ShflInfo info;
    int rc;

    if (c->cparms != 5 || !hgcm_u32(c, 0, &root) || !hgcm_u64(c, 1, &h) ||
        !hgcm_u32(c, 2, &flags) || !hgcm_u32(c, 3, &cb) || hgcm_buf(c, 4, &b)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_root_check(s, cl, root);
    if (rc) {
        return rc;
    }
    cb = MIN(cb, b.size);
    snprintf(log, ln, "flags=%#x", flags);
    if (!(flags & SHFL_INFO_SET) && (flags & SHFL_INFO_VOLUME)) {
        ShflVolInfo v;
        uint8_t vb[SHFL_VOLINFO_SIZE];
        if (cb < SHFL_VOLINFO_SIZE) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        rc = shfl_host_volinfo(s->sf_path[root], s->sf_ro[root], &v);
        if (rc) {
            return rc;
        }
        memset(vb, 0, sizeof(vb));
        stq_le_p(vb + 0, (uint64_t)v.total);
        stq_le_p(vb + 8, (uint64_t)v.avail);
        stl_le_p(vb + 16, v.alloc_unit);
        stl_le_p(vb + 20, v.sector);
        stl_le_p(vb + 24, v.serial);
        stl_le_p(vb + 28, v.max_comp);
        vb[32] = 0;                          /* fRemote */
#ifdef _WIN32
        vb[33] = 0;                          /* fCaseSensitive */
#else
        vb[33] = 1;
#endif
        vb[34] = s->sf_ro[root];             /* fReadOnly */
        vb[35] = 1;                          /* fSupportsUnicode */
        if (!hgcm_buf_write(c, &b, 0, vb, SHFL_VOLINFO_SIZE)) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        hgcm_set_u32(c, 3, SHFL_VOLINFO_SIZE);
        return SHFL_VINF_SUCCESS;
    }
    e = shfl_handle_get(cl, root, h);
    if (!e) {
        return SHFL_VERR_INVALID_HANDLE;
    }
    if (cb < SHFL_OBJINFO_SIZE) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (flags & SHFL_INFO_SET) {
        if (s->sf_ro[root]) {
            return SHFL_VERR_WRITE_PROTECT;
        }
        if (!hgcm_buf_read(c, &b, 0, buf, SHFL_OBJINFO_SIZE)) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        if (flags & SHFL_INFO_FILE) {
            /* times only (zero = unchanged); mode changes are ignored, the guest's mount
             * options (dmode/fmode) decide what it sees anyway */
            rc = shfl_host_set_times(e->obj, (int64_t)ldq_le_p(buf + 16),
                                     (int64_t)ldq_le_p(buf + 24));
        } else if (flags & SHFL_INFO_SIZE) {
            if (e->obj->is_dir || !e->obj->can_write) {
                return SHFL_VERR_ACCESS_DENIED;
            }
            rc = shfl_host_truncate(e->obj, ldq_le_p(buf + 0));
        } else {
            return SHFL_VERR_NOT_SUPPORTED;
        }
        if (rc) {
            return rc;
        }
    } else if (!(flags & SHFL_INFO_FILE)) {
        return SHFL_VERR_NOT_SUPPORTED;
    }
    rc = shfl_host_stat(e->obj, &info);
    if (rc) {
        return rc;
    }
    shfl_put_info(buf, &info);
    if (!hgcm_buf_write(c, &b, 0, buf, SHFL_OBJINFO_SIZE)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    hgcm_set_u32(c, 3, SHFL_OBJINFO_SIZE);
    return SHFL_VINF_SUCCESS;
}

/*
 * READLINK: root, path (in), buffer (out, the target as a NUL-terminated string). The
 * answer is a path relative to the link's directory that stays inside the share, or an
 * error (the guest turns any error into EPROTO); see shfl_host_readlink().
 */
static int shfl_fn_readlink(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root;
    ShflPath p;
    HgcmBuf b;
    char tgt[SHFL_MAX_PATH_BYTES + 1];
    int rc;

    if (c->cparms != 3 || !hgcm_u32(c, 0, &root)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    if (!cl->utf8) {                     /* the answer is UTF-8; a pre-SET_UTF8 client is not */
        return SHFL_VERR_NOT_SUPPORTED;
    }
    rc = shfl_root_check(s, cl, root);
    if (rc) {
        return rc;
    }
    rc = shfl_get_path(c, cl, 1, &p);
    if (rc) {
        return rc;
    }
    if (hgcm_buf(c, 2, &b) || b.size < 2) {
        shfl_path_free(&p);
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_host_readlink(s->sf_path[root], &p, tgt, MIN((size_t)b.size, sizeof(tgt)));
    snprintf(log, ln, "depth=%d", p.n);
    shfl_path_free(&p);
    if (rc == 0 && !hgcm_buf_write(c, &b, 0, tgt, strlen(tgt) + 1)) {
        rc = SHFL_VERR_INVALID_PARAMETER;
    }
    return rc;
}

static int shfl_fn_remove(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, flags;
    ShflPath p;
    int rc;

    if (c->cparms != 3 || !hgcm_u32(c, 0, &root) || !hgcm_u32(c, 2, &flags)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_root_check(s, cl, root);
    if (rc) {
        return rc;
    }
    if (s->sf_ro[root]) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    rc = shfl_get_path(c, cl, 1, &p);
    if (rc) {
        return rc;
    }
    rc = shfl_host_remove(s->sf_path[root], s->sf_ro[root], &p, flags);
    snprintf(log, ln, "flags=%#x depth=%d", flags, p.n);
    shfl_path_free(&p);
    return rc;
}

static int shfl_fn_rename(VMMDevState *s, ShflClient *cl, HgcmCtx *c, char *log, size_t ln)
{
    uint32_t root, flags;
    ShflPath a, b;
    int rc;

    if (c->cparms != 4 || !hgcm_u32(c, 0, &root) || !hgcm_u32(c, 3, &flags)) {
        return SHFL_VERR_INVALID_PARAMETER;
    }
    rc = shfl_root_check(s, cl, root);
    if (rc) {
        return rc;
    }
    if (s->sf_ro[root]) {
        return SHFL_VERR_WRITE_PROTECT;
    }
    rc = shfl_get_path(c, cl, 1, &a);
    if (rc) {
        return rc;
    }
    rc = shfl_get_path(c, cl, 2, &b);
    if (rc) {
        shfl_path_free(&a);
        return rc;
    }
    rc = shfl_host_rename(s->sf_path[root], s->sf_ro[root], &a, &b, flags);
    snprintf(log, ln, "flags=%#x", flags);
    shfl_path_free(&a);
    shfl_path_free(&b);
    return rc;
}

/*
 * One SHFL call. Returns the IPRT status for the HGCM result field; out parameters
 * are already written. log gets a short description for the trace line.
 */
static int shfl_dispatch(VMMDevState *s, ShflClient *cl, HgcmCtx *c, uint32_t fn,
                         char *log, size_t ln)
{
    uint32_t root, v;
    uint64_t q;
    ShflHandleEnt *e;
    int rc;

    switch (fn) {
    case SHFL_FN_QUERY_FEATURES:
        if (c->cparms != 2) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        hgcm_set_u64(c, 0, SHFL_FEATURES_REPORTED);
        hgcm_set_u32(c, 1, SHFL_LAST_FN_REPORTED);
        snprintf(log, ln, "-> features=%#" PRIx64 " lastFn=%u", SHFL_FEATURES_REPORTED,
                 SHFL_LAST_FN_REPORTED);
        return SHFL_VINF_SUCCESS;
    case SHFL_FN_SET_UTF8:
        cl->utf8 = true;
        return SHFL_VINF_SUCCESS;
    case SHFL_FN_SET_SYMLINKS:
        cl->symlinks = true;
        return SHFL_VINF_SUCCESS;
    case SHFL_FN_MAP_FOLDER:
        return shfl_fn_map_folder(s, cl, c, log, ln);
    case SHFL_FN_UNMAP_FOLDER:
        if (c->cparms != 1 || !hgcm_u32(c, 0, &root) || root >= VMMDEV_SF_SLOTS ||
            cl->map_refs[root] == 0) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        shfl_map_unref(root);
        if (--cl->map_refs[root] == 0) {
            /* release host handles (a removable drive must not stay busy) */
            g_hash_table_foreach_remove(cl->handles, shfl_handle_is_root,
                                        GUINT_TO_POINTER(root));
        }
        snprintf(log, ln, "root=%u", root);
        return SHFL_VINF_SUCCESS;
    case SHFL_FN_CREATE:
        return shfl_fn_create(s, cl, c, log, ln);
    case SHFL_FN_CLOSE:
        return shfl_fn_close(s, cl, c);
    case SHFL_FN_READ:
        return shfl_fn_read(s, cl, c, log, ln);
    case SHFL_FN_WRITE:
        return shfl_fn_write(s, cl, c, log, ln);
    case SHFL_FN_LIST:
        return shfl_fn_list(s, cl, c, log, ln);
    case SHFL_FN_INFORMATION:
        return shfl_fn_information(s, cl, c, log, ln);
    case SHFL_FN_REMOVE:
        return shfl_fn_remove(s, cl, c, log, ln);
    case SHFL_FN_RENAME:
        return shfl_fn_rename(s, cl, c, log, ln);
    case SHFL_FN_FLUSH:
        if (c->cparms != 2) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        rc = shfl_handle_arg(s, cl, c, &root, &e, false, false);
        return rc ? rc : e->obj->is_dir ? SHFL_VINF_SUCCESS : shfl_host_flush(e->obj);
    case SHFL_FN_SET_FILE_SIZE:
        if (c->cparms != 3) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        rc = shfl_handle_arg(s, cl, c, &root, &e, false, true);
        if (rc) {
            return rc;
        }
        if (!hgcm_u64(c, 2, &q)) {
            return SHFL_VERR_INVALID_PARAMETER;
        }
        if (s->sf_ro[root]) {
            return SHFL_VERR_WRITE_PROTECT;
        }
        if (!e->obj->can_write) {
            return SHFL_VERR_ACCESS_DENIED;
        }
        snprintf(log, ln, "size=%" PRIu64, q);
        return shfl_host_truncate(e->obj, q);
    case SHFL_FN_SYMLINK:
        /* symlink creation is not offered (VBox's default: the guest reports EPERM) */
        return SHFL_VERR_WRITE_PROTECT;
    case SHFL_FN_READLINK:
        return shfl_fn_readlink(s, cl, c, log, ln);
    default:
        (void)v;
        return SHFL_VERR_NOT_IMPLEMENTED;
    }
}

static int shfl_call(VMMDevState *s, ShflClient *cl, HgcmCtx *c, uint32_t fn)
{
    char log[600] = "";
    int64_t t0 = g_get_monotonic_time(), us;
    int rc = shfl_dispatch(s, cl, c, fn, log, sizeof(log));

    us = g_get_monotonic_time() - t0;
    g_shfl_stats.calls++;
    if (rc < 0) {
        g_shfl_stats.errors++;
    }
    if (shfl_trace() || g_shfl_stats.calls <= 400 ||
        (rc < 0 && rc != SHFL_VERR_NO_MORE_FILES && g_shfl_stats.errors <= 400)) {
        fprintf(stderr, "[vmmdev] shfl %s %s -> rc=%d (%" PRId64 " us)\n", shfl_fn_name(fn),
                log, rc, us);
        if (g_shfl_stats.calls == 400 && !shfl_trace()) {
            fprintf(stderr, "[vmmdev] shfl: further calls are logged only on errors or when "
                    "slow (VMMDEV_TRACE_SHFL=1 logs all)\n");
        }
    }
    if (fn < G_N_ELEMENTS(g_shfl_stats.max_us) && us > g_shfl_stats.max_us[fn]) {
        g_shfl_stats.max_us[fn] = us;
        if (us >= 20000) {          /* the vCPU (and the BQL) waited this long */
            fprintf(stderr, "[vmmdev] shfl slow call: %s %s took %" PRId64 " ms (new max)\n",
                    shfl_fn_name(fn), log, us / 1000);
        }
    }
    return rc;
}
