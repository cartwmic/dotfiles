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


def stop_at_launch(root, command, wait_for_stop=False, first_arg=None, sig=signal.SIGTERM):
    """Signal the caller on return from the selected real Popen, before assignment."""
    hook = root / "launch-hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(f"""
import os, signal, subprocess, sys

def on_return(frame, event, arg):
    if event != "return" or frame.f_code is not subprocess.Popen.__init__.__code__:
        return
    child = frame.f_locals["self"]
    if not child.pid or str(child.args[0]) != {str(command)!r}:
        return
    if {first_arg is not None!r} and child.args[1:2] != [{first_arg!r}]:
        return
    sys.setprofile(None)
    if {wait_for_stop!r}:
        _, status = os.waitpid(child.pid, os.WUNTRACED)
        if not os.WIFSTOPPED(status):
            raise RuntimeError(status)
        os.kill(child.pid, signal.SIGCONT)
    with open({str(hook / "pid")!r}, "w") as out:
        print(child.pid, file=out)
    signal.raise_signal({int(sig)})

sys.setprofile(on_return)
""")
    return {"PYTHONPATH": str(hook)}
