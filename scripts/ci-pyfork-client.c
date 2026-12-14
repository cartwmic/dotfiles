/*
 * ci-pyfork-client.c: CI's `python3` shim. It sends a plain `python3 SCRIPT ...` or `python3 -c CODE ...` call to the warm server
 * (ci-pyfork-server.py) and returns that call's exit status. Every other call runs real python3 in this process.
 *
 * Environment:
 *   CI_PY_FORK_REAL_PYTHON  the real python3, which runs every call the server does not take (optional: a suite may scrub its
 *                           environment, so the build bakes the real python3 in, see CI_PY_FORK_REAL_DEFAULT)
 *   CI_PY_FORK_SOCK         the server's socket; unset or unreachable: real python3 runs
 *   CI_PY_FORK_BIN          this shim's path; a worker reports it as sys.executable (optional)
 * Build: cc -O2 -Wall -Wextra -DCI_PY_FORK_REAL_DEFAULT='"/usr/bin/python3"' -o python3 ci-pyfork-client.c
 *        (without the define, a call with no CI_PY_FORK_REAL_PYTHON fails with a message)
 *
 * The server takes a call only when its options are among -I -s -P -u, it is a script file or -c CODE, the environment's PYTHON*
 * variables are ones a worker reproduces, no descriptor above 2 is open (a worker has only the three the client passes), and
 * the call's soft resource limits (LIMITS below) are the server's own. A call with a terminal on descriptor 0, 1 or 2 runs real
 * python3 here: a worker has no session or process group of the job, so it cannot use that terminal as the job does.
 */
#define _GNU_SOURCE
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/uio.h>
#include <sys/resource.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

/* The soft limits a call sends (the server declines a call unless they equal its own: a limit like `ulimit -f` set in this process
 * does not reach a worker). The order is the server's LIMITS in ci-pyfork-server.py. */
static const int LIMITS[] = {RLIMIT_CPU, RLIMIT_FSIZE, RLIMIT_CORE, RLIMIT_NOFILE, RLIMIT_AS, RLIMIT_NPROC};
#define N_LIMITS (sizeof LIMITS / sizeof LIMITS[0])

#ifndef CI_PY_FORK_REAL_DEFAULT
#define CI_PY_FORK_REAL_DEFAULT NULL /* the build's real python3 path; ci-linux.sh passes it with -D */
#endif

static volatile sig_atomic_t worker = 0;

static void forward(int sig) {
    int saved = errno;
    if (worker > 0)
        kill((pid_t)worker, sig);
    errno = saved;
}

/* Replace this process with real python3. argv[0] is the real path: real python3 takes its prefix from argv[0], and the shim's name is on PATH. */
static _Noreturn void run_real(const char *real, char **argv) {
    argv[0] = (char *)real;
    execv(real, argv);
    fprintf(stderr, "ci-pyfork-client: cannot run %s: %s\n", real, strerror(errno));
    _exit(127);
}

static const char *const ALLOWED[] = {"PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED", "PYTHONPATH",
                                      "PYTHONIOENCODING", "PYTHONUTF8", NULL};

static int env_allowed(char **envp) {
    for (char **e = envp; *e; e++) {
        if (strncmp(*e, "PYTHON", 6) != 0)
            continue;
        size_t n = strcspn(*e, "=");
        int known = 0;
        for (const char *const *a = ALLOWED; *a && !known; a++)
            known = strlen(*a) == n && strncmp(*e, *a, n) == 0;
        if (!known)
            return 0;
    }
    return 1;
}

/* Descriptors 0-2 are open and nothing above 2 is (the directory this scan reads is not counted). */
static int only_std_fds(void) {
    for (int fd = 0; fd <= 2; fd++)
        if (fcntl(fd, F_GETFD) == -1)
            return 0;
    DIR *d = opendir("/proc/self/fd");
    if (!d)
        return 0;
    int self = dirfd(d), ok = 1;
    struct dirent *de;
    while ((de = readdir(d)) != NULL) {
        char *end;
        long fd = strtol(de->d_name, &end, 10);
        if (*end != '\0' || de->d_name[0] == '\0')
            continue; /* "." and ".." */
        if (fd > 2 && fd != self) {
            ok = 0;
            break;
        }
    }
    closedir(d);
    return ok;
}

/* Is this a call the server can take? Sets *script to the script path, or NULL for -c. */
static int takes_call(int argc, char **argv, const char **script) {
    for (int i = 1; i < argc; i++) {
        const char *a = argv[i];
        if (!strcmp(a, "-I") || !strcmp(a, "-s") || !strcmp(a, "-P") || !strcmp(a, "-u"))
            continue;
        if (!strcmp(a, "-c")) {
            *script = NULL;
            return i + 1 < argc;
        }
        if (a[0] == '-')
            return 0;
        *script = a;
        return 1;
    }
    return 0; /* no script or command: real python3 reads the script from stdin */
}

static ssize_t read_full(int fd, void *buf, size_t n) {
    size_t got = 0;
    while (got < n) {
        ssize_t r = read(fd, (char *)buf + got, n - got);
        if (r < 0 && errno == EINTR)
            continue;
        if (r <= 0)
            break;
        got += (size_t)r;
    }
    return (ssize_t)got;
}

static unsigned char *put(unsigned char *p, const char *s) {
    size_t n = strlen(s) + 1;
    memcpy(p, s, n);
    return p + n;
}

