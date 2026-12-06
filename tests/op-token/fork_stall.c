/* Test helper for test_op_read_cached.py, loaded with LD_PRELOAD into the shell under test (Linux only).
 *
 * It holds one chosen fork's child still, right after fork() returns in it, until the test says go. That is the state a
 * just-forked shell is in for a while on a busy machine: its code has not run yet, so it still carries the parent's signal
 * handlers. The test arms it by writing the parent shell's pid into $FORK_STALL_ARM; the next fork by that pid is held. The held
 * child waits for $FORK_STALL_GO to exist. The parent, not the child, writes the child's pid into $FORK_STALL_IN, before fork()
 * returns to the shell: the child may not have been scheduled yet, and if the shell finishes its work and signals the child at
 * once (a finished read does), a child that was to announce itself would be killed before it could. Waiting on files, not on a
 * time, so the stall is the same on a quiet machine as on a loaded one. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

pid_t fork(void)
{
	static pid_t (*real_fork)(void);
	const char *arm = getenv("FORK_STALL_ARM"), *in = getenv("FORK_STALL_IN"), *go = getenv("FORK_STALL_GO");
	int stall = 0;
	pid_t pid;

	if (!real_fork)
		real_fork = (pid_t (*)(void))dlsym(RTLD_NEXT, "fork");
	if (arm && in && go) {
		char buf[32] = "";
		int fd = open(arm, O_RDONLY);
		if (fd >= 0) {
			ssize_t n = read(fd, buf, sizeof buf - 1);
			close(fd);
			if (n > 0 && atoi(buf) == (int)getpid())
				stall = unlink(arm) == 0; /* one fork takes the arm */
		}
	}
	pid = real_fork();
	if (pid > 0 && stall) {
		char line[32];
		int len = snprintf(line, sizeof line, "%d\n", (int)pid);
		int fd = open(in, O_WRONLY | O_CREAT | O_TRUNC, 0600);
		if (fd >= 0) {
			if (write(fd, line, len) < 0)
				_exit(70);
			close(fd);
		}
	}
	if (pid == 0 && stall) {
		struct timespec poll = {0, 1000000};
		while (access(go, F_OK) != 0)
			nanosleep(&poll, NULL);
	}
	return pid;
}
