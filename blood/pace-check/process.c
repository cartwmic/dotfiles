#include <stdint.h>
#include <stddef.h>
#ifdef __APPLE__
#include <sys/sysctl.h>
#include <sys/types.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

typedef struct {
    struct kinfo_proc *rows;
    size_t count;
    char *args;
    int capacity;
} processes;

static int snapshot(processes *s) {
    int list[] = {CTL_KERN, KERN_PROC, KERN_PROC_UID, getuid()};
    int argmax[] = {CTL_KERN, KERN_ARGMAX};
    size_t size = sizeof(s->capacity);
    if (sysctl(argmax, 2, &s->capacity, &size, NULL, 0) || s->capacity <= 0) return -1;
    if (sysctl(list, 4, NULL, &size, NULL, 0)) return -1;
    size += sizeof(*s->rows) * 16;
    s->args = malloc(s->capacity);
    s->rows = malloc(size);
    if (!s->args || !s->rows || sysctl(list, 4, s->rows, &size, NULL, 0)) return -1;
    s->count = size / sizeof(*s->rows);
    pid_t parent = getpid();
    while (parent > 1) {
        size_t i = 0;
        while (i < s->count && s->rows[i].kp_proc.p_pid != parent) ++i;
        if (i == s->count) break;
        s->rows[i].kp_proc.p_pid = 0;
        parent = s->rows[i].kp_eproc.e_ppid;
    }
    return 0;
}

static int thread_tag(processes *s, pid_t pid, char *tag, size_t cap) {
    int mib[] = {CTL_KERN, KERN_PROCARGS2, pid};
    size_t len = s->capacity;
    if (sysctl(mib, 3, s->args, &len, NULL, 0)) return errno == ESRCH || errno == EINVAL ? 0 : -1;
    int argc;
    if (len < sizeof(argc)) return 0;
    memcpy(&argc, s->args, sizeof(argc));
    char *p = s->args + sizeof(argc), *end = s->args + len;
    while (p < end && *p) ++p;
    while (p < end && !*p) ++p;
    for (int i = 0; i < argc && p < end; ++i) {
        p = memchr(p, 0, end - p);
        if (!p) return 0;
        ++p;
    }
    const char key[] = "T3CODE_THREAD_ID=";
    while (p < end && *p) {
        char *next = memchr(p, 0, end - p);
        if (!next) return 0;
        if (next - p >= (ptrdiff_t)sizeof(key) && !memcmp(p, key, sizeof(key)-1)) {
            p += sizeof(key)-1;
            if ((size_t)(next - p) >= cap) return -1;
            memcpy(tag, p, next - p + 1);
            return pid;
        }
        p = next + 1;
    }
    return 0;
}
#endif

int32_t pace_next_tag(uint64_t *handle, char *tag, size_t cap) {
#ifdef __APPLE__
    processes *s = (processes *)(uintptr_t)*handle;
    if (!s) {
        s = calloc(1, sizeof(*s));
        if (!s) return -1;
        if (snapshot(s)) {
            free(s->rows);
            free(s->args);
            free(s);
            return -1;
        }
        *handle = (uintptr_t)s;
    }
    while (s->count) {
        pid_t pid = s->rows[--s->count].kp_proc.p_pid;
        if (pid <= 1) continue;
        int result = thread_tag(s, pid, tag, cap);
        if (result) return result;
    }
    free(s->rows);
    free(s->args);
    free(s);
    *handle = 0;
    return 0;
#else
    return -1;
#endif
}
