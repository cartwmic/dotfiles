"""Tests for the memory watchdog: dot_local/bin/executable_heavy-gate-watchdog (the daemon) and heavy-gate's report of its stop.

HEAVY_GATE_WATCHDOG_SCRIPT points the suite at a mutated copy of the daemon (see test_mutation_*).

Real processes throughout: real heavy-gate jobs (real process trees, real `ps`), and the daemon's real loop run directly, not through
launchd. Only the host's memory figure is scripted: memory_pressure (and sysctl, uname) are small fakes first on PATH that print what
the test wrote to files. `ps` is faked only to make it fail.
"""
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from test_heavy_gate import FAKES, QUIET, SCRIPT
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
DAEMON = Path(os.environ.get("HEAVY_GATE_WATCHDOG_SCRIPT") or REPO / "dot_local/bin/executable_heavy-gate-watchdog")

# mp_seq, when a test writes it, scripts the readings: one line per call, the last repeating; FAIL exits 1, EMPTY prints nothing
MEMORY_PRESSURE = '''if [ -f "$FAKE/mp_seq" ]; then
  line=$(head -n 1 "$FAKE/mp_seq")
  if [ $(wc -l < "$FAKE/mp_seq") -gt 1 ]; then sed 1d "$FAKE/mp_seq" > "$FAKE/mp_seq.tmp"; mv "$FAKE/mp_seq.tmp" "$FAKE/mp_seq"; fi
  case $line in FAIL) exit 1 ;; EMPTY) ;; *) echo "$line" ;; esac
else cat "$FAKE/memory_pressure"; fi'''
FAILING_PS = '''if [ -f "$FAKE/ps_fail" ]; then echo "ps: boom" >&2; exit 1; fi
if [ -n "$(ls "$HEAVY_GATE_LOCK".stopped.* 2>/dev/null)" ]; then echo on > "$FAKE/ps_reuse_on"; fi
if [ -f "$FAKE/ps_reuse_on" ] && [ -f "$FAKE/ps_reuse_pid" ]; then
  /bin/ps "$@" | awk -v p="$(cat "$FAKE/ps_reuse_pid")" '$1 == p && NF >= 8 { $4 = "Mon"; $5 = "Jan"; $6 = "1"; $7 = "00:00:00"; $8 = "1999" } { print }'
  exit 0
fi
exec /bin/ps "$@"'''

# about 80 MB resident, so its tree is far bigger than a sleeping shell's
BIG = f"exec {sys.executable} -c \"import time; x = b'x' * (80 * 1024 * 1024); open('ready.big', 'w').close(); time.sleep(120)\""
SMALL = "exec sleep 120"


# A wait for something that must happen is a hang guard, not a measure: a loaded host can take far longer than any figure a test could pick.
HANG_GUARD = 120


