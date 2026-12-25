/* Thin read-only SQLite3 dlopen shim for decision-measures.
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
#define SQLITE_OPEN_READONLY 0x00000001
#define SQLITE_OPEN_URI 0x00000040
#define SQLITE_TRANSIENT ((void (*)(void *))-1)

typedef int (*fn_open_v2)(const char *, sqlite3 **, int, const char *);
typedef int (*fn_close)(sqlite3 *);
typedef const char *(*fn_errmsg)(sqlite3 *);
typedef int (*fn_prepare_v2)(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
typedef int (*fn_bind_text)(sqlite3_stmt *, int, const char *, int, void (*)(void *));
typedef int (*fn_step)(sqlite3_stmt *);
typedef int (*fn_reset)(sqlite3_stmt *);
typedef int (*fn_clear_bindings)(sqlite3_stmt *);
typedef int (*fn_busy_timeout)(sqlite3 *, int);
typedef const unsigned char *(*fn_column_text)(sqlite3_stmt *, int);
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
    fn_reset reset;
    fn_clear_bindings clear_bindings;
    fn_busy_timeout busy_timeout;
    fn_column_text column_text;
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
    g_api.reset = (fn_reset)dlsym(h, "sqlite3_reset");
    g_api.clear_bindings = (fn_clear_bindings)dlsym(h, "sqlite3_clear_bindings");
    g_api.busy_timeout = (fn_busy_timeout)dlsym(h, "sqlite3_busy_timeout");
    g_api.column_text = (fn_column_text)dlsym(h, "sqlite3_column_text");
    g_api.column_int64 = (fn_column_int64)dlsym(h, "sqlite3_column_int64");
    g_api.finalize = (fn_finalize)dlsym(h, "sqlite3_finalize");
    if (!g_api.open_v2 || !g_api.close || !g_api.errmsg || !g_api.prepare_v2 ||
        !g_api.bind_text || !g_api.step || !g_api.reset || !g_api.clear_bindings ||
        !g_api.busy_timeout || !g_api.column_text || !g_api.column_int64 || !g_api.finalize) {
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

/* Return codes: 0 ok, -1 open error, -2 schema/sql error, -3 buffer overflow */
int dm_sqlite_day_counts(
    const char *path, const char *thread,
    char *out, size_t out_cap, size_t *out_len,
    char *err, size_t err_cap
) {
    sqlite3 *db = NULL;
    if (open_ro(path, &db, err, err_cap) != 0) return -1;
    const char *sql =
        "with t as (select substr(created_at,1,10) d, coalesce(json_extract(payload_json,'$.text'),'') x "
        "from orchestration_v2_projection_messages where thread_id=? and role='user') "
        "select d, sum((x glob 'Coordinator:*' or x glob 'Coordinator,*') and not (x glob 'Coordinator: URGENT:*')) m4, "
        "sum(x glob 'URGENT:*' or x glob 'Coordinator: URGENT:*') m5 from t group by d order by d desc limit 14";
    sqlite3_stmt *st = NULL;
    if (g_api.prepare_v2(db, sql, -1, &st, NULL) != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.bind_text(st, 1, thread, -1, SQLITE_TRANSIENT);
    size_t pos = 0;
    int rc;
    while ((rc = g_api.step(st)) == SQLITE_ROW) {
        const unsigned char *d = g_api.column_text(st, 0);
        int64_t m4 = g_api.column_int64(st, 1);
        int64_t m5 = g_api.column_int64(st, 2);
        int w = snprintf(out + pos, out_cap - pos, "%s\t%lld\t%lld\n",
                         d ? (const char *)d : "", (long long)m4, (long long)m5);
        if (w < 0 || (size_t)w >= out_cap - pos) {
            g_api.finalize(st);
            g_api.close(db);
            snprintf(err, err_cap, "output buffer too small");
            return -3;
        }
        pos += (size_t)w;
    }
    int fin_rc = g_api.finalize(st);
    if (rc != 101 && rc != SQLITE_OK) { /* 101 == SQLITE_DONE */
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    if (fin_rc != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    g_api.close(db);
    *out_len = pos;
    return 0;
}

/* Queries input: lines of "<bare>\t<needle>\n".
 * Output: one byte per query line: '0' thread absent, '1' thread present & answer absent, '2' thread present & answer found. */
int dm_sqlite_look_for_answers(
    const char *path, const char *queries, size_t queries_len,
    char *out, size_t out_cap, size_t *out_len,
    char *err, size_t err_cap
) {
    sqlite3 *db = NULL;
    if (open_ro(path, &db, err, err_cap) != 0) return -1;
    const char *sql =
        "select exists (select 1 from orchestration_v2_projection_messages where thread_id in (?1, ?2)), "
        "exists (select 1 from orchestration_v2_projection_messages where role='user' and thread_id in (?1, ?2) "
        "and instr(json_extract(payload_json,'$.text'), ?3))";
    sqlite3_stmt *st = NULL;
    if (g_api.prepare_v2(db, sql, -1, &st, NULL) != SQLITE_OK) {
        snprintf(err, err_cap, "%s", g_api.errmsg(db));
        g_api.close(db);
        return -2;
    }
    size_t pos = 0;
    size_t i = 0;
    while (i < queries_len) {
        size_t nl = i;
        while (nl < queries_len && queries[nl] != '\n') nl++;
        size_t tab = i;
        while (tab < nl && queries[tab] != '\t') tab++;
        size_t bare_len = tab - i;
        size_t needle_start = (tab < nl) ? (tab + 1) : nl;
        size_t needle_len = nl - needle_start;

        char *mcp_buf = (char *)malloc(bare_len + 5);
        if (!mcp_buf) {
            g_api.finalize(st);
            g_api.close(db);
            snprintf(err, err_cap, "out of memory");
            return -3;
        }
        memcpy(mcp_buf, "mcp:", 4);
        memcpy(mcp_buf + 4, queries + i, bare_len);
        mcp_buf[4 + bare_len] = '\0';

        g_api.bind_text(st, 1, queries + i, (int)bare_len, SQLITE_TRANSIENT);
        g_api.bind_text(st, 2, mcp_buf, (int)(bare_len + 4), SQLITE_TRANSIENT);
        g_api.bind_text(st, 3, queries + needle_start, (int)needle_len, SQLITE_TRANSIENT);
        int rc = g_api.step(st);
        free(mcp_buf);
        if (rc != SQLITE_ROW) {
            snprintf(err, err_cap, "%s", g_api.errmsg(db));
            g_api.finalize(st);
            g_api.close(db);
            return -2;
        }
        int64_t has_thread = g_api.column_int64(st, 0);
        int64_t has_ans = g_api.column_int64(st, 1);
        if (pos >= out_cap) {
            g_api.finalize(st);
            g_api.close(db);
            snprintf(err, err_cap, "output buffer too small");
            return -3;
        }
        out[pos++] = has_thread ? (has_ans ? '2' : '1') : '0';
        g_api.reset(st);
        g_api.clear_bindings(st);
        i = (nl < queries_len) ? (nl + 1) : queries_len;
    }
    g_api.finalize(st);
    g_api.close(db);
    *out_len = pos;
    return 0;
}
