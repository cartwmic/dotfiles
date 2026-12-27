#include <errno.h>
#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>

int ur_lock_open(const char *path) {
    int fd = open(path, O_CREAT | O_RDWR, 0600);
    if (fd < 0) return -1;
    while (flock(fd, LOCK_EX) < 0) {
        if (errno != EINTR) {
            close(fd);
            return -1;
        }
    }
    return fd;
}

int ur_lock_close(int fd) {
    if (fd < 0) return 0;
    flock(fd, LOCK_UN);
    return close(fd);
}
