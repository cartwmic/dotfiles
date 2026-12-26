"""Black-box tests for dot_local/bin/executable_prior-art-clone.

The real command runs with a stub `git` (PRIOR_ART_GIT) that writes a known number of MiB, so no network is needed. Each test drives the command the way an
agent does (`prior-art-clone URL -- CMD`) and reads what is left on disk and in the log afterwards.

The RED controls run a copy of the command with one protection cut out (the delete, the cap, the signal handler) and assert the failure the protection
prevents, so each test is shown to bite.

    python3 -m unittest discover -s tests/prior-art-clone -v
"""
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
from fake_clock import FakeClock, Hold  # noqa: E402

SCRIPT = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_prior-art-clone"

STUB_DU = """#!/bin/sh
# Records how it was started, can be slow, then does the real du.
awk '{print $19}' /proc/self/stat > "$STUB_DIR/du_nice"
command -v ionice >/dev/null 2>&1 && ionice -p $$ > "$STUB_DIR/du_ionice"
sleep "${STUB_DU_SLEEP:-0}"
# STUB_DU_HANG_ON=N: the Nth read never ends.
n=$(cat "$STUB_DIR/du_calls" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$STUB_DIR/du_calls"
if [ "$n" = "${STUB_DU_HANG_ON:-0}" ]; then exec tail -f /dev/null; fi
exec du "$@"
"""

# Sends SIGTERM to itself at every step of a run's end that a signal could cut short: the first time signals are set to be ignored (an older shape of the
# cleanup), every time signals are blocked, every size read and the start of the delete, all only after CMD has said it is done by creating $STUB_DIR/arm.
SIGNALS_THROUGHOUT_THE_END = (
    "real_sig, real_mask, real_bytes, real_remove = signal.signal, signal.pthread_sigmask, mod.SizeWatch.bytes, mod.remove_folder\n"
    "sent = []\n"
    "def armed():\n"
    "    return os.path.exists(os.environ['STUB_DIR'] + '/arm')\n"
    "def sig(n, h):\n"
    "    if h == signal.SIG_IGN and armed() and not sent:\n"
    "        sent.append(1)\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return real_sig(n, h)\n"
    "def mask(how, s):\n"
    "    if how == signal.SIG_BLOCK and armed():\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return real_mask(how, s)\n"
    "def read(self):\n"
    "    if armed():\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return real_bytes(self)\n"
    "def remove(*a):\n"
    "    if armed():\n"
    "        os.kill(os.getpid(), signal.SIGTERM)\n"
    "    return real_remove(*a)\n"
    "signal.signal, signal.pthread_sigmask, mod.SizeWatch.bytes, mod.remove_folder = sig, mask, read, remove\n"
)

DU_PROBE = """#!/bin/sh
# Once CMD has left a background process (its pid is in bgpid), records that process's state at each read: a letter while it lives, gone when it is not there.
# A killed process still needs a moment to end, and shows R or D until then. So this waits for the end (gone, or Z: a zombie awaits its reaper) and records
# another letter only when the process lives on. STUB_DU_WAIT is a hang guard in seconds.
state() { awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || echo gone; }
pid=$(cat "$STUB_DIR/bgpid" 2>/dev/null)
if [ -n "$pid" ]; then
  end=$(($(date +%s) + ${STUB_DU_WAIT:-30}))
  while sees=$(state); [ "$sees" != gone ] && [ "$sees" != Z ] && [ "$(date +%s)" -lt "$end" ]; do sleep 0.05; done
  echo "$sees" >> "$STUB_DIR/du_sees"
fi
exec du "$@"
"""

STUB_GIT = """#!/bin/sh
# git clone --quiet --depth 1 --single-branch --no-tags -- URL DEST
[ "$1" = clone ] || exit 64
for dest; do :; done
echo "$dest" >> "$STUB_DIR/calls"
echo $$ > "$STUB_DIR/pid"
if [ "$STUB_MODE" = fail ]; then echo "fatal: repository not found" >&2; exit 128; fi
mkdir -p "$dest"
dd if=/dev/zero of="$dest/blob" bs=1048576 count="${STUB_MIB:-1}" 2>/dev/null
if [ "$STUB_MODE" = hang ]; then exec sleep infinity; fi
"""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def kill(pid, sig=signal.SIGKILL):
    """Stop `pid`, which may already have exited: a check first leaves a gap for it to exit in."""
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