class WatchdogBase(unittest.TestCase):
    LOW = "System-wide memory free percentage: 4%"
    OK = "System-wide memory free percentage: 62%"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.psbin = self.root / "psbin"
        self.psbin.mkdir()
        for name, body in {**FAKES, "memory_pressure": MEMORY_PRESSURE}.items():
            (self.bin / name).write_text(f"#!/bin/sh\n{body}\n")
            (self.bin / name).chmod(0o755)
        (self.psbin / "ps").write_text(f"#!/bin/sh\n{FAILING_PS}\n")
        (self.psbin / "ps").chmod(0o755)
        self.set(**QUIET)
        host_path = [d for d in os.environ["PATH"].split(":") if not (Path(d) / "workstream-rank").exists()]
        env = {k: v for k, v in os.environ.items() if not k.startswith("HEAVY_GATE_") and k not in ("T3CODE_THREAD_ID", "WORKSTREAM_RANK_FILE")}
        self.env = {**env, "PATH": ":".join([str(self.bin), *host_path]), "FAKE": str(self.fake), "HEAVY_GATE_LOCK": str(self.root / "heavy-gate.lock"),
                    "HEAVY_GATE_CHECK_WINDOW": "1", "HEAVY_GATE_POLL": "1", "HEAVY_GATE_PRIORITIES": str(self.root / "priorities"),
                    "HEAVY_GATE_SLOTS_FILE": str(self.root / "slots"), "WORKSTREAM_RANK_FILE": str(self.root / "rank"),
                    "HEAVY_GATE_MAX_IO_PRESSURE_FILE": str(self.root / "max-io-pressure"), "HEAVY_GATE_LOG": str(self.root / "log.jsonl"),
                    "HEAVY_GATE_WATCH_POLL": "1", "HEAVY_GATE_STOP_GRACE": "3"}
        self.lock = self.root / "heavy-gate.lock"
        self.procs = []
        self.addCleanup(self.reap)

    def set(self, **figures):
        for key, value in figures.items():
            (self.fake / key).write_text(value + "\n")

    def held_job(self, name, code):
        """A heavy-gate job that runs until `release_job()`: it blocks reading a fifo, and the test closes the other end. It outlives every scripted reading,
        so the gate's own read of the memory figure when the job ends (which takes the next scripted line) cannot come between two of the daemon's."""
        fifo = self.root / "release.fifo"
        os.mkfifo(fifo)
        return self.gate(name, f"read _ < {fifo}\nexit {code}")

    def release_job(self, job):
        """Waits until the daemon has read every scripted line but the repeating last one (or the job is already gone: a daemon that stopped it), then lets the job end."""
        seq = self.fake / "mp_seq"
        read = lambda: job.poll() is not None or (seq.exists() and len(seq.read_text().splitlines()) <= 1)
        self.assertTrue(self.wait_for(read, 120), "the daemon read the scripted readings")

        def released():
            if job.poll() is not None:
                return True
            try:
                os.close(os.open(self.root / "release.fifo", os.O_WRONLY | os.O_NONBLOCK))  # fails until the job is blocked reading it
                return True
            except OSError:
                return False
        self.assertTrue(self.wait_for(released, 120), "the job was released")

    def readings(self, *lines):
        """From now on the fake memory_pressure prints these, one per call, the last one repeating."""
        new = self.fake / "mp_seq.new"
        new.write_text("\n".join(lines) + "\n")
        new.rename(self.fake / "mp_seq")

    def reap(self):
        """A failed test must leave nothing running: KILL every process group and pid the test started or its jobs named."""
        for proc in self.procs:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
            proc.wait()
        for path in self.root.glob("pid*"):
            self.kill_quietly(path)
        for path in self.root.glob("child*"):
            self.kill_quietly(path)
        for path in self.root.glob("bystander*"):
            self.kill_quietly(path)

    @staticmethod
    def kill_quietly(path):
        try:
            os.kill(int(path.read_text()), signal.SIGKILL)
        except (OSError, ValueError):
            pass

    def wait_for(self, condition, seconds=HANG_GUARD):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if condition():
                return True
            time.sleep(0.05)
        return False

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def gone_soon(self, *pids, seconds=HANG_GUARD):
        for pid in pids:
            self.assertTrue(self.wait_for(lambda: not self.alive(pid), seconds), f"pid {pid} is gone")

    def pid_of(self, name):
        path = self.root / name
        self.assertTrue(self.wait_for(lambda: path.exists() and path.read_text().strip() != ""), f"{name} was written")
        return int(path.read_text())

    # --- heavy-gate jobs ---
    def gate(self, name, body, env=None):
        """A heavy-gate job (a real process tree under a real heavy-gate) running `body`; returns once it is running."""
        job_file = self.root / f"job.{name}.sh"
        job_file.write_text(f"cd {self.root}\ntouch started.{name}\n{body}\n")
        err = open(self.root / f"{name}.err", "w")
        self.addCleanup(err.close)
        proc = subprocess.Popen(["sh", str(SCRIPT), "--", "sh", str(job_file)], env={**self.env, **(env or {})}, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
        self.procs.append(proc)
        self.assertTrue(self.wait_for(lambda: (self.root / f"started.{name}").exists(), HANG_GUARD), f"{name} is running")
        return proc

    def err(self, name):
        return (self.root / f"{name}.err").read_text()

    # --- the daemon ---
    def daemon(self, env=None, script=None, **popen):
        log = open(self.root / "daemon.log", "a")
        self.addCleanup(log.close)
        popen.setdefault("stdout", log)
        popen.setdefault("stderr", log)
        proc = subprocess.Popen(["sh", str(script or DAEMON)], env={**self.env, **(env or {})}, start_new_session=True, **popen)
        self.procs.append(proc)
        return proc

    def daemon_log(self):
        return (self.root / "daemon.log").read_text()


class Watchdog(WatchdogBase):
    # --- which job is stopped, and when ---
    def test_only_the_largest_tree_stops_while_memory_stays_low(self):
        # the small job is first (slot 1): picking "the first tree" would stop it first
        small = self.gate("small", SMALL)
        big = self.gate("big", BIG)
        self.assertTrue(self.wait_for((self.root / "ready.big").exists, HANG_GUARD), "the big job has its memory")
        self.daemon()
        self.set(memory_pressure=self.LOW)
        big.wait(timeout=30)
        stopped_big = time.monotonic()
        self.assertEqual(big.returncode, 137, self.err("big"))
        time.sleep(1.2)  # one poll later
        self.assertIsNone(small.poll(), "the smaller job is still alive one poll later")
        small.wait(timeout=30)
        self.assertEqual(small.returncode, 137, self.err("small"))
        self.assertGreater(time.monotonic() - stopped_big, 1.0, "it took two more low readings")
        lines = [l for l in self.daemon_log().splitlines() if "stopped pid" in l]
        self.assertEqual(len(lines), 2, self.daemon_log())
        self.assertIn(f"(heavy-gate {big.pid}): free memory 4%, tree RSS ", lines[0])
        self.assertIn(f"(heavy-gate {small.pid}): free memory 4%, tree RSS ", lines[1])
        self.assertRegex(lines[0], r"heavy-gate-watchdog stopped pid \d+ \(heavy-gate \d+\): free memory 4%, tree RSS \d+ MB: sh .*job\.big\.sh")
        self.assertFalse(list(self.root.glob("heavy-gate.lock.stopped.*")), "no marker is left behind")

    @pruned
    def test_after_a_stop_the_next_one_needs_two_more_low_readings(self):
        small = self.gate("small", SMALL)
        big = self.gate("big", BIG)
        self.assertTrue(self.wait_for((self.root / "ready.big").exists, HANG_GUARD))
        self.daemon(env={"HEAVY_GATE_WATCH_POLL": "3"})
        self.set(memory_pressure=self.LOW)
        big.wait(timeout=30)
        stopped_big = time.monotonic()
        small.wait(timeout=30)
        gap = time.monotonic() - stopped_big
        self.assertEqual(small.returncode, 137, self.err("small"))
        self.assertGreater(gap, 5.0, "two more readings at 3 s each (one reading would take about 4 s with the stop itself)")

    @pruned
    def test_heavy_gate_says_the_watchdog_stopped_the_job_and_exits_137(self):
        job = self.gate("big", BIG)
        self.assertTrue(self.wait_for((self.root / "ready.big").exists, HANG_GUARD))
        self.daemon()
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        err = self.err("big")
        self.assertEqual(job.returncode, 137, err)
        self.assertEqual(err.count("the memory watchdog"), 1, err)
        self.assertIn("[heavy-gate] ERROR: the memory watchdog (heavy-gate-watchdog) stopped this job; exit 137 is not a failure of the job itself: free memory 4% (floor 10%), tree RSS ", err)

    def test_a_single_low_reading_does_nothing(self):
        job = self.held_job("a", 5)
        self.daemon()
        self.readings(self.LOW, self.OK)
        self.release_job(job)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 5, self.err("a"))
        self.assertNotIn("stopped pid", self.daemon_log())
        self.assertNotIn("the memory watchdog", self.err("a"))

    @pruned
    def test_low_readings_that_are_not_in_a_row_do_nothing(self):
        job = self.held_job("a", 5)
        self.daemon()
        self.readings(self.LOW, self.OK, self.LOW, self.OK, self.LOW, self.OK)
        self.release_job(job)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 5, self.err("a"))
        self.assertNotIn("stopped pid", self.daemon_log())

    @pruned
    def test_an_unreadable_reading_does_nothing_and_breaks_a_run_of_low_ones(self):
        job = self.held_job("a", 6)
        d = self.daemon()
        self.readings("FAIL", "EMPTY", "System-wide memory free percentage: lots%", self.LOW, "FAIL", self.LOW, "EMPTY", self.OK)
        self.release_job(job)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 6, self.err("a"))
        self.assertIsNone(d.poll(), "the daemon is still running")
        self.assertNotIn("stopped pid", self.daemon_log())

    @pruned
    def test_nothing_is_stopped_while_no_job_holds_the_gate(self):
        bystander = subprocess.Popen(["sleep", "300"], start_new_session=True)
        self.procs.append(bystander)
        d = self.daemon()
        self.set(memory_pressure=self.LOW)
        time.sleep(4.5)
        self.assertIsNone(bystander.poll(), "a process that is not under a holder is left alone")
        self.assertIsNone(d.poll())
        self.assertNotIn("stopped pid", self.daemon_log())

    @pruned
    def test_processes_that_are_not_under_a_holder_are_left_alone_even_if_bigger(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; x = b'x' * (200 * 1024 * 1024); time.sleep(300)"], start_new_session=True)
        self.procs.append(bystander)
        small = self.gate("small", SMALL)
        time.sleep(1)
        self.daemon()
        self.set(memory_pressure=self.LOW)
        small.wait(timeout=30)
        self.assertEqual(small.returncode, 137, self.err("small"))
        time.sleep(3)  # two more polls with memory still low and no holder left
        self.assertIsNone(bystander.poll(), "the bigger process outside the gate was not touched")

    # --- how it stops a tree ---
    @pruned
    def test_a_job_that_handles_term_runs_its_trap(self):
        marker = self.root / "trapped"
        job = self.gate("a", f"trap 'sleep 1; echo trapped > {marker}; exit 9' TERM\nwhile :; do sleep 0.1; done")
        self.daemon(env={"HEAVY_GATE_STOP_GRACE": "10"})
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, "exit 137 whatever the trap's non-zero status")
        self.assertEqual(marker.read_text().strip(), "trapped")

    def test_a_process_that_ignores_term_is_killed_after_the_grace_period(self):
        job = self.gate("a", "trap '' TERM\necho $$ > pid.a\n(trap '' TERM; exec sleep 300) &\necho $! > child.a\nwait")
        pid, child = self.pid_of("pid.a"), self.pid_of("child.a")
        self.daemon()
        began = time.monotonic()
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.assertGreaterEqual(time.monotonic() - began, 4.5, "two readings (about 2 s) plus the 3 s grace period")
        self.gone_soon(pid, child)

    def late_signal_daemon(self, pid):
        # One kill call gives no order among its pids, so this fake `kill` takes the worst one: in each TERM or KILL call, every other pid
        # first, then a second, then PID (the job's shell). It works because the watchdog calls the shell's `kill` builtin by name, which a
        # function overrides in sh; if the watchdog ever calls /bin/kill or `command kill`, these tests stop forcing the order.
        wrapper = self.root / "watchdog-late-signal.sh"
        wrapper.write_text(
            "kill() {\n"
            "  case $1 in -TERM|-KILL) sig=$1; shift; late=\n"
            "    for p in \"$@\"; do if [ \"$p\" = \"$LATE_PID\" ]; then late=$p; else command kill $sig \"$p\"; fi; done\n"
            "    [ -z \"$late\" ] || { sleep 1; command kill $sig \"$late\"; } ;;\n"
            "  *) command kill \"$@\" ;; esac\n"
            "}\n"
            f". '{DAEMON}'\n")
        self.daemon(env={"LATE_PID": str(pid)}, script=wrapper)

    def test_a_job_that_waits_for_its_children_is_not_reported_passed_when_killed(self):
        # dotfiles#1339: a shell's bare `wait` returns 0 when its children die. If the KILL reaches the child first and the shell runs
        # before its own KILL, the job exits 0 and heavy-gate keeps that 0 for a job it stopped. The job must still end 137.
        job = self.gate("a", "trap '' TERM\necho $$ > pid.a\n(trap '' TERM; exec sleep 300) &\necho $! > child.a\nwait")
        pid, child = self.pid_of("pid.a"), self.pid_of("child.a")
        self.late_signal_daemon(pid)
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.gone_soon(pid, child)

    def test_a_job_that_waits_for_its_children_is_not_reported_passed_when_termed(self):
        # The same race one step earlier: a shell that keeps the default TERM action and waits for a child that dies on TERM exits 0 if the
        # child's TERM lands first. The job must still end 137.
        job = self.gate("a", "echo $$ > pid.a\nsleep 300 &\necho $! > child.a\nwait")
        pid, child = self.pid_of("pid.a"), self.pid_of("child.a")
        self.late_signal_daemon(pid)
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.gone_soon(pid, child)

    @pruned
    def test_a_child_whose_parent_died_on_term_is_still_killed(self):
        # the parent exits on TERM, so the child is re-parented to launchd (no longer under the holder), and it ignores TERM
        job = self.gate("a", "(trap '' TERM; exec sleep 300) &\necho $! > child.a\ntrap 'exit 5' TERM\nwait")
        child = self.pid_of("child.a")
        self.daemon()
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.gone_soon(child)

    # --- the daemon survives its own trouble ---
    def stop_one_job(self, d, name="a"):
        self.set(memory_pressure=self.OK)  # a start needs memory free
        job = self.gate(name, SMALL)
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        return job

    @pruned
    def test_the_daemon_survives_a_closed_pipe_on_stdout_and_stderr(self):
        r, w = os.pipe()
        os.close(r)  # nobody reads: every write to stdout or stderr, from the first log line on, fails with EPIPE
        d = self.daemon(stdout=w, stderr=w)
        os.close(w)
        job = self.stop_one_job(d)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.assertIn("free memory 4%", self.err("a"), "the marker was written even though the log line could not be")
        self.assertIsNone(d.poll(), "the daemon is still running")
        job = self.stop_one_job(d, "b")
        self.assertEqual(job.returncode, 137, "and it stops the next job too")

    def test_the_daemon_survives_closed_stdout_and_stderr_descriptors(self):
        proc = subprocess.Popen(["sh", "-c", 'exec sh "$0" >&- 2>&-', str(DAEMON)], env=self.env, start_new_session=True, stdin=subprocess.DEVNULL)
        self.procs.append(proc)
        job = self.stop_one_job(proc)
        self.assertEqual(job.returncode, 137, self.err("a"))
        self.assertIn("free memory 4%", self.err("a"))
        self.assertIsNone(proc.poll())

    @pruned
    def test_a_failing_ps_does_nothing_and_the_daemon_carries_on(self):
        job = self.gate("a", SMALL)
        d = self.daemon(env={"PATH": f"{self.psbin}:{self.env['PATH']}"})
        (self.fake / "ps_fail").write_text("")
        self.set(memory_pressure=self.LOW)
        time.sleep(5)
        self.assertIsNone(job.poll(), "the job was not touched while ps failed")
        self.assertIsNone(d.poll(), "the daemon survived")
        (self.fake / "ps_fail").unlink()
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))

    def test_the_settings_must_be_whole_numbers(self):
        for var, value in (("WATCH_POLL", "fast"), ("WATCH_POLL", "0"), ("WATCH_POLL", "1.5"), ("STOP_FREE_PCT", "ten"), ("STOP_GRACE", "-1"), ("STOP_GRACE", "1234567")):
            with self.subTest(var, value=value):
                r = subprocess.run(["sh", str(DAEMON)], env={**self.env, f"HEAVY_GATE_{var}": value}, capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertIn(f"HEAVY_GATE_{var} must be", r.stderr)
        d = self.daemon(env={"HEAVY_GATE_WATCH_POLL": "01", "HEAVY_GATE_STOP_FREE_PCT": "08", "HEAVY_GATE_STOP_GRACE": "09"})
        time.sleep(1.5)
        self.assertIsNone(d.poll(), "leading zeros are decimal, not octal")

    # --- only real heavy-gate holders are touched ---
    def fake_holder(self, state, start=None):
        """A process that passes for a heavy-gate holder (`sh .../heavy-gate`) with one child (a sleep), and a waiter entry for it."""
        script = self.root / "fakegate" / "heavy-gate"
        script.parent.mkdir(exist_ok=True)
        script.write_text("#!/bin/sh\nsleep 300 &\necho $! > " + str(self.root / "child.fake") + "\nwait\n")
        proc = subprocess.Popen(["sh", str(script)], start_new_session=True)
        self.procs.append(proc)
        child = self.pid_of("child.fake")
        waiters = self.root / "heavy-gate.lock.waiters"
        waiters.mkdir(exist_ok=True)
        real_start = "_".join(subprocess.run(["ps", "-o", "lstart=", "-p", str(proc.pid)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"}).stdout.split()[:5])
        (waiters / str(proc.pid)).write_text(f"5\n{state}\n{self.root}\nfake job\n{real_start if start is None else start}\n")
        return proc, child, waiters / str(proc.pid), real_start

    def test_a_waiting_entry_is_not_a_holder_but_a_running_one_is(self):
        proc, child, entry, start = self.fake_holder("waiting")
        self.daemon()
        self.set(memory_pressure=self.LOW)
        time.sleep(4.5)
        self.assertTrue(self.alive(child), "a waiting entry is not a holder")
        entry.write_text(f"5\nrunning\n{self.root}\nfake job\n{start}\n")
        self.gone_soon(child)  # the same process, now marked running, is stopped: the check above was about the state

    def test_a_holder_whose_start_time_is_not_the_recorded_one_is_not_touched(self):
        proc, child, entry, start = self.fake_holder("running", start="Mon_Jan_1_00:00:00_1999")
        self.daemon()
        self.set(memory_pressure=self.LOW)
        time.sleep(4.5)
        self.assertTrue(self.alive(child), "a pid whose start time differs from the one heavy-gate recorded is a reused pid")
        entry.write_text(f"5\nrunning\n{self.root}\nfake job\n{start}\n")
        self.gone_soon(child)

    @pruned
    def test_a_callers_time_zone_or_locale_does_not_hide_a_job_from_the_daemon(self):
        # heavy-gate records its start time and the daemon (launchd: no TZ, C locale) reads it back: both must read it the same way
        locales = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split() if shutil.which("locale") else []
        cases = [("TZ=UTC", {"TZ": "UTC"}), ("TZ=Pacific/Auckland", {"TZ": "Pacific/Auckland"})]
        if "en_GB.UTF-8" in locales:
            cases.append(("LC_ALL=en_GB.UTF-8", {"LC_ALL": "en_GB.UTF-8"}))
        self.daemon(env={"TZ": "America/New_York"})
        for n, (label, env) in enumerate(cases):
            with self.subTest(label):
                self.set(memory_pressure=self.OK)  # a start needs memory free
                job = self.gate(f"c{n}", SMALL, env=env)
                self.set(memory_pressure=self.LOW)
                job.wait(timeout=30)
                self.assertEqual(job.returncode, 137, self.err(f"c{n}"))

    @pruned
    def test_a_forged_slot_link_to_a_process_that_is_not_heavy_gate_is_not_followed(self):
        # `nvim /x/executable_heavy-gate`: the script's path is an argument of something else
        editor = self.root / "fakeeditor" / "executable_heavy-gate"
        editor.parent.mkdir()
        editor.write_text("import subprocess, time\nc = subprocess.Popen(['sleep', '300'])\nopen(" + repr(str(self.root / "child.editor")) + ", 'w').write(str(c.pid))\ntime.sleep(300)\n")
        proc = subprocess.Popen(["nvim", str(editor)], executable=sys.executable, start_new_session=True)
        self.procs.append(proc)
        child = self.pid_of("child.editor")
        os.symlink(str(proc.pid), self.lock)
        d = self.daemon()
        self.set(memory_pressure=self.LOW)
        time.sleep(4.5)
        self.assertIsNone(proc.poll(), "the editor was left alone")
        self.assertTrue(self.alive(child), "and so was its child")
        self.assertIsNone(d.poll())
        self.assertNotIn("stopped pid", self.daemon_log())

    def test_a_forged_slot_link_to_any_other_process_is_not_followed_either(self):
        other = subprocess.Popen(["sh", "-c", "sleep 300 & echo $! > " + str(self.root / "child.other") + "; wait"], start_new_session=True)
        self.procs.append(other)
        child = self.pid_of("child.other")
        os.symlink(str(other.pid), self.lock)
        self.daemon()
        self.set(memory_pressure=self.LOW)
        time.sleep(4.5)
        self.assertTrue(self.alive(child))
        self.assertIsNone(other.poll())

    @pruned
    def test_a_process_that_is_not_the_one_named_but_has_its_pid_is_not_signalled(self):
        # after TERM the parent exits and the child (ignoring TERM) is re-parented; ps now says its pid has another start time (a reused pid)
        job = self.gate("a", "(trap '' TERM; exec sleep 300) &\necho $! > child.a\ntrap 'exit 5' TERM\nwait")
        child = self.pid_of("child.a")
        (self.fake / "ps_reuse_pid").write_text(f"{child}\n")
        self.daemon(env={"PATH": f"{self.psbin}:{self.env['PATH']}"})
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, self.err("a"))
        time.sleep(5)  # past the 3 s grace period
        self.assertTrue(self.alive(child), "a process with a different start time is not the one that was named, so it is not KILLed")

    # --- marker and heartbeat ---
    @pruned
    def test_a_marker_that_is_a_symlink_is_not_written_through(self):
        job = self.gate("a", SMALL)
        victim = self.root / "victim"
        victim.write_text("keep\n")
        os.symlink(str(victim), self.root / f"heavy-gate.lock.stopped.{job.pid}")
        self.daemon()
        self.set(memory_pressure=self.LOW)
        job.wait(timeout=30)
        self.assertEqual(victim.read_text(), "keep\n", "nothing was written through the link")
        self.assertIn("is a symlink", self.daemon_log())
        self.assertEqual(job.returncode, 143, "no marker was written, so heavy-gate reports the job's own status: " + self.err("a"))
        self.assertNotIn("(heavy-gate-watchdog)", self.err("a"), "heavy-gate does not read a symlink either")

    def test_a_stale_marker_of_an_earlier_process_does_not_turn_the_exit_into_137(self):
        err = open(self.root / "stale.err", "w")
        self.addCleanup(err.close)
        proc = subprocess.Popen(["sh", "-c", f'echo stale > {self.root}/heavy-gate.lock.stopped.$$; exec sh "$0" -- sh -c "exit 3"', str(SCRIPT)],
                                env=self.env, stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
        self.procs.append(proc)
        proc.wait(timeout=30)
        self.assertEqual(proc.returncode, 3, (self.root / "stale.err").read_text())
        self.assertNotIn("(heavy-gate-watchdog)", (self.root / "stale.err").read_text())
        self.assertFalse(list(self.root.glob("heavy-gate.lock.stopped.*")))

    @pruned
    def test_a_job_that_exited_0_keeps_0_even_if_the_marker_is_there(self):
        # the race: the daemon writes the marker, then the job finishes on its own with 0 before (or as) TERM arrives
        job = self.gate("a", f"echo 'free memory 4%, tree RSS 80 MB, pid 1' > {self.root}/heavy-gate.lock.stopped.$PPID\nexit 0")
        job.wait(timeout=30)
        err = self.err("a")
        self.assertEqual(job.returncode, 0, err)
        self.assertIn("sent TERM to this job, but the job had already exited 0; keeping exit 0: free memory 4%", err)
        self.assertFalse(list(self.root.glob("heavy-gate.lock.stopped.*")))
        job = self.gate("b", f"echo 'free memory 4%, tree RSS 80 MB, pid 1' > {self.root}/heavy-gate.lock.stopped.$PPID\nexit 4")
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 137, "a non-zero status with the marker is a stopped job: " + self.err("b"))

    def heartbeat(self):
        return self.root / "heavy-gate.lock.watchdog"

    @pruned
    def test_the_daemon_rewrites_a_heartbeat_every_poll(self):
        self.daemon()
        self.assertTrue(self.wait_for(self.heartbeat().exists, HANG_GUARD))
        self.assertEqual(self.heartbeat().read_text().strip(), "1", "it says its poll interval")
        first = self.heartbeat().stat().st_mtime
        self.assertTrue(self.wait_for(lambda: self.heartbeat().stat().st_mtime > first, HANG_GUARD), "and rewrites it every poll")

    def test_heavy_gate_warns_when_the_heartbeat_is_missing_or_older_than_three_polls(self):
        warning = "memory watchdog not running; this job is admitted unwatched"
        job = self.gate("none", "exit 0")
        job.wait(timeout=30)
        self.assertIn(warning, self.err("none"), "no heartbeat file")
        # The heartbeat says a 100 s poll, so the limit is 300 s: 2.5 polls old must not warn, 3.5 polls old must. The poll is long so
        # the gate's own start (capped at 30 s below) cannot carry either age across a 2, 3 or 4-poll line on a loaded machine (a 5 s poll
        # with a 10 s heartbeat did, after 8.8 s). So a limit of 2 polls (warns at 250 s), of 4 polls (silent at 350 s), and the default
        # 5 s poll in place of the file's (warns at 250 s) all fail.
        for name, age, warns in (("fresh", 250, False), ("stale", 350, True)):
            self.heartbeat().write_text("100\n")
            now = time.time()
            os.utime(self.heartbeat(), (now - age, now - age))
            job = self.gate(name, "exit 0")
            job.wait(timeout=30)
            self.assertEqual(warning in self.err(name), warns, f"heartbeat {age} s old, poll 100 s: " + self.err(name))
        self.daemon()
        self.assertTrue(self.wait_for(lambda: self.heartbeat().exists() and time.time() - self.heartbeat().stat().st_mtime < 2, 10))
        job = self.gate("live", "exit 0")
        job.wait(timeout=30)
        self.assertNotIn(warning, self.err("live"), "a running daemon's heartbeat")

    @pruned
    def test_an_idle_daemon_forks_nothing_but_sleep(self):
        spy = self.root / "spy"
        spy.mkdir()
        for name in ("ps", "readlink", "awk", "tr", "memory_pressure", "kill", "cat", "id"):
            (spy / name).write_text(f'#!/bin/sh\necho {name} >> "$FAKE/calls"\nexit 0\n')
            (spy / name).chmod(0o755)
        d = self.daemon(env={"PATH": f"{spy}:{self.env['PATH']}"})
        self.set(memory_pressure=self.LOW)
        time.sleep(3.5)
        self.assertIsNone(d.poll())
        self.assertFalse((self.fake / "calls").exists(), "nothing ran but the shell's own builtins and sleep: " + ((self.fake / "calls").read_text() if (self.fake / "calls").exists() else ""))
        self.assertTrue(self.heartbeat().exists())

    # --- heavy-gate's side ---
    @pruned
    def test_heavy_gate_reports_a_stop_by_the_watchdog_and_exits_137(self):
        # the daemon's marker, written by the job for its parent (heavy-gate) just before it dies of TERM
        job = self.gate("a", f"echo 'free memory 4% (floor 10%), tree RSS 80 MB, pid 1' > {self.root}/heavy-gate.lock.stopped.$PPID\nkill -TERM $$")
        job.wait(timeout=30)
        err = self.err("a")
        self.assertEqual(job.returncode, 137, err)
        self.assertIn("[heavy-gate] ERROR: the memory watchdog (heavy-gate-watchdog) stopped this job; exit 137 is not a failure of the job itself: free memory 4% (floor 10%), tree RSS 80 MB, pid 1", err)
        self.assertFalse(list(self.root.glob("heavy-gate.lock.stopped.*")), "heavy-gate removes the marker")

    @pruned
    def test_without_the_marker_heavy_gate_exits_with_the_jobs_own_status(self):
        job = self.gate("a", "kill -TERM $$")
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 143, self.err("a"))
        self.assertNotIn("(heavy-gate-watchdog)", self.err("a"))
        job = self.gate("b", "exit 3")
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 3)

    @pruned
    def test_a_group_sigkill_of_the_caller_still_kills_the_job(self):
        # Pi's process.kill(-pid, SIGKILL): the job is in the caller's process group, as on main
        job = self.gate("a", "echo $$ > pid.a\n(exec sleep 300) &\necho $! > child.a\nwait")
        pid, child = self.pid_of("pid.a"), self.pid_of("child.a")
        os.killpg(job.pid, signal.SIGKILL)
        job.wait(timeout=10)
        self.gone_soon(pid, child)

    # --- the suite catches a daemon that picks wrongly ---
    def test_mutation_always_picking_the_first_tree_is_caught(self):
        src = DAEMON.read_text()
        old = 'if (best == "" || total > bestrss) {'
        self.assertIn(old, src, "the selection line the mutation replaces")
        mutant = self.root / "mutant"
        mutant.write_text(src.replace(old, 'if (best == "") {'))
        r = subprocess.run([sys.executable, "-m", "unittest", "test_watchdog.Watchdog.test_only_the_largest_tree_stops_while_memory_stays_low"],
                           cwd=Path(__file__).parent, env={**os.environ, "HEAVY_GATE_WATCHDOG_SCRIPT": str(mutant)}, capture_output=True, text=True, timeout=180)
        self.assertNotEqual(r.returncode, 0, "the mutant passed the largest-tree test:\n" + r.stderr)
        self.assertIn("FAILED", r.stderr)


class Install(unittest.TestCase):
    PLIST = REPO / "Library/LaunchAgents/local.heavy-gate-watchdog.plist.tmpl"
    LOAD = REPO / "run_onchange_after_72_heavy_gate_watchdog_launchd.sh.tmpl"

    def render(self, path):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("data:\n  profile: personal\n")
            r = subprocess.run(["chezmoi", "--source", str(REPO), "--config", str(cfg), "--config-format", "yaml", "execute-template"],
                               input=path.read_text(), capture_output=True, text=True, timeout=60, env={**os.environ, "HOME": tmp})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
    def test_the_plist_runs_the_daemon_forever_and_logs_to_library_logs(self):
        plist = plistlib.loads(self.render(self.PLIST).encode())
        self.assertEqual(plist["Label"], "local.heavy-gate-watchdog")
        self.assertIs(plist["KeepAlive"], True)
        self.assertIs(plist["RunAtLoad"], True)
        self.assertEqual(plist["ProgramArguments"][0], "/bin/sh")
        self.assertTrue(plist["ProgramArguments"][1].endswith("/.local/bin/heavy-gate-watchdog"), plist["ProgramArguments"])
        for key in ("StandardOutPath", "StandardErrorPath"):
            self.assertIn("/Library/Logs/", plist[key])
        self.assertNotIn("StartInterval", plist)

    @unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
    def test_the_load_script_renders_loads_the_agent_and_reruns_when_the_daemon_changes(self):
        script = self.render(self.LOAD)
        r = subprocess.run(["sh", "-n"], input=script, text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("local.heavy-gate-watchdog", script)
        self.assertIn("launchd_bootstrap", script, "the load goes through the shared wait-then-bootstrap helper")
        self.assertIn("launchd_wait_gone", script)
        self.assertIn("launchctl bootout", script)
        # run_onchange: the rendered text must change when the plist or the daemon does
        import hashlib
        for source in (self.PLIST, REPO / "dot_local/bin/executable_heavy-gate-watchdog"):
            self.assertIn(hashlib.sha256(source.read_bytes()).hexdigest(), script, source.name)

    def test_the_daemon_is_not_deployed_off_macos(self):
        ignore = (REPO / ".chezmoiignore").read_text()
        for name in (".local/bin/heavy-gate-watchdog", "Library/LaunchAgents/local.heavy-gate-watchdog.plist", "72_heavy_gate_watchdog_launchd.sh"):
            self.assertIn(name, ignore)


if __name__ == "__main__":
    unittest.main()
