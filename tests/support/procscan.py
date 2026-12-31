"""Find and signal processes without starting `pkill` or `ps`.

A test that cleans up after itself with `pkill -f DIR` pays for a new process each time (about 15 ms of CPU in a pod; 90 of them in one CI run).
These helpers read /proc instead. Where there is no /proc (macOS) they run the same `pkill` / `ps` the tests ran before, so the answer is the same
on both.

    kill_matching(text, sig)   what `pkill -SIG -f text` does: signal every process (but this one) whose command line contains `text`
    with_environment(item)     pids (not this one) whose environment holds exactly `item` (`NAME=value`), as `ps axeww` shows it
"""
import os
import signal
import subprocess


def _has_proc():
    return os.path.isdir("/proc/self")


def _read(pid, name):
    try:
        with open("/proc/%s/%s" % (pid, name), "rb") as f:
            return f.read()
    except OSError:   # gone, or not ours to read
        return b""


def _pids():
    return [int(n) for n in os.listdir("/proc") if n.isdigit() and int(n) != os.getpid()]


def kill_matching(text, sig=signal.SIGKILL):
    """Signal the processes whose command line contains `text` (a plain string, not a pattern); return how many were signalled."""
    if not _has_proc():
        return int(subprocess.run(["pkill", "-%d" % int(sig), "-f", text], check=False).returncode == 0)
    needle = text.encode()
    hit = 0
    for pid in _pids():
        if needle in _read(pid, "cmdline").replace(b"\0", b" "):
            try:
                os.kill(pid, sig)
                hit += 1
            except OSError:
                pass
    return hit


def with_environment(item):
    """Pids (never this process) whose environment carries `item`, a `NAME=value` string, as one whole entry."""
    if not _has_proc():
        out = subprocess.run(["ps", "axeww", "-o", "pid=,command="], capture_output=True, text=True).stdout
        found = []
        for line in out.splitlines():
            pid, _, rest = line.strip().partition(" ")
            if pid.isdigit() and int(pid) != os.getpid() and item in (rest + " ").split(" "):
                found.append(int(pid))
        return found
    want = item.encode()
    return [pid for pid in _pids() if want in _read(pid, "environ").split(b"\0")]


def stop_at_launch(source, target, wait_for_stop=False):
    """Deliver TERM after the real spawn but before the caller receives its child."""
    text = source.read_text()
    line, = (s for s in text.splitlines() if " = subprocess.Popen(" in s)
    indent = line[:len(line) - len(line.lstrip())]
    launch = """def launch_and_stop(*args, **kwargs):
    child = subprocess.Popen(*args, **kwargs)
"""
    if wait_for_stop:
        launch += """    _, status = os.waitpid(child.pid, os.WUNTRACED)
    if not os.WIFSTOPPED(status):
        raise RuntimeError(status)
    os.kill(child.pid, signal.SIGCONT)
"""
    launch += """    signal.raise_signal(signal.SIGTERM)
    return child
"""
    target.write_text(text.replace(line, "".join(indent + s for s in launch.splitlines(True)) +
                                   line.replace("subprocess.Popen(", "launch_and_stop(")))
    target.chmod(0o755)
    return target