class Harness(unittest.TestCase):
    """A scratch temp directory, a stub git and helpers to run the command."""

    script = SCRIPT

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="pac-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, True)
        self.tmp = self.root / "tmp"
        self.tmp.mkdir()
        self.stub = self.root / "stub"
        self.stub.mkdir()
        self.log = self.root / "state" / "prior-art.jsonl"
        git = self.root / "git"
        git.write_text(STUB_GIT)
        git.chmod(0o755)
        self.du = self.root / "du"
        self.du.write_text(STUB_DU)
        self.du.chmod(0o755)
        self.env = dict(os.environ, TMPDIR=str(self.tmp), PRIOR_ART_GIT=str(git), PRIOR_ART_LOG=str(self.log), PRIOR_ART_POLL_SECONDS="0.05",
                        STUB_DIR=str(self.stub))
        for name in ("PRIOR_ART_CAP_MIB", "STUB_MODE", "STUB_MIB"):
            self.env.pop(name, None)
        self.clock = FakeClock(self.root, self.env, start=int(time.time()), python=True)
        self.addCleanup(self.clock.close)

    def start(self, args, **env):
        return subprocess.Popen([sys.executable, str(self.script), *args], env=dict(self.env, **env), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def run_to_end(self, args, **env):
        proc = self.start(args, **env)
        out, err = proc.communicate(timeout=60)
        return proc.returncode, out, err

    def folders(self):
        return sorted(p.name for p in self.tmp.iterdir())

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def folder_from(self, err):
        line = next(l for l in err.splitlines() if l.startswith("prior-art-clone: folder "))
        return Path(line.split()[2])

    def wait_until_running(self, proc):
        """Block until CMD has started: it prints its pid on stdout. Returns (folder, cmd pid)."""
        first = proc.stderr.readline()
        folder = self.folder_from(first)
        return folder, int(proc.stdout.readline())


    def run_for_virtual_seconds(self, seconds, **env):
        """Step FakeClock deterministically after CMD starts until `seconds` of virtual time elapse, then let CMD exit before resuming."""
        started = self.root / "cmd.started"
        done = self.root / "cmd.done"
        cmd_pid_file = self.root / "cmd.pid"
        hold = Hold(self.root / "cmd.hold")
        self.addCleanup(hold.close)
        self.clock.pause()
        self.addCleanup(self.clock.resume)
        proc = self.start(["file:///x/one", "--", "sh", "-c", f"echo $$ > {cmd_pid_file}; : > {started}; {hold.cmd}; : > {done}"], **env)
        try:
            end = time.monotonic() + 30
            seen = 0
            while not started.exists() and proc.poll() is None and time.monotonic() < end:  # safety-deadline: hang guard waiting for CMD start
                cur = self.clock.sleep_count()
                if cur > seen:
                    self.clock.tick(cur - seen)
                    seen = cur
                time.sleep(0.005)
            if not started.exists():
                raise AssertionError("CMD never started before deadline")
            cmd_pid = int(cmd_pid_file.read_text().strip())
            t0 = self.clock.now_ms()
            want_ms = int(round(seconds * 1000))
            while self.clock.now_ms() - t0 < want_ms and proc.poll() is None and time.monotonic() < end:  # safety-deadline: hang guard stepping virtual clock
                # Wait for the child to reach its paused sleep before ticking, so we never buffer unread ticks.
                cur = self.clock.sleep_count()
                if cur > seen:
                    self.clock.tick(cur - seen)
                    seen = cur
                else:
                    time.sleep(0.002)
            elapsed_ms = self.clock.now_ms() - t0
            if elapsed_ms < want_ms:
                raise AssertionError(f"virtual clock only advanced {elapsed_ms}ms after CMD start, expected >= {want_ms}ms")
            # Release CMD and wait until CMD has exited (zombie or gone) while the clock is still paused,
            # so resuming the clock cannot race ahead into an extra du walk before CMD terminates.
            hold.release()

            def _cmd_exited():
                if not done.exists():
                    return False
                stat_p = Path(f"/proc/{cmd_pid}/stat")
                if stat_p.exists():
                    try:
                        return ") Z " in stat_p.read_text()
                    except OSError:
                        return True
                return not alive(cmd_pid) or not Path("/proc").exists()

            exit_end = time.monotonic() + 10
            while not _cmd_exited() and proc.poll() is None and time.monotonic() < exit_end:  # safety-deadline: wait for released CMD to exit
                time.sleep(0.002)
            if not _cmd_exited() and proc.poll() is None:
                raise AssertionError("CMD did not exit after Hold.release()")
        finally:
            hold.release()
            self.clock.resume()
        out, err = proc.communicate(timeout=30)
        return proc.returncode, out, err

    def signal_inside_the_wait(self):
        """Popen.wait(timeout) takes an internal lock, and a stop signal that raises inside it leaves the lock held, so the later wait for the group hung for
        good (about 1 run in 100 under load). The patch triggers SIGTERM deterministically on the first wait poll (inside Lock.acquire if Popen._wait is used,
        or inside os.waitpid for the non-locking implementation), and marks `$STUB_DIR/deadlocked` if a second acquire blocks on the leaked lock.
        Returns (CompletedProcess_or_None, deadlocked_bool)."""
        patch = (
            "import os, signal, subprocess, threading\n"
            "fired = [False]\n"
            "cmd_pid = [None]\n"
            "deadlocked_path = os.environ['STUB_DIR'] + '/deadlocked'\n"
            "class Lock:\n"
            "    def __init__(self): self.inner = threading.Lock()\n"
            "    def acquire(self, *a, **k):\n"
            "        if not self.inner.acquire(blocking=False):\n"
            "            open(deadlocked_path, 'w').write('1')\n"
            "            return self.inner.acquire(*a, **k)  # genuinely deadlocks on the leaked lock\n"
            "        if not fired[0]:\n"
            "            fired[0] = True\n"
            "            os.kill(os.getpid(), signal.SIGTERM)  # raises out of acquire() while lock is held\n"
            "        return True\n"
            "    def release(self): self.inner.release()\n"
            "    def __enter__(self): self.acquire(); return self\n"
            "    def __exit__(self, *exc): self.release()\n"
            "real_exec = subprocess.Popen._execute_child\n"
            "def start(self, args, *a, **k):\n"
            "    real_exec(self, args, *a, **k)\n"
            "    if args[0] == 'sh':\n"
            "        cmd_pid[0] = self.pid\n"
            "        open(os.environ['STUB_DIR'] + '/cmdpid', 'w').write(str(self.pid))\n"
            "        self._waitpid_lock = Lock()\n"
            "subprocess.Popen._execute_child = start\n"
            "real_waitpid = os.waitpid\n"
            "def hook_waitpid(pid, opts):\n"
            "    res = real_waitpid(pid, opts)\n"
            "    if cmd_pid[0] and pid == cmd_pid[0] and (opts & os.WNOHANG) and not fired[0]:\n"
            "        fired[0] = True\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return res\n"
            "os.waitpid = hook_waitpid\n"
            "# Python 3.15 waits on a pidfd or kqueue and never takes the lock while CMD lives; turn that off so the lock path is the one under test\n"
            "subprocess._CAN_USE_PIDFD_OPEN = subprocess._CAN_USE_KQUEUE = False\n"
        )
        deadlocked = self.stub / "deadlocked"
        driver = (
            "import importlib.machinery, importlib.util, os, signal, sys\n"
            f"{patch}\n"
            "loader = importlib.machinery.SourceFileLoader('pac', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('pac', loader))\n"
            "loader.exec_module(mod)\n"
            "sys.exit(mod.main(sys.argv[2:]))\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", driver, str(self.script), "file:///x/one", "--", "sh", "-c", "exec tail -f /dev/null >/dev/null 2>&1"],
            env=dict(self.env, STUB_MIB="0"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            end = time.monotonic() + 20
            while proc.poll() is None and not deadlocked.exists() and time.monotonic() < end:  # safety-deadline: hang guard for signal_inside_the_wait
                time.sleep(0.01)
            if deadlocked.exists():
                proc.kill()
                proc.communicate(timeout=10)
                return None, True
            if proc.poll() is None:
                proc.kill()
                proc.communicate(timeout=10)
                raise AssertionError("signal_inside_the_wait neither exited nor recorded deadlock")
            out, err = proc.communicate(timeout=10)
            return subprocess.CompletedProcess(proc.args, proc.returncode, out, err), False
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            cmdpid = self.stub / "cmdpid"
            if cmdpid.exists():
                kill(int(cmdpid.read_text()))

    def signal_during_kill_group(self):
        """Runs the real main() on a CMD that stays running while the size read fails in a way nobody planned for (so no signal has set the closing flag), with
        os.killpg wrapped to send SIGTERM to itself right after it has stopped CMD's group, and lists the steps taken ('wait:NAME' is a finished wait for
        process NAME): the wait for CMD that follows the stop must still happen."""
        driver = (
            "import importlib.machinery, importlib.util, os, signal, subprocess, sys\n"
            "loader = importlib.machinery.SourceFileLoader('pac', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('pac', loader))\n"
            "loader.exec_module(mod)\n"
            "events = []\n"
            "real_killpg, real_wait = os.killpg, subprocess.Popen.wait\n"
            "def killpg(*a):\n"
            "    events.append('killpg')\n"
            "    real_killpg(*a)\n"
            "    if os.path.exists(os.environ['STUB_DIR'] + '/arm'):\n"
            "        os.kill(os.getpid(), signal.SIGTERM)\n"
            "def wait(self, *a, **k):\n"
            "    r = real_wait(self, *a, **k)\n"
            "    events.append('wait:' + os.path.basename(self.args[0]))\n"
            "    return r\n"
            "os.killpg, subprocess.Popen.wait = killpg, wait\n"
            "real_bytes = mod.SizeWatch.bytes\n"
            "def read(self):\n"
            "    if os.path.exists(os.environ['STUB_DIR'] + '/arm'):\n"
            "        raise RuntimeError('a size read nobody planned for')\n"
            "    return real_bytes(self)\n"
            "mod.SizeWatch.bytes = read\n"
            "try:\n"
            "    mod.main(sys.argv[2:])\n"
            "except BaseException:\n"
            "    pass\n"
            "print(' '.join(events))\n"
        )
        done = subprocess.run([sys.executable, "-c", driver, str(self.script), "file:///x/one", "--", "sh", "-c",
                               'touch "$STUB_DIR/arm"; exec tail -f /dev/null'],
                              env=dict(self.env, STUB_MIB="0"), text=True, capture_output=True, timeout=60)
        return done.stdout.split()

    def run_capped_with_stderr_closed(self):
        """A capped run whose stderr has no reader at all: every line the command says fails with a broken pipe."""
        reader, writer = os.pipe()
        os.close(reader)
        self.addCleanup(os.close, writer)
        return subprocess.run([sys.executable, str(self.script), "file:///x/one", "--", "true"], env=dict(self.env, STUB_MIB="3", PRIOR_ART_CAP_MIB="1"),
                              stderr=writer, timeout=60).returncode

    def run_with_one_unlockable_sibling_first(self):
        """CMD leaves an unreadable directory `aa` and a plain one `zz` side by side. Directory listings come sorted and the unlock takes the last one first, so
        `zz` is handled first, and listing it is made to fail. `aa` still has to be unlocked, or the delete fails on it. Returns how many folders are left."""
        patch = ("real_scandir = os.scandir\n"
                 "class Listing:\n"
                 "    def __init__(self, entries):\n"
                 "        self.entries = entries\n"
                 "    def __enter__(self):\n"
                 "        return iter(self.entries)\n"
                 "    def __exit__(self, *a):\n"
                 "        return False\n"
                 "def scandir(path):\n"
                 "    if not isinstance(path, str):\n"
                 "        return real_scandir(path)\n"
                 "    if os.path.basename(path) == 'zz':\n"
                 "        raise PermissionError(1, 'no')\n"
                 "    with real_scandir(path) as entries:\n"
                 "        return Listing(sorted(entries, key=lambda e: e.name))\n"
                 "os.scandir = scandir\n")
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+rwx", str(self.tmp)])
        self.run_patched(patch, ["file:///x/one", "--", "sh", "-c", "mkdir aa zz; touch aa/f; chmod 000 aa"], STUB_MIB="0")
        return len(self.folders())

    def run_with_a_second_signal_as_the_group_is_stopped(self):
        """CMD (which stays running) says it is ready; the next size read sends the first SIGTERM; the second lands just as the stop of CMD's group begins.
        Returns CMD's pid."""
        patch = ("real_bytes, real_kill = mod.SizeWatch.bytes, mod.kill_group\n"
                 "first = []\n"
                 "def armed():\n"
                 "    return os.path.exists(os.environ['STUB_DIR'] + '/arm')\n"
                 "def read(self):\n"
                 "    if armed() and not first:\n"
                 "        first.append(1)\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "    return real_bytes(self)\n"
                 "def kill_group(proc):\n"
                 "    if armed():\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "    return real_kill(proc)\n"
                 "mod.SizeWatch.bytes, mod.kill_group = read, kill_group\n")
        self.done = self.run_patched(patch, ["file:///x/one", "--", "sh", "-c", 'echo $$ > "$STUB_DIR/cmdpid"; touch "$STUB_DIR/arm"; exec tail -f /dev/null >/dev/null 2>&1'])
        pid = int((self.stub / "cmdpid").read_text())
        self.addCleanup(kill, pid)
        return pid

    def run_with_a_signal_as_a_capped_run_is_stopped(self):
        """CMD says it is ready (before it writes, so the signal cannot be skipped by the cap tripping first), writes past the cap and stays running; the first signal lands just as the stop of CMD's group begins. Returns CMD's pid."""
        patch = ("real_kill = mod.kill_group\n"
                 "def kill_group(proc):\n"
                 "    if os.path.exists(os.environ['STUB_DIR'] + '/arm'):\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "    return real_kill(proc)\n"
                 "mod.kill_group = kill_group\n")
        cmd = 'echo $$ > "$STUB_DIR/cmdpid"; touch "$STUB_DIR/arm"; dd if=/dev/zero of=big bs=1048576 count=3 2>/dev/null; exec tail -f /dev/null >/dev/null 2>&1'
        self.done = self.run_patched(patch, ["file:///x/one", "--", "sh", "-c", cmd], STUB_MIB="0", PRIOR_ART_CAP_MIB="1")
        pid = int((self.stub / "cmdpid").read_text())
        self.addCleanup(kill, pid)
        return pid

    def run_with_an_unlockable_parent(self):
        """CMD leaves a directory `zz` that can be read but whose permission reset is made to fail, with an unreadable directory inside it. The unlock must still
        reach the inner one, or the delete fails on it. Returns how many folders are left."""
        patch = ("real_chmod = os.chmod\n"
                 "def chmod(path, mode, **k):\n"
                 "    if os.path.basename(path) == 'zz':\n"
                 "        raise PermissionError(1, 'no')\n"
                 "    return real_chmod(path, mode, **k)\n"
                 "os.chmod = chmod\n")
        self.addCleanup(subprocess.run, ["chmod", "-R", "u+rwx", str(self.tmp)])
        self.run_patched(patch, ["file:///x/one", "--", "sh", "-c", "mkdir -p zz/inner; touch zz/inner/f; chmod 000 zz/inner"], STUB_MIB="0")
        return len(self.folders())

    def run_patched(self, patch, args, timeout=60, **env):
        """Runs the real main() after `patch` (Python source; `mod` is the loaded command, `os`, `signal` and `sys` are imported) has changed something it uses.
        Returns the finished process, with its output as bytes."""
        driver = (
            "import importlib.machinery, importlib.util, os, signal, sys\n"
            "loader = importlib.machinery.SourceFileLoader('pac', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('pac', loader))\n"
            "loader.exec_module(mod)\n" + patch + "\nsys.exit(mod.main(sys.argv[2:]))\n"
        )
        return subprocess.run([sys.executable, "-c", driver, str(self.script), *args], env=dict(self.env, **env), capture_output=True, timeout=timeout)

    def signal_during_mkdtemp(self):
        """Runs the real main() with tempfile.mkdtemp wrapped to send SIGTERM to itself right after it has made the folder, the gap the handlers must cover."""
        driver = (
            "import importlib.machinery, importlib.util, os, signal, sys, tempfile\n"
            "loader = importlib.machinery.SourceFileLoader('pac', sys.argv[1])\n"
            "mod = importlib.util.module_from_spec(importlib.util.spec_from_loader('pac', loader))\n"
            "loader.exec_module(mod)\n"
            "real = tempfile.mkdtemp\n"
            "def mkdtemp(*a, **k):\n"
            "    made = real(*a, **k)\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    return made\n"
            "tempfile.mkdtemp = mkdtemp\n"
            "sys.exit(mod.main(sys.argv[2:]))\n"
        )
        done = subprocess.run([sys.executable, "-c", driver, str(self.script), "file:///x/one", "--", "true"], env=self.env, text=True, capture_output=True,
                              timeout=60)
        return done.returncode


class Kill(unittest.TestCase):
    """The cleanup the tests below share."""

    def test_a_live_process_is_stopped(self):
        proc = subprocess.Popen(["tail", "-f", "/dev/null"])
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        kill(proc.pid)
        self.assertEqual(proc.wait(timeout=60), -signal.SIGKILL)

    def test_a_process_that_is_gone_is_not_an_error(self):
        kill(2**31 - 1)  # above every system's highest pid

    def test_any_other_error_still_raises(self):
        with self.assertRaises(OSError) as raised:
            kill(os.getpid(), 999)  # no system has this signal, so nothing is sent
        self.assertEqual(raised.exception.errno, errno.EINVAL)


class PriorArtClone(Harness):
    # --- a run that ends by itself

    def test_folder_exists_during_the_run_and_is_gone_after(self):
        code, out, err = self.run_to_end(["file:///x/one.git", "--", "sh", "-c", 'test -f one/blob && pwd && echo "$PRIOR_ART_DIR"'])
        folder = self.folder_from(err)
        self.assertEqual((code, out.split()), (0, [str(folder), str(folder)]))
        self.assertEqual(self.folders(), [])
        self.assertFalse(folder.exists())
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["exit"], rec["capped"], rec["cleaned"]), ("ok", 0, False, True))
        self.assertGreaterEqual(rec["bytes"], 1024 * 1024)

    def test_command_failure_passes_its_exit_status_and_still_cleans_up(self):
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "exit 7"])
        self.assertEqual(code, 7)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["exit"], rec["cleaned"]), ("cmd-failed", 7, True))

    def test_clone_failure_stops_the_run_and_cleans_up(self):
        code, _out, err = self.run_to_end(["file:///x/one", "file:///x/two", "--", "true"], STUB_MODE="fail")
        self.assertEqual(code, 1)
        self.assertIn("could not clone file:///x/one", err)
        self.assertEqual(self.folders(), [])
        self.assertEqual(len((self.stub / "calls").read_text().splitlines()), 1)  # the second clone was never tried
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"]), ("clone-failed", True))

    def test_two_clones_with_the_same_name_do_not_collide_and_credentials_stay_out_of_the_log(self):
        code, out, _err = self.run_to_end(["https://user:secret@example.com/a/repo.git", "https://example.com/b/repo", "--", "ls"])
        self.assertEqual((code, out.split()), (0, ["repo", "repo-2"]))
        (rec,) = self.records()
        self.assertEqual(rec["repos"], ["https://example.com/a/repo.git", "https://example.com/b/repo"])
        self.assertNotIn("secret", self.log.read_text())

    def test_usage_error_is_refused_and_logged(self):
        for args in ([], ["file:///x/one"], ["--", "true"], ["file:///x/one", "--"], ["--upload-pack=evil", "--", "true"]):
            with self.subTest(args=args):
                code, _out, err = self.run_to_end(args)
                self.assertEqual(code, 2)
                self.assertIn("usage: prior-art-clone", err)
        self.assertEqual([r["outcome"] for r in self.records()], ["usage"] * 5)
        self.assertEqual(self.folders(), [])

    # --- a run that is interrupted

    def interrupted(self, sig):
        proc = self.start(["file:///x/one", "--", "sh", "-c", "echo $$; exec tail -f /dev/null"])
        folder, cmd_pid = self.wait_until_running(proc)
        self.assertTrue(folder.exists())
        proc.send_signal(sig)
        proc.communicate(timeout=60)
        return proc.returncode, folder, cmd_pid

    def test_ctrl_c_deletes_the_folder_and_kills_the_command(self):
        code, folder, cmd_pid = self.interrupted(signal.SIGINT)
        self.assertEqual(code, 130)
        self.assertFalse(folder.exists())
        self.assertFalse(alive(cmd_pid))
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"]), ("interrupted", True))

    def test_sigterm_deletes_the_folder_and_kills_the_command(self):
        code, folder, cmd_pid = self.interrupted(signal.SIGTERM)
        self.assertEqual(code, 143)
        self.assertFalse(folder.exists())
        self.assertFalse(alive(cmd_pid))

    def test_a_signal_while_the_command_is_being_started_still_stops_it(self):
        """The race that failed main CI once: the signal lands after the command exists but before the run holds it. Here it is sent the moment the start
        returns, so the run must still stop the command (not leave it holding the caller's pipes) and delete the folder."""
        patch = ("import subprocess\n"
                 "real = subprocess.Popen._execute_child\n"
                 "def start(self, args, *a, **k):\n"
                 "    real(self, args, *a, **k)\n"
                 "    if args[0] == 'sh':\n"
                 "        open(os.environ['STUB_DIR'] + '/cmdpid', 'w').write(str(self.pid))\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "subprocess.Popen._execute_child = start\n")
        done = self.run_patched(patch, ["file:///x/one", "--", "sh", "-c", "exec tail -f /dev/null >/dev/null 2>&1"], STUB_MIB="0")
        pid = int((self.stub / "cmdpid").read_text())
        self.addCleanup(kill, pid)
        self.assertEqual(done.returncode, 143)
        self.assertFalse(alive(pid))
        self.assertEqual(self.folders(), [])

    def test_a_signal_that_raises_inside_the_wait_for_the_command_cannot_hang_the_run(self):
        """The run must still stop the command, delete the folder and exit 143."""
        done, deadlocked = self.signal_inside_the_wait()
        self.assertFalse(deadlocked)
        self.assertEqual(done.returncode, 143)
        self.assertEqual(self.folders(), [])

    def test_sighup_deletes_the_folder(self):
        code, folder, _pid = self.interrupted(signal.SIGHUP)
        self.assertEqual(code, 129)
        self.assertFalse(folder.exists())

    # --- the size cap

    def test_cap_stops_a_clone_that_grows_past_it(self):
        code, _out, err = self.run_to_end(["file:///x/one", "file:///x/two", "--", "true"], PRIOR_ART_CAP_MIB="1", STUB_MIB="3", STUB_MODE="hang")
        self.assertEqual(code, 3)
        self.assertIn("stopped: the folder passed the 1 MiB limit", err)
        self.assertEqual(len(err.strip().splitlines()), 2)  # the folder line and the one plain stop line
        self.assertEqual(self.folders(), [])
        self.assertEqual(len((self.stub / "calls").read_text().splitlines()), 1)  # nothing more was added
        self.assertFalse(alive(int((self.stub / "pid").read_text())))
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["capped"], rec["cleaned"], rec["cap_bytes"]), ("capped", True, True, 1024 * 1024))
        self.assertGreater(rec["bytes"], 1024 * 1024)

    def test_cap_stops_the_command_when_it_writes_too_much(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "dd if=/dev/zero of=big bs=1048576 count=3 2>/dev/null; exec tail -f /dev/null"],
                                          PRIOR_ART_CAP_MIB="2", STUB_MIB="0")
        self.assertEqual(code, 3)
        self.assertIn("stopped: the folder passed the 2 MiB limit", err)
        self.assertEqual(self.folders(), [])

    def test_a_run_under_the_cap_is_not_stopped(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_CAP_MIB="8", STUB_MIB="1")
        self.assertEqual(code, 0)
        self.assertNotIn("stopped", err)

    def test_a_bad_cap_is_refused(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_CAP_MIB="lots")
        self.assertEqual(code, 2)
        self.assertIn("must be finite numbers above zero", err)
        self.assertEqual(self.folders(), [])

    def test_a_clone_that_finishes_inside_one_wait_is_still_held_to_the_cap(self):
        # No sleeping anywhere: the stub writes 3 MiB and exits at once, long before the 60 s wait for the next size read ends.
        code, _out, err = self.run_to_end(["file:///x/one", "file:///x/two", "--", "true"], PRIOR_ART_CAP_MIB="1", PRIOR_ART_POLL_SECONDS="60", STUB_MIB="3")
        self.assertEqual(code, 3)
        self.assertIn("stopped: the folder passed the 1 MiB limit", err)
        self.assertEqual(self.folders(), [])
        self.assertEqual(len((self.stub / "calls").read_text().splitlines()), 1)  # the second clone never started
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["capped"]), ("capped", True))

    def test_a_command_that_writes_too_much_and_ends_at_once_is_held_to_the_cap(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "dd if=/dev/zero of=big bs=1048576 count=3 2>/dev/null"],
                                          PRIOR_ART_CAP_MIB="1", PRIOR_ART_POLL_SECONDS="60", STUB_MIB="0")
        self.assertEqual(code, 3)
        self.assertIn("stopped: the folder passed the 1 MiB limit", err)
        self.assertEqual(self.folders(), [])

    def test_a_command_left_running_in_the_background_is_stopped_before_the_delete(self):
        pidfile = self.stub / "bgpid"
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", f"tail -f /dev/null >/dev/null 2>&1 & echo $! > {pidfile}"])
        self.assertEqual(code, 0)
        pid = int(pidfile.read_text())
        self.addCleanup(kill, pid)
        self.assertFalse(alive(pid))
        self.assertEqual(self.folders(), [])

    def test_a_cap_that_is_not_a_finite_number_is_refused_in_one_line(self):
        for name in ("PRIOR_ART_CAP_MIB", "PRIOR_ART_POLL_SECONDS"):
            for value in ("nan", "inf", "-inf", "1e400") + (("1e308",) if name == "PRIOR_ART_CAP_MIB" else ()):
                with self.subTest(name=name, value=value):
                    code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], **{name: value})
                    self.assertEqual(code, 2)
                    self.assertEqual(err.strip(), "prior-art-clone: PRIOR_ART_CAP_MIB and PRIOR_ART_POLL_SECONDS must be finite numbers above zero")
        self.assertEqual(self.folders(), [])

    # --- the size reads are cheap

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "reads /proc")
    def test_the_size_read_runs_at_the_lowest_priority(self):
        self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_DU=str(self.du))
        self.assertEqual((self.stub / "du_nice").read_text().strip(), "19")
        if (self.stub / "du_ionice").exists():
            self.assertIn("idle", (self.stub / "du_ionice").read_text())

    def test_the_wait_between_size_reads_grows_with_how_long_a_read_took(self):
        # CMD runs 2 virtual seconds and each read takes 0.3 s (a stub du): waits of max(0.05, 4 x 0.3) = 1.2 s, so two reads while it runs and one after.
        code, _out, _err = self.run_for_virtual_seconds(2, PRIOR_ART_DU=str(self.du), STUB_DU_SLEEP="0.3")
        self.assertEqual(code, 0)
        (rec,) = self.records()
        self.assertLessEqual(rec["walks"], 4)
        self.assertGreaterEqual(rec["walk_seconds"], 0.3 * rec["walks"] * 0.9)

    def test_the_log_says_how_many_size_reads_there_were_and_how_long_they_took(self):
        code, _out, _err = self.run_for_virtual_seconds(0.5)
        (rec,) = self.records()
        self.assertEqual(code, 0)
        self.assertGreaterEqual(rec["walks"], 2)
        self.assertGreater(rec["walk_seconds"], 0)

    # --- no du, and a command killed by a signal

    def test_a_missing_du_is_said_once_and_the_folder_is_still_deleted(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_DU=str(self.root / "no-such-du"))
        self.assertEqual(code, 0)
        self.assertEqual(err.count("cannot read the size of the folder"), 1)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["size_unreadable"], rec["cleaned"]), (True, True))

    def run_without_nice(self, **env):
        """Runs with a PATH that has the few tools the stub git and CMD need, but no nice or ionice, so a missing du raises instead of being reported by nice."""
        tools = self.root / "bin"
        tools.mkdir()
        for name in ("mkdir", "dd", "true"):
            (tools / name).symlink_to(shutil.which(name))
        return self.run_to_end(["file:///x/one", "--", str(tools / "true")], PATH=str(tools), PRIOR_ART_DU=str(self.root / "no-such-du"), **env)

    def test_a_du_that_cannot_be_started_does_not_leave_the_folder_behind(self):
        code, _out, err = self.run_without_nice(STUB_MIB="0")
        self.assertEqual(code, 0)
        self.assertIn("cannot read the size of the folder", err)
        self.assertEqual(self.folders(), [])

    def test_a_command_killed_by_a_signal_exits_with_128_plus_the_signal(self):
        for sig in ("TERM", "KILL"):
            with self.subTest(sig=sig):
                code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", f"kill -{sig} $$"])
                self.assertEqual(code, 128 + getattr(signal, "SIG" + sig))
                self.assertEqual(self.folders(), [])

    def test_a_size_read_wrapper_that_fails_still_lets_the_cap_stop_the_run(self):
        # nice or ionice may be refused where the pod blocks the system call: the size must then be read plainly, or the cap would see 0 bytes.
        fake = self.root / "fakebin"
        fake.mkdir()
        for name in ("nice", "ionice"):
            (fake / name).write_text("#!/bin/sh\nexit 1\n")
            (fake / name).chmod(0o755)
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], PATH=f"{fake}:{os.environ['PATH']}", PRIOR_ART_CAP_MIB="1", STUB_MIB="3")
        self.assertEqual(code, 3)
        self.assertNotIn("cannot read the size", err)
        self.assertEqual(self.folders(), [])

    # --- a background process of CMD

    def test_background_processes_are_stopped_before_the_final_size_read(self):
        du = self.root / "du-probe"
        du.write_text(DU_PROBE)
        du.chmod(0o755)
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", 'tail -f /dev/null >/dev/null 2>&1 & echo $! > "$STUB_DIR/bgpid"'],
                                           PRIOR_ART_DU=str(du), PRIOR_ART_POLL_SECONDS="60")
        pid = int((self.stub / "bgpid").read_text())
        self.addCleanup(kill, pid)
        self.assertEqual(code, 0)
        self.assertIn((self.stub / "du_sees").read_text().split()[0], ("gone", "Z"))  # the first read after CMD ended came after the stop

    def test_a_signal_while_the_group_is_being_stopped_does_not_cut_the_wait_short(self):
        events = self.signal_during_kill_group()
        self.assertEqual(events[len(events) - events[::-1].index("killpg"):][:1], ["wait:sh"])  # the wait for CMD after the stop of its group was not skipped

    # --- the last steps before the delete cannot stop it

    def test_a_stderr_nobody_reads_does_not_stop_the_delete_the_log_or_the_exit_status(self):
        self.assertEqual(self.run_capped_with_stderr_closed(), 3)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["capped"], rec["cleaned"], rec["exit"]), ("capped", True, True, 3))

    def test_signals_at_every_step_of_the_end_do_not_stop_the_delete_or_the_log(self):
        done = self.run_patched(SIGNALS_THROUGHOUT_THE_END, ["file:///x/one", "--", "sh", "-c", 'touch "$STUB_DIR/arm"'])
        self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"]), ("interrupted", True))

    def test_a_size_read_that_never_returns_cannot_hold_up_the_end(self):
        # Reads happen after the clone and after CMD. The third would hang; the end of the run must not make one.
        proc = self.start(["file:///x/one", "--", "true"], PRIOR_ART_DU=str(self.du), PRIOR_ART_POLL_SECONDS="60", STUB_DU_HANG_ON="3")
        self.addCleanup(proc.kill)
        _out, err = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 0, err)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["walks"]), ("ok", 2))
        self.assertGreaterEqual(rec["bytes"], 1024 * 1024)  # the last value read, not a new read

    def test_a_signal_while_the_cap_line_is_said_does_not_stop_the_delete_or_the_log(self):
        patch = ("real = mod.say\n"
                 "def say(text):\n"
                 "    if text.startswith('stopped:'):\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "    real(text)\n"
                 "mod.say = say\n")
        done = self.run_patched(patch, ["file:///x/one", "--", "true"], STUB_MIB="3", PRIOR_ART_CAP_MIB="1")
        self.assertEqual(done.returncode, 128 + signal.SIGTERM, done.stderr)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["capped"], rec["cleaned"]), ("interrupted", True, True))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_folder_that_cannot_be_listed_does_not_leave_its_locked_sibling_locked(self):
        self.assertEqual(self.run_with_one_unlockable_sibling_first(), 0)

    def test_a_second_signal_as_the_group_is_stopped_does_not_leave_the_command_running(self):
        pid = self.run_with_a_second_signal_as_the_group_is_stopped()
        self.assertEqual(self.done.returncode, 128 + signal.SIGTERM, self.done.stderr)
        self.assertFalse(alive(pid))
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"]), ("interrupted", True))

    def test_a_signal_as_a_capped_run_is_stopped_does_not_leave_the_command_running(self):
        pid = self.run_with_a_signal_as_a_capped_run_is_stopped()
        self.assertEqual(self.done.returncode, 128 + signal.SIGTERM, self.done.stderr)
        self.assertFalse(alive(pid))
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"]), ("interrupted", True))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_directory_whose_reset_fails_does_not_hide_its_locked_children(self):
        self.assertEqual(self.run_with_an_unlockable_parent(), 0)

    def test_a_command_that_deletes_its_own_folder_is_not_called_a_refusal(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c", 'rm -rf "$PRIOR_ART_DIR"'])
        self.assertEqual(code, 0, err)
        self.assertNotIn("refused", err)
        self.assertNotIn("cannot read the size", err)  # a folder that is gone is empty, not a sign that du is missing
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["cleaned"], rec["size_unreadable"]), ("ok", True, False))

    @unittest.skipUnless(sys.platform.startswith("linux"), "APFS rejects a name that is not UTF-8")
    def test_a_folder_name_that_is_not_utf8_does_not_stop_the_delete_or_the_log(self):
        odd = self.root / os.fsdecode(b"t\xff")
        odd.mkdir()
        done = self.run_patched("", ["file:///x/one", "--", "true"], TMPDIR=str(odd), STUB_MIB="0")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(list(odd.iterdir()), [])
        (rec,) = self.records()
        self.assertEqual((rec["outcome"], rec["size_unreadable"]), ("ok", False))

    def test_a_folder_whose_permissions_cannot_be_reset_is_still_deleted(self):
        done = self.run_patched("def chmod(*a, **k):\n    raise PermissionError(1, 'no')\nos.chmod = chmod\n", ["file:///x/one", "--", "true"], STUB_MIB="0")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertTrue(rec["cleaned"])

    # --- a run that cannot start

    def test_a_git_that_is_not_there_is_a_failed_clone(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_GIT=str(self.root / "no-such-git"))
        self.assertEqual(code, 127)
        self.assertEqual(len([l for l in err.splitlines() if "cannot run" in l]), 1)
        self.assertEqual(self.records()[-1]["outcome"], "clone-failed")
        self.assertEqual(self.folders(), [])

    def test_a_command_that_is_not_there_or_not_executable_is_refused_in_one_line_and_logged(self):
        plain = self.root / "plain-file"
        plain.write_text("not a program\n")
        for cmd, want, word in (("no-such-command-here", 127, "no such file"), (str(plain), 126, "denied")):
            with self.subTest(cmd=cmd):
                code, _out, err = self.run_to_end(["file:///x/one", "--", cmd])
                self.assertEqual(code, want)
                self.assertEqual(len([l for l in err.splitlines() if "cannot run" in l]), 1)
                self.assertIn(word, err.lower())
                self.assertEqual(self.records()[-1]["exit"], want)
                self.assertEqual(self.folders(), [])

    # --- the temp directory

    def test_a_temp_directory_under_the_home_folder_is_refused(self):
        home = self.root / "home"
        (home / "tmp").mkdir(parents=True)
        code, _out, err = self.run_to_end(["file:///x/one", "--", "true"], HOME=str(home), TMPDIR=str(home / "tmp"))
        self.assertEqual(code, 2)
        self.assertIn("under your home folder", err)
        self.assertEqual(list((home / "tmp").iterdir()), [])
        self.assertEqual(self.records()[0]["outcome"], "tmp-under-home")

    # --- a signal while the folder is being made

    def test_a_signal_just_after_the_folder_is_made_still_deletes_it(self):
        self.assertEqual(self.signal_during_mkdtemp(), 143)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.records()[0]["outcome"], "interrupted")

    # --- it deletes only what it made

    def test_it_refuses_to_delete_a_path_that_is_not_its_own_folder(self):
        victim = self.tmp / "prior-art-victim"  # looks like one of ours, and sits in the same temp directory
        victim.mkdir()
        (victim / "precious").write_text("keep\n")
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c", 'rm -rf "$PRIOR_ART_DIR" && ln -s ' + str(victim) + ' "$PRIOR_ART_DIR"'])
        self.assertEqual(code, 2)
        self.assertIn("refused to delete", err)
        self.assertEqual((victim / "precious").read_text(), "keep\n")
        (rec,) = self.records()
        self.assertEqual(rec["outcome"], "unsafe-folder")

    def test_it_refuses_to_delete_a_folder_that_was_swapped_for_another_at_the_same_path(self):
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c",
                                           'mv "$PRIOR_ART_DIR" "$PRIOR_ART_DIR.moved" && mkdir "$PRIOR_ART_DIR" && echo keep > "$PRIOR_ART_DIR/precious"'])
        self.assertEqual(code, 2)
        self.assertIn("refused to delete", err)
        swapped = [p for p in self.tmp.iterdir() if not p.name.endswith(".moved")]
        self.assertEqual([(p / "precious").read_text() for p in swapped], ["keep\n"])

    def test_a_temp_directory_link_that_is_retargeted_during_the_run_sends_the_delete_nowhere_else(self):
        real, other = self.root / "real", self.root / "other"
        (other / "prior-art-bystander").mkdir(parents=True)
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real)
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", f"ln -sfn {other} {link}"], TMPDIR=str(link))
        self.assertEqual(code, 0)
        self.assertEqual(list(real.iterdir()), [])
        self.assertEqual([p.name for p in other.iterdir()], ["prior-art-bystander"])

    def test_a_relative_temp_directory_gives_the_command_an_absolute_folder(self):
        (self.root / "rel-tmp").mkdir()
        done = subprocess.run([sys.executable, str(self.script), "file:///x/one", "--", "sh", "-c", 'echo "$PRIOR_ART_DIR"'], cwd=self.root,
                              env=dict(self.env, TMPDIR="rel-tmp"), text=True, capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0)
        self.assertTrue(done.stdout.startswith(str(self.root / "rel-tmp" / "prior-art-")))

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_a_folder_the_command_made_unreadable_is_still_deleted(self):
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "mkdir -p d/e && echo x > d/e/f && chmod 000 d/e && chmod 500 d"])
        self.assertEqual(code, 0)
        self.assertEqual(self.folders(), [])
        (rec,) = self.records()
        self.assertTrue(rec["cleaned"])

    def test_it_leaves_other_prior_art_folders_alone(self):
        other = self.tmp / "prior-art-other"
        other.mkdir()
        (other / "x").write_text("x")
        self.run_to_end(["file:///x/one", "--", "true"])
        self.assertEqual(self.folders(), ["prior-art-other"])

    def test_a_log_that_cannot_be_written_changes_nothing(self):
        (self.root / "state").write_text("a file where the log folder should be")
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "exit 5"])
        self.assertEqual(code, 5)
        self.assertEqual(self.folders(), [])


