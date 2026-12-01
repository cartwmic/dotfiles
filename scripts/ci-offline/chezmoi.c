/* The macOS job's build of scripts/ci-offline/chezmoi: the same guard, without a shell start.

   The macOS pool starts chezmoi more than two thousand times, and each start through the shell script costs one /bin/sh start before the
   exec (5.6 ms of cpu on the macos-15 runner). This does what the script does: drop the lowercase proxy settings, point HTTPS_PROXY and
   HTTP_PROXY at a closed port, clear NO_PROXY, and exec the real chezmoi with the same arguments. The real chezmoi is CI_OFFLINE_REAL_CHEZMOI
   when that names an executable (the macOS job always sets it); otherwise the first chezmoi on PATH that is not in this build's own folder,
   SELF_DIR, given when it is built; otherwise exit 127 with a message.
   Build: cc -O2 -DSELF_DIR='"DIR"' -o DIR/chezmoi scripts/ci-offline/chezmoi.c (the job puts DIR first on PATH). */
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#ifndef SELF_DIR
#error "build with -DSELF_DIR='\"<the folder this build goes in>\"'"
#endif

static char *find_real(void) {
    const char *real = getenv("CI_OFFLINE_REAL_CHEZMOI");
    static char found[PATH_MAX];
    char self[PATH_MAX], here[PATH_MAX];
    if (real != NULL && *real != '\0' && access(real, X_OK) == 0)
        return (char *)real;
    if (realpath(SELF_DIR, self) == NULL)
        self[0] = '\0';
    const char *path = getenv("PATH");
    if (path == NULL)
        return NULL;
    while (*path) {
        const char *end = strchr(path, ':');
        size_t len = end ? (size_t)(end - path) : strlen(path);
        if (len > 0 && len < PATH_MAX - 10) {
            char dir[PATH_MAX];
            memcpy(dir, path, len);
            dir[len] = '\0';
            if (!(realpath(dir, here) != NULL && strcmp(here, self) == 0)) {
                memcpy(found, dir, len);
                memcpy(found + len, "/chezmoi", sizeof "/chezmoi");  /* len < PATH_MAX - 10, so it fits */
                if (access(found, X_OK) == 0)
                    return found;
            }
        }
        if (!end)
            break;
        path = end + 1;
    }
    return NULL;
}

int main(int argc, char **argv) {
    char *real = find_real();
    (void)argc;
    if (real == NULL) {
        fprintf(stderr, "[ci-offline/chezmoi] ERROR: no chezmoi on PATH after %s\n", SELF_DIR);
        return 127;
    }
    unsetenv("https_proxy");
    unsetenv("http_proxy");
    unsetenv("all_proxy");
    unsetenv("ALL_PROXY");
    unsetenv("no_proxy");
    setenv("HTTPS_PROXY", "http://127.0.0.1:1", 1);
    setenv("HTTP_PROXY", "http://127.0.0.1:1", 1);
    setenv("NO_PROXY", "", 1);
    argv[0] = real;
    execv(real, argv);
    perror("[ci-offline/chezmoi] exec");
    return 126;
}