/* Bit 1 SIGTERM, bit 2 SIGHUP, bit 4 SIGINT: set for each the client ignores. Read before this process installs any handler. */
static uint32_t ignored_mask(void) {
    static const struct {
        int sig;
        uint32_t bit;
    } SIGS[] = {{SIGTERM, 1u}, {SIGHUP, 2u}, {SIGINT, 4u}};
    uint32_t mask = 0;
    for (size_t i = 0; i < sizeof SIGS / sizeof SIGS[0]; i++) {
        struct sigaction sa;
        if (sigaction(SIGS[i].sig, NULL, &sa) == 0 && sa.sa_handler == SIG_IGN)
            mask |= SIGS[i].bit;
    }
    return mask;
}

int main(int argc, char **argv, char **envp) {
    const char *real = getenv("CI_PY_FORK_REAL_PYTHON");
    if (!real || !*real)
        real = CI_PY_FORK_REAL_DEFAULT;
    if (!real || !*real) {
        fputs("ci-pyfork-client: CI_PY_FORK_REAL_PYTHON is not set and no real python3 was built in\n", stderr);
        return 127;
    }
    const char *sock = getenv("CI_PY_FORK_SOCK");
    const char *script = NULL;
    if (!sock || !*sock || !takes_call(argc, argv, &script) || !env_allowed(envp) || !only_std_fds())
        run_real(real, argv);
    if (isatty(0) || isatty(1) || isatty(2))
        run_real(real, argv); /* a terminal: see the header */
    if (getpgrp() == getpid())
        run_real(real, argv); /* started as its own process group (e.g. start_new_session=True): callers use killpg(pid, ...) */
    if (script) {
        struct stat st;
        if (stat(script, &st) != 0 || !S_ISREG(st.st_mode))
            run_real(real, argv); /* a missing or non-file script: real python3 reports it */
    }
    char cwd[PATH_MAX];
    if (!getcwd(cwd, sizeof cwd))
        run_real(real, argv);
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof addr);
    addr.sun_family = AF_UNIX;
    if (strlen(sock) >= sizeof addr.sun_path)
        run_real(real, argv);
    strcpy(addr.sun_path, sock);
    int s = socket(AF_UNIX, SOCK_STREAM, 0);
    if (s < 0)
        run_real(real, argv);
    fcntl(s, F_SETFD, FD_CLOEXEC);
    if (connect(s, (struct sockaddr *)&addr, sizeof addr) != 0)
        run_real(real, argv);

    /* The call: u32 payload length, then u32 argc, u32 envc, u32 ignored signals, N_LIMITS u64 soft limits, and NUL-terminated
     * items (cwd, argv, environment). */
    uint64_t lim[N_LIMITS];
    for (size_t i = 0; i < N_LIMITS; i++) {
        struct rlimit r;
        if (getrlimit(LIMITS[i], &r) != 0)
            run_real(real, argv);
        lim[i] = (uint64_t)r.rlim_cur;
    }
    size_t items = strlen(cwd) + 1;
    for (int i = 0; i < argc; i++)
        items += strlen(argv[i]) + 1;
    uint32_t envc = 0;
    for (char **e = envp; *e; e++) {
        items += strlen(*e) + 1;
        envc++;
    }
    size_t head = 12 + sizeof lim;   /* the payload before the items */
    if (items + head > UINT32_MAX)
        run_real(real, argv);
    size_t payload = head + items, total = 4 + payload;
    unsigned char *buf = malloc(total);
    if (!buf)
        run_real(real, argv);
    uint32_t len = (uint32_t)payload, u_argc = (uint32_t)argc, ignored = ignored_mask();
    memcpy(buf, &len, 4);
    memcpy(buf + 4, &u_argc, 4);
    memcpy(buf + 8, &envc, 4);
    memcpy(buf + 12, &ignored, 4);
    memcpy(buf + 16, lim, sizeof lim);
    unsigned char *p = put(buf + 4 + head, cwd);
    for (int i = 0; i < argc; i++)
        p = put(p, argv[i]);
    for (char **e = envp; *e; e++)
        p = put(p, *e);

    /* The three descriptors ride on the first sendmsg. */
    int fds[3] = {0, 1, 2};
    char control[CMSG_SPACE(sizeof fds)];
    memset(control, 0, sizeof control);
    struct iovec iov;
    struct msghdr msg;
    memset(&msg, 0, sizeof msg);
    msg.msg_control = control;
    msg.msg_controllen = sizeof control;
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(sizeof fds);
    memcpy(CMSG_DATA(c), fds, sizeof fds);
    size_t off = 0;
    while (off < total) {
        iov.iov_base = buf + off;
        iov.iov_len = total - off;
        msg.msg_iov = &iov;
        msg.msg_iovlen = 1;
        ssize_t n = sendmsg(s, &msg, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            run_real(real, argv);
        }
        off += (size_t)n;
        msg.msg_control = NULL;
        msg.msg_controllen = 0;
    }
    free(buf);

    /* The worker's pid, or -1 (declined: nothing was started). Anything else short of a pid also runs real python3. */
    int32_t pid;
    if (read_full(s, &pid, 4) != 4 || pid <= 0)
        run_real(real, argv);

    worker = pid;
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = forward;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    int32_t status;
    if (read_full(s, &status, 4) != 4) {
        fprintf(stderr, "ci-pyfork-client: the server lost worker %d\n", (int)pid);
        return 1;
    }
    close(s);
    if (WIFEXITED(status))
        return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) {
        int sig = WTERMSIG(status);
        signal(sig, SIG_DFL);
        raise(sig);
        return 128 + sig;
    }
    return 1;
}
