/* Minimal read-only SQLite3 dlopen query runner for decision-measures.
 * Runs any read-only SELECT with 1-2 text params and packs columns as [u32_le len][bytes]. */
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
#define SQLITE_OPEN_RO_URI 0x00000041
#define SQLITE_TRANSIENT ((void (*)(void *))-1)

static struct {
    int loaded;
    int (*open_v2)(const char *, sqlite3 **, int, const char *);
    int (*close)(sqlite3 *);
    const char *(*errmsg)(sqlite3 *);
    int (*prepare_v2)(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
    int (*bind_text)(sqlite3_stmt *, int, const char *, int, void (*)(void *));
    int (*step)(sqlite3_stmt *);
    int (*busy_timeout)(sqlite3 *, int);
    const unsigned char *(*col_text)(sqlite3_stmt *, int);
    int (*col_bytes)(sqlite3_stmt *, int);
    int (*finalize)(sqlite3_stmt *);
} S;

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} dm_buf;

static int load_sqlite(char *err, size_t err_cap) {
    if (S.loaded) return 0;
    const char *libs[] = {
        "libsqlite3.so.0", "libsqlite3.so", "/usr/lib/libsqlite3.dylib", "libsqlite3.dylib", NULL
    };
    void *h = NULL;
    for (int i = 0; libs[i] && !h; i++) h = dlopen(libs[i], RTLD_LAZY);
    if (!h) {
        snprintf(err, err_cap, "cannot load libsqlite3: %s", dlerror() ? dlerror() : "not found");
        return -1;
    }
    struct { void **dst; const char *name; } syms[] = {
        {(void **)&S.open_v2, "sqlite3_open_v2"},
        {(void **)&S.close, "sqlite3_close"},
        {(void **)&S.errmsg, "sqlite3_errmsg"},
        {(void **)&S.prepare_v2, "sqlite3_prepare_v2"},
        {(void **)&S.bind_text, "sqlite3_bind_text"},
        {(void **)&S.step, "sqlite3_step"},
        {(void **)&S.busy_timeout, "sqlite3_busy_timeout"},
        {(void **)&S.col_text, "sqlite3_column_text"},
        {(void **)&S.col_bytes, "sqlite3_column_bytes"},
        {(void **)&S.finalize, "sqlite3_finalize"},
    };
    for (size_t i = 0; i < sizeof(syms) / sizeof(syms[0]); i++) {
        *syms[i].dst = dlsym(h, syms[i].name);
        if (!*syms[i].dst) {
            snprintf(err, err_cap, "missing sqlite3 symbol: %s", syms[i].name);
            return -1;
        }
    }
    S.loaded = 1;
    return 0;
}

static int buf_push(dm_buf *b, const unsigned char *data, size_t len) {
    if (len > UINT32_MAX || b->len > SIZE_MAX - 4u - len) return -1;
    size_t need = b->len + 4u + len;
    if (need > b->cap) {
        size_t ncap = b->cap ? b->cap : 65536u;
        while (ncap < need) ncap = ncap > SIZE_MAX / 2u ? need : ncap * 2u;
        char *p = realloc(b->data, ncap);
        if (!p) return -1;
        b->data = p;
        b->cap = ncap;
    }
    unsigned char *dst = (unsigned char *)(b->data + b->len);
    for (int k = 0; k < 4; k++) dst[k] = (unsigned char)((len >> (8 * k)) & 0xffu);
    if (len > 0 && data) memcpy(dst + 4u, data, len);
    b->len = need;
    return 0;
}

void dm_buf_take(uint64_t handle, char *dst, size_t cap) {
    if (!handle) return;
    dm_buf *b = (dm_buf *)(uintptr_t)handle;
    if (b->data && dst && b->len) memcpy(dst, b->data, b->len < cap ? b->len : cap);
    free(b->data);
    free(b);
}

/* Return codes: 0 ok, -1 open/oom error, -2 schema/sql error. */
int dm_sqlite_query(
    const char *path, const char *sql, const char *p1, const char *p2,
    int32_t nparams, int32_t ncols, uint64_t *handle_out, size_t *out_len,
    char *err, size_t err_cap
) {
    *handle_out = 0u;
    *out_len = 0u;
    if (load_sqlite(err, err_cap) != 0) return -1;
    size_t ulen = strlen(path) + 16u;
    char *uri = malloc(ulen);
    if (!uri) {
        snprintf(err, err_cap, "out of memory");
        return -1;
    }
    snprintf(uri, ulen, "file:%s?mode=ro", path);
    sqlite3 *db = NULL;
    int rc = S.open_v2(uri, &db, SQLITE_OPEN_RO_URI, NULL);
    free(uri);
    if (rc != SQLITE_OK) {
        snprintf(err, err_cap, "%s", db ? S.errmsg(db) : "open failed");
        if (db) S.close(db);
        return -1;
    }
    S.busy_timeout(db, 5000);
    sqlite3_stmt *st = NULL;
    if (S.prepare_v2(db, sql, -1, &st, NULL) != SQLITE_OK) {
        snprintf(err, err_cap, "%s", S.errmsg(db));
        S.close(db);
        return -2;
    }
    if (nparams >= 1) S.bind_text(st, 1, p1, -1, SQLITE_TRANSIENT);
    if (nparams >= 2) S.bind_text(st, 2, p2, -1, SQLITE_TRANSIENT);
    dm_buf *buf = calloc(1u, sizeof(dm_buf));
    if (!buf) {
        S.finalize(st);
        S.close(db);
        snprintf(err, err_cap, "out of memory");
        return -1;
    }
    int oom = 0;
    while ((rc = S.step(st)) == SQLITE_ROW && !oom) {
        for (int c = 0; c < ncols; c++) {
            const unsigned char *v = S.col_text(st, c);
            int n = S.col_bytes(st, c);
            if (buf_push(buf, v, n > 0 ? (size_t)n : 0u) != 0) {
                oom = 1;
                break;
            }
        }
    }
    int fin = S.finalize(st);
    if (oom) {
        free(buf->data);
        free(buf);
        S.close(db);
        snprintf(err, err_cap, "out of memory");
        return -1;
    }
    if ((rc != SQLITE_DONE && rc != SQLITE_OK) || fin != SQLITE_OK) {
        free(buf->data);
        free(buf);
        snprintf(err, err_cap, "%s", S.errmsg(db));
        S.close(db);
        return -2;
    }
    S.close(db);
    if (!buf->len) {
        free(buf->data);
        free(buf);
        return 0;
    }
    *handle_out = (uint64_t)(uintptr_t)buf;
    *out_len = buf->len;
    return 0;
}
