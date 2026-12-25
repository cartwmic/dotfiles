/* Thin read-only SQLite3 dlopen row reader for decision-measures.
 * Opens the database read-only and returns raw rows; all M1-M9 rules live in Blood.
 * Needs no sqlite3-dev headers or static link library on Linux or macOS. */
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct sqlite3 sqlite3;
typedef struct sqlite3_stmt sqlite3_stmt;

#define SQLITE_OK 0
#define SQLITE_ROW 100
#define SQLITE_DONE 101
#define SQLITE_OPEN_READONLY 0x00000001
#define SQLITE_OPEN_URI 0x00000040
#define SQLITE_TRANSIENT ((void (*)(void *))-1)

typedef int (*fn_open_v2)(const char *, sqlite3 **, int, const char *);
typedef int (*fn_close)(sqlite3 *);
typedef const char *(*fn_errmsg)(sqlite3 *);
typedef int (*fn_prepare_v2)(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
typedef int (*fn_bind_text)(sqlite3_stmt *, int, const char *, int, void (*)(void *));
typedef int (*fn_step)(sqlite3_stmt *);
typedef int (*fn_busy_timeout)(sqlite3 *, int);
typedef const unsigned char *(*fn_column_text)(sqlite3_stmt *, int);
typedef int (*fn_column_bytes)(sqlite3_stmt *, int);
typedef int64_t (*fn_column_int64)(sqlite3_stmt *, int);
typedef int (*fn_finalize)(sqlite3_stmt *);

typedef struct {
    void *handle;
    fn_open_v2 open_v2;
    fn_close close;
    fn_errmsg errmsg;
    fn_prepare_v2 prepare_v2;
    fn_bind_text bind_text;
    fn_step step;
    fn_busy_timeout busy_timeout;
    fn_column_text column_text;
    fn_column_bytes column_bytes;
    fn_column_int64 column_int64;
    fn_finalize finalize;
} sqlite_api;

static sqlite_api g_api;
static int g_loaded = 0;

static int load_sqlite(char *err, size_t err_cap) {
    if (g_loaded) return 0;
    const char *names[] = {
        "libsqlite3.so.0",
        "libsqlite3.so",
        "/usr/lib/libsqlite3.dylib",
        "libsqlite3.dylib",
        NULL
    };
    void *h = NULL;
    for (int i = 0; names[i] != NULL; i++) {
        h = dlopen(names[i], RTLD_LAZY);
        if (h) break;
    }
    if (!h) {
        snprintf(err, err_cap, "cannot load libsqlite3: %s", dlerror() ? dlerror() : "not found");
        return -1;
    }
    g_api.handle = h;
    g_api.open_v2 = (fn_open_v2)dlsym(h, "sqlite3_open_v2");
    g_api.close = (fn_close)dlsym(h, "sqlite3_close");
    g_api.errmsg = (fn_errmsg)dlsym(h, "sqlite3_errmsg");
    g_api.prepare_v2 = (fn_prepare_v2)dlsym(h, "sqlite3_prepare_v2");
    g_api.bind_text = (fn_bind_text)dlsym(h, "sqlite3_bind_text");
    g_api.step = (fn_step)dlsym(h, "sqlite3_step");
    g_api.busy_timeout = (fn_busy_timeout)dlsym(h, "sqlite3_busy_timeout");
    g_api.column_text = (fn_column_text)dlsym(h, "sqlite3_column_text");
    g_api.column_bytes = (fn_column_bytes)dlsym(h, "sqlite3_column_bytes");
    g_api.column_int64 = (fn_column_int64)dlsym(h, "sqlite3_column_int64");
    g_api.finalize = (fn_finalize)dlsym(h, "sqlite3_finalize");
    if (!g_api.open_v2 || !g_api.close || !g_api.errmsg || !g_api.prepare_v2 ||
        !g_api.bind_text || !g_api.step || !g_api.busy_timeout ||
        !g_api.column_text || !g_api.column_bytes || !g_api.column_int64 || !g_api.finalize) {
        snprintf(err, err_cap, "missing sqlite3 symbols");
        return -1;
    }
    g_loaded = 1;
    return 0;
}

static int open_ro(const char *path, sqlite3 **out_db, char *err, size_t err_cap) {
    if (load_sqlite(err, err_cap) != 0) return -1;
    size_t n = strlen(path) + 32;
    char *uri = (char *)malloc(n);
    if (!uri) {
        snprintf(err, err_cap, "out of memory");
        return -1;
    }
    snprintf(uri, n, "file:%s?mode=ro", path);
    int rc = g_api.open_v2(uri, out_db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, NULL);
    free(uri);
    if (rc != SQLITE_OK) {
        snprintf(err, err_cap, "%s", (*out_db && g_api.errmsg) ? g_api.errmsg(*out_db) : "open failed");
        if (*out_db) {
            g_api.close(*out_db);
            *out_db = NULL;
        }
        return -1;
    }
    g_api.busy_timeout(*out_db, 5000);
    return 0;
}

static void put_u32_le(unsigned char *dst, uint32_t v) {
    dst[0] = (unsigned char)(v & 0xffu);
    dst[1] = (unsigned char)((v >> 8) & 0xffu);
    dst[2] = (unsigned char)((v >> 16) & 0xffu);
    dst[3] = (unsigned char)((v >> 24) & 0xffu);
}

static void append_field(char *out, size_t out_cap, size_t *pos, int *overflow, const unsigned char *data, size_t len) {
    size_t need = 4u + len;
    if (!*overflow && *pos + need <= out_cap) {
        put_u32_le((unsigned char *)(out + *pos), (uint32_t)len);
        if (len > 0 && data) memcpy(out + *pos + 4u, data, len);
    } else {
        *overflow = 1;
    }
    *pos += need;
}

/* Fetch all user messages (created_at, text) for one thread.
 * Output format: repeated [u32_le created_len][created][u32_le text_len][text].
 * Return codes: 0 ok, -1 open error, -2 schema/sql error, -3 buffer too small (*out_len = required bytes). */
int dm_sqlite_fetch_user_messages(
    const char *path, const char *thread,
    char *out, size_t out_cap, size_t *out_len,
    char *err, size_t err_cap
) {
    sqlite3 *db = NULL;
    if (open_ro(path, &db, err, err_cap) != 0) return -1;
    const char *sql =
        "select coalesce(created_at, ''), coalesce(json_extract(payload_json, '$.text'), '') "
        "from orchestration_v2_projection_messages where thread_id = ? and role = 'user'";
    sqlite3_stmt *st = NULL;
    if (g_api.prepare_v2(db, sql, -1, &st, NULL) != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.bind_text(st, 1, thread, -1, SQLITE_TRANSIENT);
    size_t pos = 0;
    int overflow = 0;
    int rc;
    while ((rc = g_api.step(st)) == SQLITE_ROW) {
        const unsigned char *c = g_api.column_text(st, 0);
        int clen = g_api.column_bytes(st, 0);
        const unsigned char *t = g_api.column_text(st, 1);
        int tlen = g_api.column_bytes(st, 1);
        append_field(out, out_cap, &pos, &overflow, c, clen > 0 ? (size_t)clen : 0u);
        append_field(out, out_cap, &pos, &overflow, t, tlen > 0 ? (size_t)tlen : 0u);
    }
    int fin_rc = g_api.finalize(st);
    if ((rc != SQLITE_DONE && rc != SQLITE_OK) || fin_rc != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.close(db);
    *out_len = pos;
    return overflow ? -3 : 0;
}

/* Fetch thread existence and all user message texts for thread_id in (bare, "mcp:" + bare).
 * Output format: repeated [u32_le text_len][text].
 * Return codes: 0 ok, -1 open error, -2 schema/sql error, -3 buffer too small (*out_len = required bytes). */
int dm_sqlite_fetch_thread_texts(
    const char *path, const char *bare_thread,
    int32_t *exists_out,
    char *out, size_t out_cap, size_t *out_len,
    char *err, size_t err_cap
) {
    sqlite3 *db = NULL;
    if (open_ro(path, &db, err, err_cap) != 0) return -1;

    size_t blen = strlen(bare_thread);
    char *mcp = (char *)malloc(blen + 5u);
    if (!mcp) {
        g_api.close(db);
        snprintf(err, err_cap, "out of memory");
        return -1;
    }
    memcpy(mcp, "mcp:", 4u);
    memcpy(mcp + 4u, bare_thread, blen + 1u);

    const char *sql_exists =
        "select exists (select 1 from orchestration_v2_projection_messages where thread_id in (?1, ?2))";
    sqlite3_stmt *st = NULL;
    if (g_api.prepare_v2(db, sql_exists, -1, &st, NULL) != SQLITE_OK) {
        free(mcp);
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.bind_text(st, 1, bare_thread, (int)blen, SQLITE_TRANSIENT);
    g_api.bind_text(st, 2, mcp, (int)(blen + 4u), SQLITE_TRANSIENT);
    int rc = g_api.step(st);
    if (rc != SQLITE_ROW) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.finalize(st);
        free(mcp);
        g_api.close(db);
        return -2;
    }
    int64_t has_thread = g_api.column_int64(st, 0);
    g_api.finalize(st);
    *exists_out = has_thread ? 1 : 0;
    if (!has_thread) {
        free(mcp);
        g_api.close(db);
        *out_len = 0;
        return 0;
    }

    const char *sql_texts =
        "select coalesce(json_extract(payload_json, '$.text'), '') "
        "from orchestration_v2_projection_messages where role = 'user' and thread_id in (?1, ?2)";
    if (g_api.prepare_v2(db, sql_texts, -1, &st, NULL) != SQLITE_OK) {
        free(mcp);
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.bind_text(st, 1, bare_thread, (int)blen, SQLITE_TRANSIENT);
    g_api.bind_text(st, 2, mcp, (int)(blen + 4u), SQLITE_TRANSIENT);
    size_t pos = 0;
    int overflow = 0;
    while ((rc = g_api.step(st)) == SQLITE_ROW) {
        const unsigned char *t = g_api.column_text(st, 0);
        int tlen = g_api.column_bytes(st, 0);
        append_field(out, out_cap, &pos, &overflow, t, tlen > 0 ? (size_t)tlen : 0u);
    }
    int fin_rc = g_api.finalize(st);
    free(mcp);
    if ((rc != SQLITE_DONE && rc != SQLITE_OK) || fin_rc != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.close(db);
    *out_len = pos;
    return overflow ? -3 : 0;
}