class RedControls(Harness):
    """Each protection cut out of a copy of the command makes the matching scenario fail the way the protection prevents."""

    def mutant(self, old, new):
        text = SCRIPT.read_text()
        self.assertEqual(text.count(old), 1)
        copy = self.root / "mutant"
        copy.write_text(text.replace(old, new))
        copy.chmod(0o755)
        self.script = copy

    def test_without_the_delete_the_folder_is_left_behind(self):
        self.mutant("cleaned, safe = remove_folder(folder, base, made)", "cleaned, safe = False, True")
        self.run_to_end(["file:///x/one", "--", "true"])
        self.assertEqual(len(self.folders()), 1)

    def test_without_the_signal_handler_a_sigterm_leaves_the_folder(self):
        self.mutant("signal.signal(sig, on_signal)", "pass")
        proc = self.start(["file:///x/one", "--", "sh", "-c", "echo $$; exec tail -f /dev/null"])
        folder, cmd_pid = self.wait_until_running(proc)
        self.addCleanup(os.kill, cmd_pid, signal.SIGKILL)
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=60)  # not communicate(): the orphaned command still holds the pipes open
        self.assertTrue(folder.exists())

    def test_without_the_read_when_a_process_ends_a_fast_burst_gets_through(self):
        self.mutant("return code, watch.bytes() > cap_bytes", "return code, False")
        code, _out, _err = self.run_to_end(["file:///x/one", "file:///x/two", "--", "true"], PRIOR_ART_CAP_MIB="1", PRIOR_ART_POLL_SECONDS="60", STUB_MIB="3")
        self.assertEqual(code, 0)
        self.assertEqual(len((self.stub / "calls").read_text().splitlines()), 2)  # the second clone ran as well

    def test_without_the_group_kill_a_background_command_outlives_the_run(self):
        self.mutant("os.killpg(proc.pid, signal.SIGKILL)", "proc.kill()")
        pidfile = self.stub / "bgpid"
        self.run_to_end(["file:///x/one", "--", "sh", "-c", f"tail -f /dev/null >/dev/null 2>&1 & echo $! > {pidfile}"])
        pid = int(pidfile.read_text())
        self.addCleanup(kill, pid)
        self.assertTrue(alive(pid))

    def test_without_the_early_group_kill_a_background_process_is_alive_for_the_final_read(self):
        self.mutant("                kill_group(proc)  # anything CMD left running in the background stops before the size is read, so it cannot write during the read or after\n"
                    "                proc = None\n", "")
        du = self.root / "du-probe"
        du.write_text(DU_PROBE)
        du.chmod(0o755)
        self.run_to_end(["file:///x/one", "--", "sh", "-c", 'tail -f /dev/null >/dev/null 2>&1 & echo $! > "$STUB_DIR/bgpid"'], PRIOR_ART_DU=str(du),
                        PRIOR_ART_POLL_SECONDS="60", STUB_DU_WAIT="1")  # nothing stopped it, so no wait is long enough
        self.assertNotIn((self.stub / "du_sees").read_text().split()[0], ("gone", "Z"))

    def test_without_the_signal_mask_in_the_group_kill_a_signal_skips_the_wait(self):
        self.mutant("\n    before = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)", "\n    before = signal.pthread_sigmask(signal.SIG_BLOCK, set())")
        events = self.signal_during_kill_group()
        self.assertNotEqual(events[len(events) - events[::-1].index("killpg"):][:1], ["wait:sh"])

    def test_without_the_plain_read_a_failing_nice_hides_the_size(self):
        self.mutant("if kib is None and self.prefix:", "if False:")
        fake = self.root / "fakebin"
        fake.mkdir()
        (fake / "nice").write_text("#!/bin/sh\nexit 1\n")
        (fake / "nice").chmod(0o755)
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "true"], PATH=f"{fake}:{os.environ['PATH']}", PRIOR_ART_CAP_MIB="1", STUB_MIB="3")
        self.assertEqual(code, 0)

    def test_without_the_say_guard_a_stderr_nobody_reads_changes_the_exit_status(self):
        self.mutant("    except OSError:\n        sys.stderr = open(os.devnull", "    except ZeroDivisionError:\n        sys.stderr = open(os.devnull")
        self.assertNotEqual(self.run_capped_with_stderr_closed(), 3)

    def test_without_the_flag_set_by_the_first_signal_a_second_one_as_the_group_is_stopped_leaves_the_command_running(self):
        self.mutant("            closing.append(True)  # the one signal that raises; a second one, wherever it lands (even as the group is being stopped), does nothing\n", "")
        pid = self.run_with_a_second_signal_as_the_group_is_stopped()
        self.assertTrue(alive(pid))

    def test_without_the_stop_on_the_capped_path_a_signal_as_it_begins_leaves_the_command_running(self):
        self.mutant("                kill_group(proc)  # stopped here, not in the finally: a signal landing as the stop begins then raises inside the try, and the finally still stops the group\n                proc = None\n                return None, True\n",
                    "                return None, True\n")
        pid = self.run_with_a_signal_as_a_capped_run_is_stopped()
        self.assertTrue(alive(pid))

    def test_with_the_wait_that_holds_a_lock_a_signal_inside_it_hangs_the_run(self):
        self.mutant("        done, status = os.waitpid(proc.pid, os.WNOHANG)\n        if done:\n            proc.returncode = os.waitstatus_to_exitcode(status)\n            return proc.returncode\n",
                    "        try:\n            return proc.wait(timeout=seconds)\n        except subprocess.TimeoutExpired:\n            return None\n")
        _done, deadlocked = self.signal_inside_the_wait()
        self.assertTrue(deadlocked)

    def test_without_the_closing_flag_a_second_signal_skips_the_delete(self):
        self.mutant("        if not closing:\n            closing.append(True)  # the one signal that raises; a second one, wherever it lands (even as the group is being stopped), does nothing\n            raise Interrupted(128 + signum)",
                    "        if True:\n            raise Interrupted(128 + signum)")
        done = self.run_patched(SIGNALS_THROUGHOUT_THE_END, ["file:///x/one", "--", "sh", "-c", 'touch "$STUB_DIR/arm"'])
        self.assertNotEqual(done.returncode, 128 + signal.SIGTERM)
        self.assertEqual(len(self.folders()), 1)

    def test_without_the_guard_around_the_log_notes_a_signal_there_ends_in_a_traceback_and_no_log(self):
        self.mutant('        except Interrupted as exc:\n            code, outcome = exc.code, "interrupted"\n    finally:',
                    "        except ZeroDivisionError:\n            pass\n    finally:")
        patch = ("real = mod.say\n"
                 "def say(text):\n"
                 "    if text.startswith('stopped:'):\n"
                 "        os.kill(os.getpid(), signal.SIGTERM)\n"
                 "    real(text)\n"
                 "mod.say = say\n")
        done = self.run_patched(patch, ["file:///x/one", "--", "true"], STUB_MIB="3", PRIOR_ART_CAP_MIB="1")
        self.assertNotEqual(done.returncode, 128 + signal.SIGTERM)
        self.assertEqual(self.records(), [])

    def test_with_a_read_at_the_cleanup_the_end_of_the_run_makes_a_third_size_read(self):
        self.mutant("record.update(bytes=watch.last_bytes,", "record.update(bytes=watch.bytes(),")
        self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_DU=str(self.du), PRIOR_ART_POLL_SECONDS="60")
        self.assertEqual(self.records()[0]["walks"], 3)  # after the clone, after CMD, and the one at the cleanup that could hang

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_without_the_per_folder_catch_a_failed_listing_leaves_the_locked_sibling_locked(self):
        self.mutant("        except OSError:  # this one stays locked; its siblings must still be unlocked\n            pass",
                    "        except OSError:  # this one stays locked; its siblings must still be unlocked\n            return")
        self.assertEqual(self.run_with_one_unlockable_sibling_first(), 1)

    @unittest.skipIf(os.geteuid() == 0, "root ignores file permissions")
    def test_without_the_separate_reset_a_failed_reset_hides_the_locked_children(self):
        self.mutant("        except OSError:  # it may still be traversable, so go on to its children\n            pass",
                    "        except OSError:  # it may still be traversable, so go on to its children\n            continue")
        self.assertEqual(self.run_with_an_unlockable_parent(), 1)

    def test_without_the_inode_check_a_swapped_folder_is_deleted(self):
        self.mutant("and (now.st_dev, now.st_ino) == made", "")
        self.run_to_end(["file:///x/one", "--", "sh", "-c", 'mv "$PRIOR_ART_DIR" "$PRIOR_ART_DIR.moved" && mkdir "$PRIOR_ART_DIR" && echo keep > "$PRIOR_ART_DIR/precious"'])
        self.assertEqual([p.name for p in self.tmp.iterdir() if not p.name.endswith(".moved")], [])

    def test_without_the_resolved_temp_directory_a_retargeted_link_leaves_the_folder_behind(self):
        self.mutant("base = os.path.realpath(tempfile.gettempdir())", "base = tempfile.gettempdir()")
        real, other = self.root / "real", self.root / "other"
        real.mkdir()
        other.mkdir()
        link = self.root / "link"
        link.symlink_to(real)
        self.run_to_end(["file:///x/one", "--", "sh", "-c", f"ln -sfn {other} {link}"], TMPDIR=str(link))
        self.assertEqual(len(list(real.iterdir())), 1)

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "reads /proc")
    def test_without_nice_the_size_read_runs_at_normal_priority(self):
        self.mutant("if shutil.which(tool[0]) for word in tool", "if False for word in tool")
        self.run_to_end(["file:///x/one", "--", "true"], PRIOR_ART_DU=str(self.du))
        self.assertEqual((self.stub / "du_nice").read_text().strip(), "0")

    def test_without_the_backoff_the_size_is_read_far_more_often(self):
        self.mutant("self.interval = max(self.floor, 4 * took)", "self.interval = self.floor")
        code, _out, _err = self.run_for_virtual_seconds(4, PRIOR_ART_DU=str(self.du), STUB_DU_SLEEP="0.3")
        self.assertEqual(code, 0)
        self.assertGreaterEqual(self.records()[0]["walks"], 5)

    def test_without_the_signal_mask_a_signal_while_the_folder_is_made_leaks_it(self):
        self.mutant("signal.pthread_sigmask(signal.SIG_BLOCK, held)", "pass")
        self.signal_during_mkdtemp()
        self.assertEqual(len(self.folders()), 1)

    def test_without_the_du_error_handling_a_missing_du_fails_the_run_instead_of_a_warning(self):
        self.mutant("except OSError:  # no du to run", "except ZeroDivisionError:  # no du to run")
        tools = self.root / "bin"
        tools.mkdir()
        for name in ("mkdir", "dd", "true"):
            (tools / name).symlink_to(shutil.which(name))
        code, _out, err = self.run_to_end(["file:///x/one", "--", str(tools / "true")], PATH=str(tools), PRIOR_ART_DU=str(self.root / "no-such-du"), STUB_MIB="0")
        self.assertNotEqual(code, 0)  # the run fails (the folder is still deleted, by the last step) instead of saying once that it cannot read the size
        self.assertNotIn("cannot read the size", err)

    def test_without_the_signal_code_mapping_a_killed_command_exits_with_a_negative_code(self):
        self.mutant("code = 128 - code if code < 0 else code", "code = code")
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "sh", "-c", "kill -TERM $$"])
        self.assertNotEqual(code, 128 + signal.SIGTERM)

    def test_without_the_home_check_the_run_goes_ahead_in_the_home_folder(self):
        self.mutant('if home != Path("/") and Path(base).is_relative_to(home):', "if False:")
        home = self.root / "home"
        (home / "tmp").mkdir(parents=True)
        code, _out, _err = self.run_to_end(["file:///x/one", "--", "true"], HOME=str(home), TMPDIR=str(home / "tmp"))
        self.assertEqual(code, 0)

    def test_without_the_folder_check_the_refusal_is_gone(self):
        # shutil.rmtree itself refuses a symlink, so the victim survives either way; the check is what says so and logs it.
        self.mutant("return (stat.S_ISDIR(now.st_mode) and (now.st_dev, now.st_ino) == made and", "return (True or")
        victim = self.tmp / "prior-art-victim"
        victim.mkdir()
        (victim / "precious").write_text("keep\n")
        code, _out, err = self.run_to_end(["file:///x/one", "--", "sh", "-c", 'rm -rf "$PRIOR_ART_DIR" && ln -s ' + str(victim) + ' "$PRIOR_ART_DIR"'])
        self.assertNotIn("refused to delete", err)
        self.assertNotEqual(self.records()[0]["outcome"], "unsafe-folder")


if __name__ == "__main__":
    unittest.main()
