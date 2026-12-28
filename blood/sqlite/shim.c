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

static struct {
    int loaded;
    int (*open_v2)(const char *, sqlite3 **, int, const char *);
    int (*close)(sqlite3 *);
    const char *(*errmsg)(sqlite3 *);
    int (*prepare_v2)(sqlite3 *, const char *, int, sqlite3_stmt **, const char **);
    int (*bind_text)(sqlite3_stmt *, int, const char *, int, void (*)(void *));
    int (*columns)(sqlite3_stmt *);
    int (*params)(sqlite3_stmt *);
    int (*step)(sqlite3_stmt *);
    int (*busy_timeout)(sqlite3 *, int);
    int (*exec)(sqlite3 *, const char *, int (*)(void *, int, char **, char **), void *, char **);
    const unsigned char *(*col_text)(sqlite3_stmt *, int);
    int (*col_bytes)(sqlite3_stmt *, int);
    int (*finalize)(sqlite3_stmt *);
} S;

typedef struct {
    char *data;
    size_t len;
    size_t cap;
} row_buffer;

static int load_sqlite(char *err, size_t err_cap) {
    if (S.loaded) return 0;
    const char *libs[] = {
        "libsqlite3.so.0", "libsqlite3.so", "/usr/lib/libsqlite3.dylib", "libsqlite3.dylib", NULL
    };
    void *h = NULL;
    for (int i = 0; libs[i] && !h; i++) h = dlopen(libs[i], RTLD_LAZY);
    if (!h) {
        const char *reason = dlerror();
        snprintf(err, err_cap, "cannot load libsqlite3: %s", reason ? reason : "not found");
        return -1;
    }
    struct { void **dst; const char *name; } syms[] = {
        {(void **)&S.open_v2, "sqlite3_open_v2"},
        {(void **)&S.close, "sqlite3_close_v2"},
        {(void **)&S.errmsg, "sqlite3_errmsg"},
        {(void **)&S.prepare_v2, "sqlite3_prepare_v2"},
        {(void **)&S.bind_text, "sqlite3_bind_text"},
        {(void **)&S.columns, "sqlite3_column_count"},
        {(void **)&S.params, "sqlite3_bind_parameter_count"},
        {(void **)&S.step, "sqlite3_step"},
        {(void **)&S.busy_timeout, "sqlite3_busy_timeout"},
        {(void **)&S.exec, "sqlite3_exec"},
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

static int buf_push(row_buffer *b, const unsigned char *data, size_t len) {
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

void reader_take(uint64_t handle, char *dst, size_t cap) {
    if (!handle) return;
    row_buffer *b = (row_buffer *)(uintptr_t)handle;
    if (b->data && dst && b->len) memcpy(dst, b->data, b->len < cap ? b->len : cap);
    free(b->data);
    free(b);
}

typedef struct {
    sqlite3 *db;
    sqlite3_stmt *statement;
    int columns;
    int done;
} reader_cursor;

uint64_t reader_open(const char *path, int32_t timeout_ms, char *err, size_t cap) {
    if (load_sqlite(err, cap) != 0) return 0;
    sqlite3 *db = NULL;
    int rc = S.open_v2(path, &db, SQLITE_OPEN_READONLY | SQLITE_OPEN_URI, NULL);
    if (rc == SQLITE_OK) rc = S.busy_timeout(db, timeout_ms);
    if (rc == SQLITE_OK) rc = S.exec(db, "PRAGMA query_only=1; BEGIN", NULL, NULL, NULL);
    if (rc != SQLITE_OK) {
        snprintf(err, cap, "%s", db ? S.errmsg(db) : "open failed");
        if (db) S.close(db);
        return 0;
    }
    return (uint64_t)(uintptr_t)db;
}

void reader_close(uint64_t handle) {
    S.close((sqlite3 *)(uintptr_t)handle);
}

uint64_t reader_prepare(uint64_t handle, const char *sql, const char *p1, const char *p2,
                        int32_t nparams, int32_t ncols, char *err, size_t cap) {
    sqlite3 *db = (sqlite3 *)(uintptr_t)handle;
    sqlite3_stmt *st = NULL;
    int rc = S.prepare_v2(db, sql, -1, &st, NULL);
    if (rc != SQLITE_OK) {
        snprintf(err, cap, "%s", S.errmsg(db));
        return 0;
    }
    if (!st || nparams < 0 || nparams > 2 || S.params(st) != nparams ||
        ncols <= 0 || S.columns(st) != ncols) {
        snprintf(err, cap, "unexpected parameter or column count");
        if (st) S.finalize(st);
        return 0;
    }
    if (nparams >= 1) rc = S.bind_text(st, 1, p1, -1, SQLITE_TRANSIENT);
    if (rc == SQLITE_OK && nparams == 2) rc = S.bind_text(st, 2, p2, -1, SQLITE_TRANSIENT);
    if (rc != SQLITE_OK) {
        snprintf(err, cap, "%s", S.errmsg(db));
        S.finalize(st);
        return 0;
    }
    reader_cursor *cur = calloc(1, sizeof(*cur));
    if (!cur) {
        snprintf(err, cap, "out of memory");
        S.finalize(st);
        return 0;
    }
    cur->db = db;
    cur->statement = st;
    cur->columns = ncols;
    return (uint64_t)(uintptr_t)cur;
}

void reader_finish(uint64_t handle) {
    reader_cursor *cur = (reader_cursor *)(uintptr_t)handle;
    S.finalize(cur->statement);
    free(cur);
}

int reader_batch(uint64_t handle, uint64_t *out, size_t *len, char *err, size_t cap) {
    reader_cursor *cur = (reader_cursor *)(uintptr_t)handle;
    *out = 0;
    *len = 0;
    if (cur->done) return 0;
    row_buffer *buf = calloc(1, sizeof(*buf));
    if (!buf) {
        snprintf(err, cap, "out of memory");
        return -1;
    }
    while (buf->len < 65536) {
        int rc = S.step(cur->statement);
        if (rc == SQLITE_DONE) {
            cur->done = 1;
            break;
        }
        if (rc != SQLITE_ROW) {
            snprintf(err, cap, "%s", S.errmsg(cur->db));
            goto failed;
        }
        for (int c = 0; c < cur->columns; c++) {
            const unsigned char *v = S.col_text(cur->statement, c);
            int n = S.col_bytes(cur->statement, c);
            if (buf_push(buf, v, (size_t)n) != 0) {
                snprintf(err, cap, "out of memory");
                goto failed;
            }
        }
    }
    if (buf->len) {
        *out = (uint64_t)(uintptr_t)buf;
        *len = buf->len;
    } else {
        free(buf);
    }
    return 0;
failed:
    cur->done = 1;
    free(buf->data);
    free(buf);
    return -1;
}
