"""Black-box tests for dot_local/bin/executable_heavy-gate.

HEAVY_GATE_SCRIPT points the suite at a mutated copy (see mutate.py).

The real script runs as a real process. Only the host's figures are scripted: sysctl, memory_pressure, vm_stat and uname are
small fakes first on PATH that print whatever the test wrote to files (df too, for the disk floor), so a busy or quiet Mac can be simulated on any machine.
"""
import json
import os
import shutil
import sqlite3
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from fake_clock import FakeClock, Hold  # noqa: E402
from old_suite import pruned  # noqa: E402

SCRIPT = Path(os.environ.get("HEAVY_GATE_SCRIPT") or Path(__file__).resolve().parents[2] / "dot_local/bin/executable_heavy-gate")
# The central-rank reader the gate calls by name (dotfiles PR #76). Tests put it on PATH as workstream-rank when they want the rank on.
RANK_READER = Path(__file__).resolve().parents[2] / "dot_local/bin/executable_workstream-rank"
RANK_SHARE = Path(__file__).resolve().parents[2] / "dot_local/share"   # holds workstream-rank/thread_rank.py, which the reader finds at ../share from its bin folder
# The gate as it was before the second slot (PR #69), frozen: jobs already running when the new version is installed still run it.
# Kept unmodified under fixtures/ as sample data (not test code); the compatibility tests run it under FakeClock.
OLD_SCRIPT = Path(__file__).resolve().parent / "fixtures/heavy-gate-v69.sh"

# A fake prints a figure file without starting `cat`: the gate runs these tens of times a test, and each start is a process. rd FILE prints exactly
# what `cat FILE` prints (the lines as they are, no newline added to a last line that has none) and leaves a file it cannot read to `cat`.
RD = '''rd() { [ -r "$1" ] || { cat "$1"; return; }; while IFS= read -r l; do printf '%s\\n' "$l"; done < "$1"; [ -z "$l" ] || printf %s "$l"; }
'''
FAKES = {
    "uname": 'echo Darwin',
    "sysctl": RD + '''case "$2" in
  vm.loadavg) rd "$FAKE/loadavg"; echo read >> "$FAKE/loadavg_reads" ;;
  hw.ncpu) if [ -f "$FAKE/ncpu" ]; then cat "$FAKE/ncpu"; else echo 8; fi ;;
  vm.swapusage) rd "$FAKE/swapusage" ;;
  kern.memorystatus_vm_pressure_level) v=$(rd "$FAKE/pressure"); echo "$v"; echo read >> "$FAKE/pressure_reads"
    if [ -f "$FAKE/on_pressure" ]; then sh "$FAKE/on_pressure"; fi ;;
esac''',
    "df": RD + '''for p; do :; done
q=$p; s=; while case $q in */*) true ;; *) false ;; esac; do s=$s${q%%/*}_; q=${q#*/}; done   # printf %s "$p" | tr / _
f="$FAKE/df$s$q"
if [ -f "$f" ]; then
  { IFS= read -r a; IFS= read -r b; } < "$f" || true
  if [ "$a" = MISSING ] && [ -z "$b" ]; then echo "df: $p: No such file or directory" >&2; exit 1; fi
  rd "$f"
else rd "$FAKE/df"; fi''',
    "memory_pressure": RD + 'rd "$FAKE/memory_pressure"\nif [ -f "$FAKE/on_memory_pressure" ]; then sh "$FAKE/on_memory_pressure"; fi',
    # the gate no longer reads vm_stat; the frozen v69 gate in OLD_SCRIPT does
    "vm_stat": '''n=$(cat "$FAKE/swapouts")
[ -f "$FAKE/swapouts_step" ] && echo $((n + $(cat "$FAKE/swapouts_step"))) > "$FAKE/swapouts"
echo "Swapouts:      $n."''',
}

DF_HEADER = "Filesystem   1024-blocks      Used Available Capacity iused      ifree %iused  Mounted on"


def df_output(free_gb, mount="/System/Volumes/Data"):
    """What `df -k $HOME` prints on macOS for a volume with this much free space (GiB; the blocks are 1 TiB)."""
    kb = int(free_gb * 1048576)
    total = 1024 * 1048576
    return f"{DF_HEADER}\n/dev/disk3s5   {total} {total - kb} {kb}    99% 1234567 9876543   11%   {mount}"


# A wait for something that must happen is a hang guard, not a measure: a loaded host can take far longer than any figure a test could pick.
HANG_GUARD = 120

QUIET = {
    "loadavg": "{ 2.10 3.00 4.00 }",
    "swapusage": "total = 8192.00M  used = 1000.00M  free = 7192.00M  (encrypted)",
    "pressure": "1",
    "memory_pressure": "System-wide memory free percentage: 62%",
    "swapouts": "5000",
    "df": df_output(500),   # plenty free; tests of the disk floor use set_free
}


def group_alive(pgid):
    """True while a process of group `pgid` runs (a zombie waiting to be reaped does not count: it can no longer write)."""
    if os.path.isdir("/proc/self"):
        for entry in os.listdir("/proc"):
            if not entry.isdigit():
                continue
            try:
                with open("/proc/%s/stat" % entry) as f:
                    fields = f.read().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if fields[0] != "Z" and int(fields[2]) == pgid:
                return True
        return False
    ps = next(p for p in ("/bin/ps", "/usr/bin/ps") if os.path.exists(p))
    rows = subprocess.run([ps, "-A", "-o", "pgid=,stat="], capture_output=True, text=True).stdout.split("\n")
    return any(r.split()[:1] == [str(pgid)] and not r.split()[1].startswith("Z") for r in rows if len(r.split()) >= 2)


class HeavyGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.fake = root / "fake"
        self.fake.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in FAKES.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
        self.set(**QUIET)
        # a workstream-rank installed on this host is not on the test's PATH: tests that want one put it there
        host_path = [d for d in os.environ["PATH"].split(":") if not (Path(d) / "workstream-rank").exists()]
        # nothing from the real shell leaks in: not the gate's settings, not this thread's id or the real rank file
        env = {k: v for k, v in os.environ.items() if not k.startswith("HEAVY_GATE_") and k not in ("T3CODE_THREAD_ID", "WORKSTREAM_RANK_FILE")}
        self.env = {**env, "PATH": ":".join([str(bin_dir), *host_path]), "FAKE": str(self.fake), "HEAVY_GATE_LOCK": str(root / "heavy-gate.lock"),
                    "HEAVY_GATE_CHECK_WINDOW": "1", "HEAVY_GATE_SWAP_WINDOW": "1", "HEAVY_GATE_POLL": "1", "HEAVY_GATE_PRIORITIES": str(root / "priorities"),
                    "HEAVY_GATE_SLOTS_FILE": str(root / "slots"), "HEAVY_GATE_VOLUMES_FILE": str(root / "volumes"), "HEAVY_GATE_MAX_LOAD_FILE": str(root / "max-load"),
                    "HEAVY_GATE_MAX_IO_PRESSURE_FILE": str(root / "max-io-pressure"), "HEAVY_GATE_LOG": str(root / "log.jsonl"),
                    "WORKSTREAM_RANK_FILE": str(root / "rank"),
                    # The gate cuts the rank reader off after 2 s (HEAVY_GATE_RANK_TIMEOUT). A test that asks which number a job gets must not depend on how busy
                    # the machine is: CI runs 16 of these tests at once on 4 CPUs, and a reader cut off there gives 1005 instead of the rank. The tests of the cut-off set their own.
                    "HEAVY_GATE_RANK_TIMEOUT": "120",
                    # the rank reader walks no real thread tree and writes no real log: no database, a scratch state folder (tests that walk give their own)
                    "WORKSTREAM_RANK_T3_DB": str(root / "no-t3.sqlite"), "WORKSTREAM_RANK_STATE_DIR": str(root / "rank-state")}
        self.bin = bin_dir
        self.clock = FakeClock(root, self.env)
        self.addCleanup(self.clock.close)
        self.rank_file = root / "rank"
        self.lock = root / "heavy-gate.lock"
        self.lock2 = root / "heavy-gate.lock.2"
        self.lock3 = root / "heavy-gate.lock.3"
        self.slots_file = root / "slots"
        self.volumes_file = root / "volumes"
        self.max_load_file = root / "max-load"
        self.log_file = root / "log.jsonl"
        self.waiters = root / "heavy-gate.lock.waiters"
        self.priorities = root / "priorities"

    def set(self, **figures):
        for key, value in figures.items():
            (self.fake / key).write_text(value + "\n")

    def set_free(self, free_gb, mount="/System/Volumes/Data"):
        """Fake `df`: written to a temp name, then renamed, so the gate never reads half a file."""
        tmp = self.fake / "df.new"
        tmp.write_text(df_output(free_gb, mount) + "\n")
        os.replace(tmp, self.fake / "df")

    def watch(self, *paths):
        """The volumes file: one path per line."""
        self.volumes_file.write_text("".join(f"{p}\n" for p in paths))

    def set_volume(self, path, free_gb):
        """Fake `df <path>` for a watched volume that is mounted there with this much free space."""
        tmp = self.fake / "df.new"
        tmp.write_text(df_output(free_gb, path) + "\n")
        os.replace(tmp, self.fake / ("df" + path.replace("/", "_")))

    def unmount(self, path):
        """Fake `df <path>` for a path that is not there (what df prints and does when the volume is not mounted)."""
        tmp = self.fake / "df.new"
        tmp.write_text("MISSING\n")
        os.replace(tmp, self.fake / ("df" + path.replace("/", "_")))

    def gate(self, *args, timeout=30, script=SCRIPT, **extra):
        extra.setdefault("cwd", self.tmp.name)   # see start()
        return subprocess.run(["sh", str(script), *args], env={**self.env, **extra.pop("env", {})}, text=True, capture_output=True, timeout=timeout, **extra)

    def start(self, *args, script=SCRIPT, env=None, cwd=None):
        # A job runs in the test's temp dir unless the test names one: priority rules match the directory, so the checkout's path
        # (for example one with "coordinator" in it) must not decide a job's number.
        return subprocess.Popen(["sh", str(script), *args], env={**self.env, **(env or {})}, cwd=cwd or self.tmp.name, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)

    def hold(self, name, script=SCRIPT, env=None, cwd=None):
        """A heavy job that runs until released. Returns once it is running (it passed its check and holds a slot)."""
        started = Path(self.tmp.name) / f"{name}.started"
        release = Hold(Path(self.tmp.name) / f"{name}.release")
        self.addCleanup(release.close)
        job = self.start("--wait", "30", "--", "sh", "-c", f"touch {started}; {release.cmd}", script=script, env=env, cwd=cwd)
        self.addCleanup(self.finish, job, release)
        self.assertTrue(self.wait_for(started.exists, 120), f"{name} is running")
        return job, release

    @staticmethod
    def finish(job, release):
        release.release()
        try:
            job.wait(timeout=30)
        finally:
            HeavyGate.end_job(job)

    @staticmethod
    def end_job(job):
        """End a job from start() and everything it started, then wait until none of them is left. A job is its own session (start_new_session), so
        its process group is its own pid: killing only the gate's shell left a fake it had just started (sysctl appends to $FAKE/loadavg_reads) writing
        into the test's folder while the folder was being removed."""
        try:
            os.killpg(job.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        job.wait()
        end = time.monotonic() + 10
        while group_alive(job.pid):  # safety-deadline: a killed group must be gone; this raises when it is not
            if time.monotonic() > end:
                raise AssertionError("processes of job %d's group still run 10 s after it was killed" % job.pid)
            time.sleep(0.01)
        for stream in (job.stdout, job.stderr):
            if stream:
                stream.close()

    def wait_for(self, condition, seconds=120):   # waiting for something that must happen: a hang guard, not a measure (a loaded host can take far longer than any figure)
        end = time.monotonic() + seconds
        while time.monotonic() < end:  # safety-deadline: a hang guard; a wait that runs out fails the test
            if condition():
                return True
            time.sleep(0.05)
        raise AssertionError(f"nothing changed in {seconds} s: {condition}")

    def refusals(self):
        """How many tries the gate has logged as refused (one line per try in the log)."""
        try:
            return self.log_file.read_text().count('"event":"refused"')
        except FileNotFoundError:
            return 0

    def retried(self, tries=2, since=0):
        """Waits until the gate has been refused `tries` times since `since` refusals: it tried, slept a poll, and tried again."""
        if self.clock.is_paused():
            self.assertTrue(self.wait_for(lambda: self.refusals() >= since + 1), "the job made its first try")
            while self.refusals() < since + tries:
                self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
            return
        self.assertTrue(self.wait_for(lambda: self.refusals() >= since + tries), "the job was refused and tried again")

    def virtual_clock(self, start=1_000_000):
        """Reset the shared controlled clock (`tests/support/fake_clock.py`) to `start`."""
        self.clock.reset(start)

    def now(self):
        return self.clock.now()

    # --- one check ---
    @pruned
    def test_quiet_host_is_allowed(self):
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[heavy-gate] INFO: allowed", result.stderr)

    @pruned
    def test_each_rule_refuses_on_its_own(self):
        cases = [
            ({"pressure": "4"}, "memory pressure level 4 (needs 1 to 2)"),
            ({"pressure": "3"}, "memory pressure level 3 (needs 1 to 2)"),
            ({"pressure": "0"}, "memory pressure level 0"),
            ({"pressure": "2.5"}, "memory pressure level 2.5"),
            ({"pressure": "-1"}, "memory pressure level -1"),
            ({"pressure": ""}, "memory pressure level unreadable"),
            ({"pressure": "1x"}, "memory pressure level 1x"),
            ({"memory_pressure": "System-wide memory free percentage: 20%"}, "memory free 20% (needs >= 30%)"),
            ({"memory_pressure": "System-wide memory free percentage: 29%"}, "memory free 29% (needs >= 30%)"),
            ({"memory_pressure": ""}, "memory free unreadable"),
            ({"memory_pressure": "System-wide memory free percentage: lots%"}, "memory free lots%"),
        ]
        for figures, expected in cases:
            with self.subTest(expected):
                self.set(**QUIET)
                self.set(**figures)
                result = self.gate()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"refused: {expected}", result.stderr)

    @pruned
    def test_level_2_is_admitted_when_memory_free_is_at_least_30_percent(self):
        # owner decision 2026-10-30: level 2 (warn) admits like level 1 while memory free is 30% or more; the Mac sat at level 2 and 40% free
        for free in ("30", "40", "100"):
            with self.subTest(free):
                self.set(pressure="2", memory_pressure=f"System-wide memory free percentage: {free}%")
                self.assertEqual(self.gate().returncode, 0)
                marker = Path(self.tmp.name) / f"ran{free}"
                result = self.gate("--", "touch", str(marker))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(marker.exists(), "a job runs at level 2")

    @pruned
    def test_level_2_with_too_little_memory_free_is_refused(self):
        for free in ("29", "20"):
            with self.subTest(free):
                self.set(pressure="2", memory_pressure=f"System-wide memory free percentage: {free}%")
                result = self.gate()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"refused: memory free {free}% (needs >= 30%)", result.stderr)
                self.assertNotIn("memory pressure level", result.stderr, "the level is fine; only memory free refuses")

    @pruned
    def test_level_2_admits_a_second_and_a_third_start(self):
        self.hold("a")
        self.set(pressure="2", memory_pressure="System-wide memory free percentage: 40%")
        self.assertEqual(self.gate("--", "true").returncode, 0, "slot 2 at level 2")
        self.hold("b")
        self.assertEqual(self.gate("--", "true").returncode, 0, "slot 3 at level 2")
        self.hold("c")
        self.assertEqual(self.gate("--", "true").returncode, 75, "three hold the gate: the slot cap still refuses")

    @pruned
    def test_level_2_on_both_readings_and_a_turn_to_2_during_the_window_admit(self):
        for start, hook in (("2", 'echo 2 > "$FAKE/pressure"'), ("1", 'echo 2 > "$FAKE/pressure"'), ("2", 'echo 1 > "$FAKE/pressure"')):
            with self.subTest(f"{start} then {hook}"):
                self.set(**QUIET)
                self.set(pressure=start)
                (self.fake / "pressure_reads").unlink(missing_ok=True)
                (self.fake / "on_pressure").write_text(f'rm -f "$FAKE/on_pressure"\n{hook}\n')
                result = self.gate("--", "true")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len((self.fake / "pressure_reads").read_text().split()), 2, "read before and after the window")

    @pruned
    def test_the_edges_of_the_two_memory_rules_are_allowed(self):
        # level 1 and exactly 30% free are fine; so is 100% free
        for free in ("30", "31", "100"):
            with self.subTest(free):
                self.set(memory_pressure=f"System-wide memory free percentage: {free}%")
                result = self.gate()
                self.assertEqual(result.returncode, 0, result.stderr)

    # Figures that used to refuse a start and no longer do (owner decision 2026-10-26: memory pressure gates; 2026-11-07 added the
    # 5-minute load average, tested below, so the 1-minute and 15-minute figures are still ignored). Each one is bad
    # enough to have refused before; memory pressure stays quiet in all of them.
    RELAXED = [
        ("load1 12.40", {"loadavg": "{ 12.40 9.00 5.00 }"}),
        ("load1 8.00", {"loadavg": "{ 8.00 1.00 1.00 }"}),
        ("load1 40 with a quiet 5-minute figure", {"loadavg": "{ 40.00 3.00 3.00 }"}),
        ("load15 40 with a quiet 5-minute figure", {"loadavg": "{ 3.00 3.00 40.00 }"}),
        ("load1 not a number", {"loadavg": "{ nonsense 1 1 }"}),
        ("swap free 330 MB (the owner's machine on 2026-10-26)", {"swapusage": "total = 4096.00M  used = 3765.62M  free = 330.38M  (encrypted)"}),
        ("swap free 499 MB", {"swapusage": "total = 8192.00M  used = 7693.00M  free = 499.00M  (encrypted)"}),
        ("swap free 0 MB", {"swapusage": "total = 8192.00M  used = 8192.00M  free = 0.00M  (encrypted)"}),
        ("swap free 0.25G", {"swapusage": "total = 8.00G  used = 7.75G  free = 0.25G  (encrypted)"}),
        ("swap free not a number", {"swapusage": "total = 1M  used = 1M  free = lots  (encrypted)"}),
        ("swap free with a bad unit", {"swapusage": "total = 9000M  used = 1M  free = 2000oops  (encrypted)"}),
        ("swap figure missing", {"swapusage": ""}),
        ("Swapouts rising", {"swapouts_step": "40"}),
        ("Swapouts unreadable", {"swapouts": ""}),
        ("Swapouts malformed", {"swapouts": "many"}),
    ]

    def set_relaxed(self, figures):
        self.set(**QUIET)
        (self.fake / "swapouts_step").unlink(missing_ok=True)
        self.set(**figures)

    @pruned
    def test_the_removed_checks_no_longer_refuse_a_check(self):
        for name, figures in self.RELAXED:
            with self.subTest(name):
                self.set_relaxed(figures)
                result = self.gate()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("INFO: allowed", result.stderr)
                for word in ("load1", "5-minute load", "swap free", "Swapouts"):
                    self.assertNotIn(f"refused: {word}", result.stderr)

    @pruned
    def test_the_removed_checks_no_longer_stop_a_command(self):
        for name, figures in self.RELAXED:
            with self.subTest(name):
                self.set_relaxed(figures)
                marker = Path(self.tmp.name) / "ran"
                marker.unlink(missing_ok=True)
                result = self.gate("--wait", "0", "--", "touch", str(marker))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(marker.exists(), "the job ran")

    @pruned
    def test_all_the_removed_checks_at_their_worst_at_once_still_admit_and_run(self):
        self.set(loadavg="{ 90.00 3.00 70.00 }", swapusage="total = 4096.00M  used = 4096.00M  free = 0.00M  (encrypted)")
        (self.fake / "swapouts_step").write_text("500\n")
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())

    @pruned
    def test_the_removed_checks_going_bad_during_the_check_window_do_not_refuse(self):
        # swap and Swapouts are not read again after the window: turning bad between the readings changes nothing
        (self.fake / "on_pressure").write_text('rm -f "$FAKE/on_pressure"\n'
                                               'echo "{ 30.00 3.00 10.00 }" > "$FAKE/loadavg"\n'
                                               'echo "total = 8192.00M  used = 8192.00M  free = 0.00M  (encrypted)" > "$FAKE/swapusage"\n'
                                               'echo 100 > "$FAKE/swapouts_step"\n')
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())
        self.assertEqual((self.fake / "loadavg").read_text().split()[1], "30.00", "the hook ran, between the two readings")
        self.assertEqual(self.fake.joinpath("swapouts_step").read_text().strip(), "100")

    @pruned
    def test_a_host_that_turns_bad_during_the_check_window_is_refused_on_each_rule(self):
        # both memory rules are read again after the window; a first reading that was fine is not enough
        cases = [
            ("on_pressure", 'echo 4 > "$FAKE/pressure"', "memory pressure level 4"),
            ("on_memory_pressure", 'echo "System-wide memory free percentage: 12%" > "$FAKE/memory_pressure"', "memory free 12%"),
        ]
        for name, hook, expected in cases:
            with self.subTest(expected):
                self.set(**QUIET)
                (self.fake / name).write_text(f'rm -f "$FAKE/{name}"\n{hook}\n')
                marker = Path(self.tmp.name) / "ran"
                result = self.gate("--", "touch", str(marker))
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse(self.lock.is_symlink(), "a refused start gives its slot back")

    @pruned
    def test_the_two_readings_are_20_seconds_apart(self):
        # the real window, not the tests' 1 second: the pressure level is read at the start and the end of the check
        del self.env["HEAVY_GATE_CHECK_WINDOW"]
        self.virtual_clock()   # the gate's sleep moves a clock the test reads: the window is what the gate asks to sleep, not how long a host takes to
        (self.fake / "on_pressure").write_text('date +%s >> "$FAKE/pressure_times"\n')
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = (int(t) for t in (self.fake / "pressure_times").read_text().split())
        self.assertEqual(second - first, 20)

    def test_a_bad_window_or_poll_is_a_usage_error(self):
        for name in ("HEAVY_GATE_CHECK_WINDOW", "HEAVY_GATE_POLL"):
            with self.subTest(name):
                self.env[name] = "soon"
                result = self.gate()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(name, result.stderr)
                self.env[name] = "1"

    @pruned
    def test_every_broken_rule_is_reported(self):
        self.set(pressure="4", memory_pressure="System-wide memory free percentage: 5%")
        result = self.gate()
        self.assertEqual(result.returncode, 1)
        for expected in ("memory pressure level 4", "memory free 5%"):
            self.assertIn(expected, result.stderr)

    def test_a_check_says_the_rule_and_what_it_no_longer_checks(self):
        for figures in ({}, {"pressure": "4"}):
            with self.subTest(figures):
                self.set(**QUIET)
                self.set(**figures)
                result = self.gate()
                self.assertIn("a start is admitted on free disk space, memory pressure and the 5-minute load average: >= 15 GB free on the volume that holds $HOME, level 1 to 2", result.stderr)
                self.assertIn("memory free >= 30%", result.stderr)
                self.assertIn("two readings 1s apart", result.stderr)
                self.assertIn("a 5-minute load average of at most 12 on two readings 1s apart", result.stderr)
                self.assertIn("Not checked: free swap, Swapouts.", result.stderr)
                self.assertNotIn("load average.", result.stderr)
        # a job that waits is not told the rule on every try
        result = self.gate("--", "true")
        self.assertNotIn("Not checked", result.stderr)

    # --- the load limit (owner decision 2026-11-07, ask 724): the 5-minute load average gates a start, never a running job ---
    def load(self, five, one="1.00", fifteen="1.00"):
        self.set(loadavg=f"{{ {one} {five} {fifteen} }}")

    def load_reads(self):
        path = self.fake / "loadavg_reads"
        return len(path.read_text().split()) if path.exists() else 0

    @pruned
    def test_a_5_minute_load_above_the_limit_refuses_a_check_with_one_line_and_exit_1(self):
        self.load("14.20")
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("[heavy-gate] WARN: refused: 5-minute load average 14.20 is above the 12 limit (8 cores); "
                      "no new heavy job starts until it falls; running jobs are not stopped\n", result.stderr)
        self.assertEqual(result.stderr.count("5-minute load average 14.20"), 1, "one line for one refusal")
        self.assertNotIn("INFO: allowed", result.stderr)

    @pruned
    def test_a_5_minute_load_above_the_limit_refuses_a_command_and_exits_75_after_the_wait(self):
        self.load("14.20")
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--wait", "0", "--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("refused: 5-minute load average 14.20 is above the 12 limit", result.stderr)
        self.assertIn("still refused after 0s; not running", result.stderr)
        self.assertFalse(marker.exists(), "a refused start must not run")
        self.assertFalse(self.lock.is_symlink(), "a refused start gives its slot back")

    def test_a_5_minute_load_at_or_below_the_limit_is_allowed(self):
        for five in ("0.00", "11.99", "12", "12.0", "12.00"):
            with self.subTest(five):
                self.load(five)
                self.assertEqual(self.gate().returncode, 0)
                marker = Path(self.tmp.name) / f"ran{five}"
                self.assertEqual(self.gate("--", "touch", str(marker)).returncode, 0)
                self.assertTrue(marker.exists())
        for five in ("12.01", "12.5", "100"):
            with self.subTest(five):
                self.load(five)
                self.assertEqual(self.gate().returncode, 1)

    @pruned
    def test_only_the_5_minute_figure_decides(self):
        self.load("3.00", one="90.00", fifteen="90.00")
        self.assertEqual(self.gate().returncode, 0)
        self.load("30.00", one="0.10", fifteen="0.10")
        self.assertEqual(self.gate().returncode, 1)

    @pruned
    def test_the_cores_are_left_out_of_the_line_when_they_cannot_be_read(self):
        self.load("14.20")
        self.set(ncpu="many")
        result = self.gate()
        self.assertIn("is above the 12 limit; no new heavy job starts", result.stderr)

    @pruned
    def test_a_5_minute_figure_that_cannot_be_read_as_a_number_refuses(self):
        for raw in ("", "{ 1.00 nonsense 1.00 }", "{ 1.00 }", "{ 1.00 -3.00 1.00 }", "garbage"):
            with self.subTest(raw):
                self.set(loadavg=raw)
                result = self.gate()
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertRegex(result.stderr, r"refused: 5-minute load average (\S+ is not a number|is unreadable); no new heavy job starts until it can be read")
                self.assertEqual(self.gate("--wait", "0", "--", "true").returncode, 75)

    @pruned
    def test_a_missing_sysctl_figure_is_unreadable(self):
        (self.fake / "loadavg").unlink()
        result = self.gate()
        self.assertEqual(result.returncode, 1)
        self.assertIn("refused: 5-minute load average is unreadable; no new heavy job starts until it can be read; running jobs are not stopped", result.stderr)

    def load_turns_bad_after_the_first_reading(self):
        """Fake sysctl: the load jumps to 25 once the pressure level has been read twice (the second reading of a try)."""
        (self.fake / "on_pressure").write_text('if [ "$(wc -l < "$FAKE/pressure_reads")" -ge 2 ]; then echo "{ 1.00 25.00 1.00 }" > "$FAKE/loadavg"; fi\n')

    @pruned
    def test_the_load_rule_holds_on_the_second_reading_too(self):
        # fine on the first reading, bad after the window: refused, nothing runs, the slot is given back
        self.load_turns_bad_after_the_first_reading()
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("5-minute load average 25.00 is above the 12 limit", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(self.lock.is_symlink())
        self.assertEqual(self.load_reads(), 2, "read before and after the window")

    @pruned
    def test_the_load_rule_is_read_on_both_readings_of_a_start_on_a_later_slot(self):
        self.hold("a")
        self.load("2.00")
        (self.fake / "pressure_reads").unlink()   # count only this start's readings
        self.load_turns_bad_after_the_first_reading()
        result = self.gate("--", "true")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("5-minute load average 25.00", result.stderr)
        self.assertFalse(self.lock2.is_symlink())

    @pruned
    def test_every_broken_rule_is_reported_together_with_load(self):
        self.set(pressure="4", memory_pressure="System-wide memory free percentage: 5%")
        self.load("30.00")
        result = self.gate()
        self.assertEqual(result.returncode, 1)
        for expected in ("memory pressure level 4", "memory free 5%", "5-minute load average 30.00 is above the 12 limit"):
            self.assertIn(expected, result.stderr)

    @pruned
    def test_load_is_not_read_when_the_disk_floor_already_refused(self):
        self.set_free(5)
        self.load("30.00")
        result = self.gate()
        self.assertEqual(result.returncode, 76, "the disk refusal keeps its own exit code")
        self.assertNotIn("refused: 5-minute load", result.stderr)

    @pruned
    def test_the_memory_and_disk_rules_still_refuse_at_a_quiet_load(self):
        self.load("1.00")
        self.set(pressure="4")
        result = self.gate()
        self.assertEqual(result.returncode, 1)
        self.assertIn("memory pressure level 4", result.stderr)
        self.assertNotIn("refused: 5-minute load", result.stderr)
        self.set(**QUIET)
        self.set_free(5)
        self.assertEqual(self.gate().returncode, 76)

    def test_the_limit_comes_from_the_environment_then_the_file_then_12(self):
        self.load("14.20")
        self.assertEqual(self.gate().returncode, 1, "the default is 12")
        self.assertEqual(self.gate(env={"HEAVY_GATE_MAX_LOAD": "20"}).returncode, 0)
        self.assertIn("is above the 10 limit", self.gate(env={"HEAVY_GATE_MAX_LOAD": "10"}).stderr)
        self.load("12.30")
        self.assertEqual(self.gate(env={"HEAVY_GATE_MAX_LOAD": "12.5"}).returncode, 0, "a fractional limit")
        self.assertIn("is above the 12.2 limit", self.gate(env={"HEAVY_GATE_MAX_LOAD": "12.2"}).stderr)
        self.load("14.20")
        self.max_load_file.write_text("# the limit\n\n  16  \n20\n")
        self.assertEqual(self.gate().returncode, 0, "the first number in the file")
        self.assertEqual(self.gate(env={"HEAVY_GATE_MAX_LOAD": "13"}).returncode, 1, "the environment beats the file")
        self.max_load_file.write_text("# only comments\n")
        self.assertEqual(self.gate().returncode, 1, "a file with no number means 12")
        self.max_load_file.unlink()
        self.assertEqual(self.gate().returncode, 1, "no file means 12")

    def test_a_bad_limit_is_ignored_for_the_next_source_with_one_warning(self):
        self.load("14.20")
        for value in ("0", "0.0", "-2", "many", "1e3", "5,5"):
            with self.subTest(value):
                result = self.gate(env={"HEAVY_GATE_MAX_LOAD": value})
                self.assertEqual(result.returncode, 1, "falls back to 12, so 14.20 is refused")
                self.assertEqual(result.stderr.count("WARN: max load:"), 1)
                self.assertIn(f'HEAVY_GATE_MAX_LOAD is "{value}", not a number above 0; using 12', result.stderr)
                self.max_load_file.write_text("20\n")
                result = self.gate(env={"HEAVY_GATE_MAX_LOAD": value})
                self.assertEqual(result.returncode, 0, "falls to the file")
                self.assertIn("using 20", result.stderr)
                self.max_load_file.unlink()
        for value in ("0", "-1", "fast"):
            with self.subTest(f"file {value}"):
                self.max_load_file.write_text(f"{value}\n")
                result = self.gate()
                self.assertEqual(result.returncode, 1)
                self.assertIn(f'the max-load file is "{value}", not a number above 0; using 12', result.stderr)
        self.max_load_file.unlink()

    def test_a_bad_limit_warns_once_however_many_tries_a_waiting_job_makes(self):
        self.load("14.20")
        self.clock.pause()
        job = self.start("--wait", "60", "--", "true", env={"HEAVY_GATE_MAX_LOAD": "zero"})
        self.addCleanup(self.end_job, job)
        # the third load reading comes after tries 1 and 2 have printed their refusals; no timing window is needed
        self.assertTrue(self.wait_for(lambda: self.load_reads() >= 1, 120))
        while self.load_reads() < 3:
            self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
        job.terminate()   # the gate traps TERM and exits 143
        self.clock.resume()
        out, err = job.communicate(timeout=30)
        self.assertEqual(job.returncode, 143, err)
        self.assertGreaterEqual(err.count("5-minute load average 14.20"), 2, "it tried more than once")
        self.assertEqual(err.count("WARN: max load:"), 1)

    @pruned
    def test_a_waiting_job_prints_one_line_per_try_and_starts_when_the_load_falls(self):
        self.load("14.20")
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "60", "--", "touch", str(marker))
        self.addCleanup(self.end_job, job)
        self.assertTrue(self.wait_for(lambda: self.load_reads() >= 1, 120))
        self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
        self.assertTrue(self.wait_for(lambda: self.load_reads() >= 2, 120), "it tried more than once")
        self.assertIsNone(job.poll(), "still waiting")
        self.assertFalse(marker.exists())
        self.load("11.90")
        self.clock.resume()
        out, err = job.communicate(timeout=30)
        self.assertEqual(job.returncode, 0, err)
        self.assertTrue(marker.exists(), "it started by itself")
        self.assertEqual(err.count("refused: 5-minute load average 14.20"), err.count("is above the 12 limit"))
        self.assertGreaterEqual(err.count("refused: 5-minute load average 14.20"), 2)
        self.assertLessEqual(err.count("refused: 5-minute load average 14.20"), self.load_reads(), "at most one line per reading")
        self.assertIn("allowed; running: touch", err)

    @pruned
    def test_an_edit_of_the_limit_file_reaches_a_job_that_is_already_waiting(self):
        self.load("14.20")
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "60", "--", "touch", str(marker))
        self.addCleanup(self.end_job, job)
        self.assertTrue(self.wait_for(lambda: self.load_reads() >= 1, 120))
        self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
        self.assertTrue(self.wait_for(lambda: self.load_reads() >= 2, 120))
        self.max_load_file.write_text("16\n")
        self.clock.resume()
        out, err = job.communicate(timeout=30)
        self.assertEqual(job.returncode, 0, err)
        self.assertTrue(marker.exists())

    @pruned
    def test_a_job_that_is_running_is_not_touched_when_the_load_rises(self):
        job, release = self.hold("a")
        self.load("40.00")
        refused = self.gate("--wait", "0", "--", "true")
        self.assertEqual(refused.returncode, 75, refused.stderr)
        self.assertIn("running jobs are not stopped", refused.stderr)
        self.assertIsNone(job.poll(), "the running job was left alone")
        self.assertTrue(self.lock.is_symlink(), "it still holds its slot")
        release.release()
        job.wait(timeout=30)
        self.assertEqual(job.returncode, 0, "it ran to its own end")

    def test_the_check_names_the_limit_it_uses(self):
        result = self.gate(env={"HEAVY_GATE_MAX_LOAD": "9.5"})
        self.assertIn("a 5-minute load average of at most 9.5 on two readings", result.stderr)

    def test_the_default_limit_file_pins_no_number(self):
        shipped = Path(__file__).resolve().parents[2] / "dot_config/heavy-gate/create_max-load"
        self.assertTrue(shipped.exists(), "chezmoi creates ~/.config/heavy-gate/max-load once")
        lines = [line for line in shipped.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(lines, [], "comments only, so the script's default stays the default")

    # --- the disk floor ---
    @pruned
    def test_free_space_under_the_floor_refuses_with_one_line_and_its_own_exit_code(self):
        self.set_free(9.8)
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("[heavy-gate] REFUSED: 9.8 GB free on /System/Volumes/Data, under the 15 GB floor; free space and retry", result.stderr)
        self.assertNotIn("allowed", result.stderr.replace("is admitted", ""))   # no "INFO: allowed" line

    @pruned
    def test_free_space_over_the_floor_is_admitted(self):
        self.set_free(15.1)
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("REFUSED", result.stderr)

    @pruned
    def test_the_edge_of_the_floor_is_admitted_and_just_under_it_is_not(self):
        self.set_free(15)
        self.assertEqual(self.gate().returncode, 0)
        self.set_free(14.99)
        self.assertEqual(self.gate().returncode, 76)

    @pruned
    def test_the_floor_can_be_set_by_HEAVY_GATE_MIN_FREE_GB(self):
        self.set_free(20)
        self.assertEqual(self.gate().returncode, 0)
        result = self.gate(env={"HEAVY_GATE_MIN_FREE_GB": "25"})
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("20.0 GB free on /System/Volumes/Data, under the 25 GB floor", result.stderr)
        self.set_free(9.8)
        self.assertEqual(self.gate(env={"HEAVY_GATE_MIN_FREE_GB": "5"}).returncode, 0)
        self.assertEqual(self.gate(env={"HEAVY_GATE_MIN_FREE_GB": "0"}).returncode, 0)

    def test_an_inherited_FLOOR_KB_does_not_lower_the_floor_and_still_reaches_the_job(self):
        self.set_free(0.001)   # about 1 MB
        result = self.gate(env={"FLOOR_KB": "0"})
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("under the 15 GB floor", result.stderr)
        self.set_free(500)   # ample: the job is admitted and must see the caller's FLOOR_KB=0
        result = self.gate("--", "sh", "-c", '[ "$FLOOR_KB" = 0 ]', env={"FLOOR_KB": "0"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_bad_floor_is_a_usage_error(self):
        for value in ("lots", "-1", "1.2.3"):
            with self.subTest(value):
                result = self.gate(env={"HEAVY_GATE_MIN_FREE_GB": value})
                self.assertEqual(result.returncode, 2)
                self.assertIn("HEAVY_GATE_MIN_FREE_GB", result.stderr)

    @pruned
    def test_free_space_that_cannot_be_read_refuses(self):
        for output in ("", "df: nope", DF_HEADER + "\n/dev/disk3s5 1 2 lots 99% 1 2 11% /"):
            with self.subTest(output):
                (self.fake / "df").write_text(output + "\n")
                result = self.gate()
                self.assertEqual(result.returncode, 76, result.stderr)
                self.assertIn("REFUSED: free space on the volume that holds", result.stderr)

    @pruned
    def test_a_mount_point_with_a_space_is_named_whole(self):
        self.set_free(3, mount="/Volumes/My Disk")
        self.assertIn("3.0 GB free on /Volumes/My Disk, under", self.gate().stderr)

    @pruned
    def test_the_gate_reads_the_volume_that_holds_HOME(self):
        (self.bin / "df").write_text('#!/bin/sh\necho "$@" > "$FAKE/df_args"\ncat "$FAKE/df"\n')   # no volumes file here: one call
        self.gate(env={"HOME": "/some/home"})
        self.assertEqual((self.fake / "df_args").read_text().split(), ["-k", "/some/home"])

    def test_a_command_is_not_run_under_the_floor_and_the_exit_code_stays_distinct(self):
        self.set_free(9.8)
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 76, result.stderr)   # not 75: the last try was refused for disk space
        self.assertFalse(marker.exists(), "a refused job must not start")
        self.assertIn("REFUSED: 9.8 GB free", result.stderr)
        self.assertFalse(self.lock.is_symlink(), "nothing is held")

    @pruned
    def test_a_job_that_waits_runs_once_space_is_freed(self):
        self.set_free(9.8)
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "120", "--", "touch", str(marker))
        self.retried()
        self.assertIsNone(job.poll(), "still waiting while the disk is low")
        self.assertFalse(marker.exists())
        self.set_free(40)
        self.clock.resume()
        job.communicate(timeout=HANG_GUARD)
        self.assertEqual(job.returncode, 0)
        self.assertTrue(marker.exists())

    # --- watched volumes (the volumes file): the same floor, and a volume that is not mounted is its own refusal ---
    WORKSHOP = "/Volumes/Workshop"

    @pruned
    def test_a_watched_volume_over_the_floor_is_admitted_and_df_reads_each_path(self):
        self.watch(self.WORKSHOP)
        self.set_volume(self.WORKSHOP, 200)
        (self.bin / "df").write_text('#!/bin/sh\necho "$@" >> "$FAKE/df_calls"\n' + FAKES["df"] + "\n")
        result = self.gate(env={"HOME": "/some/home"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c.split() for c in (self.fake / "df_calls").read_text().splitlines()], [["-k", "/some/home"], ["-k", self.WORKSHOP]])

    def test_a_watched_volume_under_the_floor_refuses_with_76_naming_it(self):
        self.watch(self.WORKSHOP)
        self.set_volume(self.WORKSHOP, 9.8)
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("[heavy-gate] REFUSED: 9.8 GB free on /Volumes/Workshop, under the 15 GB floor; free space and retry", result.stderr)
        self.assertNotIn("/System/Volumes/Data", result.stderr)   # the internal disk is fine; only Workshop is named

    @pruned
    def test_a_watched_volume_uses_the_same_floor_and_its_edge(self):
        self.watch(self.WORKSHOP)
        self.set_volume(self.WORKSHOP, 15)
        self.assertEqual(self.gate().returncode, 0)
        self.set_volume(self.WORKSHOP, 14.99)
        self.assertEqual(self.gate().returncode, 76)
        self.set_volume(self.WORKSHOP, 20)
        result = self.gate(env={"HEAVY_GATE_MIN_FREE_GB": "25"})
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("20.0 GB free on /Volumes/Workshop, under the 25 GB floor", result.stderr)

    @pruned
    def test_a_watched_volume_that_is_not_mounted_is_a_loud_refusal_with_76(self):
        self.watch(self.WORKSHOP)
        self.unmount(self.WORKSHOP)
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertEqual([l for l in result.stderr.splitlines() if "REFUSED" in l], ["[heavy-gate] REFUSED: /Volumes/Workshop is not mounted; mount it and retry"])

    @pruned
    def test_a_watched_path_that_df_reports_on_another_volume_counts_as_not_mounted(self):
        # the mount point is gone but the directory is not: df answers with the volume that holds it
        self.watch(self.WORKSHOP)
        self.set_volume(self.WORKSHOP, 500)
        (self.fake / "df_Volumes_Workshop").write_text(df_output(500, "/") + "\n")
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REFUSED: /Volumes/Workshop is not mounted; mount it and retry", result.stderr)

    def test_a_watched_volume_whose_free_space_is_unreadable_refuses(self):
        self.watch(self.WORKSHOP)
        (self.fake / "df_Volumes_Workshop").write_text(DF_HEADER + "\n/dev/disk7s1 1 2 lots 99% 1 2 11% /Volumes/Workshop\n")
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REFUSED: free space on /Volumes/Workshop is unreadable; free space and retry", result.stderr)

    @pruned
    def test_every_broken_volume_gets_its_own_line(self):
        self.watch(self.WORKSHOP, "/Volumes/Other")
        self.set_free(9.8)
        self.unmount(self.WORKSHOP)
        self.set_volume("/Volumes/Other", 3)
        lines = [l for l in self.gate().stderr.splitlines() if "REFUSED" in l]
        self.assertEqual(lines, ["[heavy-gate] REFUSED: 9.8 GB free on /System/Volumes/Data, under the 15 GB floor; free space and retry",
                                 "[heavy-gate] REFUSED: /Volumes/Workshop is not mounted; mount it and retry",
                                 "[heavy-gate] REFUSED: 3.0 GB free on /Volumes/Other, under the 15 GB floor; free space and retry"])

    @pruned
    def test_the_volumes_file_ignores_comments_blank_lines_and_a_trailing_slash(self):
        self.volumes_file.write_text(f"# watched\n\n   \n  {self.WORKSHOP}/  \n")
        self.unmount(self.WORKSHOP)
        self.assertIn("REFUSED: /Volumes/Workshop is not mounted", self.gate().stderr)
        self.set_volume(self.WORKSHOP, 100)
        self.assertEqual(self.gate().returncode, 0)

    @pruned
    def test_no_volumes_file_or_an_empty_one_watches_nothing_extra(self):
        self.unmount(self.WORKSHOP)   # would refuse if it were watched
        self.assertEqual(self.gate().returncode, 0)
        self.volumes_file.write_text("# nothing\n")
        self.assertEqual(self.gate().returncode, 0)

    def test_a_command_is_not_run_while_a_watched_volume_is_not_mounted(self):
        self.watch(self.WORKSHOP)
        self.unmount(self.WORKSHOP)
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--wait", "1", "--", "touch", str(marker))
        self.assertEqual(result.returncode, 76, result.stderr)   # not 75: the last try was refused for disk
        self.assertFalse(marker.exists(), "a refused job must not start")
        self.assertIn("REFUSED: /Volumes/Workshop is not mounted", result.stderr)
        self.assertFalse(self.lock.is_symlink(), "nothing is held")

    @pruned
    def test_a_job_that_waits_runs_once_the_volume_is_mounted(self):
        self.watch(self.WORKSHOP)
        self.unmount(self.WORKSHOP)
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "120", "--", "touch", str(marker))
        self.retried()
        self.assertIsNone(job.poll(), "still waiting while Workshop is not mounted")
        self.assertFalse(marker.exists())
        self.set_volume(self.WORKSHOP, 200)
        self.clock.resume()
        job.communicate(timeout=HANG_GUARD)
        self.assertEqual(job.returncode, 0)
        self.assertTrue(marker.exists())

    @pruned
    def test_the_check_says_it_also_watches_the_volumes_file(self):
        self.watch(self.WORKSHOP)
        self.set_volume(self.WORKSHOP, 200)
        result = self.gate()
        self.assertIn(f"on each volume in {self.volumes_file}", result.stderr)

    @pruned
    def test_memory_refusal_after_wait_is_still_75(self):
        self.set(pressure="4")
        self.assertEqual(self.gate("--wait", "1", "--", "true").returncode, 75)
        self.assertEqual(self.gate().returncode, 1)

    # --- running a command ---
    @pruned
    def test_runs_the_command_on_a_quiet_host_and_passes_its_status_through(self):
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "sh", "-c", f"echo heavy > {marker}; echo out; exit 7")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(marker.read_text().strip(), "heavy")
        self.assertIn("out", result.stdout)
        self.assertFalse(self.lock.is_symlink(), "the gate is released when the command ends")

    @pruned
    def test_does_not_run_the_command_when_memory_is_under_pressure(self):
        self.set(pressure="4")
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertFalse(marker.exists(), "a refused job must not start")
        self.assertIn("memory pressure level 4", result.stderr)

    @pruned
    def test_waits_for_the_host_to_quiet_down_then_runs(self):
        self.set(pressure="4")
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "120", "--", "touch", str(marker))
        self.retried()
        self.assertIsNone(job.poll(), "still waiting while the host is busy")
        self.assertFalse(marker.exists())
        self.set(pressure="1")
        self.clock.resume()
        job.communicate(timeout=HANG_GUARD)
        self.assertEqual(job.returncode, 0)
        self.assertTrue(marker.exists())

    @pruned
    def test_gives_up_after_the_wait(self):
        self.set(pressure="4")
        self.virtual_clock()
        before = self.now()
        result = self.gate("--wait", "2", "--", "true")
        self.assertEqual(result.returncode, 75)
        self.assertGreaterEqual(self.now(), before + 2, "it tried until the deadline, which is in whole seconds")
        self.assertIn("still refused after 2s", result.stderr)

    # --- one at a time ---
    def test_only_one_heavy_job_at_a_time(self):
        self.env["HEAVY_GATE_SLOTS"] = "1"
        started = Path(self.tmp.name) / "started"
        release = Hold(Path(self.tmp.name) / "release")
        self.addCleanup(release.close)
        first = self.start("--", "sh", "-c", f"touch {started}; {release.cmd}")
        try:
            self.assertTrue(self.wait_for(started.exists), "the first job is running")
            self.assertTrue(self.lock.is_symlink(), "the first job holds the gate")
            second = self.gate("--", "true")
            self.assertEqual(second.returncode, 75)
            self.assertIn("all 1 heavy slot(s) are held", second.stderr)
            self.assertIn("all 1 heavy slot(s) are held", self.gate().stderr)
        finally:
            release.release()
            first.communicate(timeout=20)
        self.assertEqual(self.gate("--", "true").returncode, 0, "the gate is free once the first job is done")

    def test_a_dead_holders_lock_is_cleared(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        os.symlink(str(dead.pid), self.lock)
        self.assertEqual(self.gate("--", "true").returncode, 0)

    def test_two_jobs_racing_for_a_dead_holders_lock_never_overlap(self):
        # both read the same dead pid; only one may clear it and take the gate
        self.env["HEAVY_GATE_SLOTS"] = "1"
        self.env["HEAVY_GATE_CHECK_WINDOW"] = "0"
        self.env["HEAVY_GATE_POLL"] = "1"
        log = Path(self.tmp.name) / "log"
        fifo = Path(self.tmp.name) / "job.fifo"   # a job ends when the test writes a line: it stays long enough for an overlap to show
        os.mkfifo(fifo)
        release = os.open(fifo, os.O_RDWR)
        self.addCleanup(os.close, release)
        job = f"echo start >> {log}; read _ < {fifo}; echo end >> {log}"
        self.addCleanup(self.clock.resume)
        for _ in range(8):
            log.write_text("")
            dead = subprocess.Popen(["true"])
            dead.wait()
            if self.lock.is_symlink():
                self.lock.unlink()
            os.symlink(str(dead.pid), self.lock)
            refused = self.refusals()
            self.clock.pause()
            seen = self.clock.sleep_count()
            jobs = [self.start("--wait", "120", "--", "sh", "-c", job) for _ in range(2)]
            # one job runs; the other is refused (or, if the lock were taken twice, runs too).
            # If the losing racer pauses inside .guard's retry sleep, tick it so it finishes checking the slot and logs its refusal.
            def settled():
                nonlocal seen
                starts = log.read_text().split().count("start")
                if starts >= 2 or (starts >= 1 and self.refusals() > refused):
                    return True
                cur = self.clock.sleep_count()
                if cur > seen:
                    self.clock.tick(cur - seen)
                    seen = cur
                return False
            self.assertTrue(self.wait_for(settled))
            self.assertEqual(log.read_text().split(), ["start"], "only one of the two took the gate")
            os.write(release, b"\n")
            self.clock.resume()
            self.assertTrue(self.wait_for(lambda: log.read_text().split().count("start") == 2), "the other took it once the first was done")
            os.write(release, b"\n")
            for j in jobs:
                j.communicate(timeout=HANG_GUARD)
                self.assertEqual(j.returncode, 0)
            self.assertEqual(log.read_text().split(), ["start", "end", "start", "end"], "the two jobs ran one after the other")

    def test_a_left_over_guard_is_refused_with_a_hint_and_nothing_runs(self):
        guard = Path(str(self.lock) + ".guard")
        guard.mkdir()
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("could not get the gate guard", result.stderr)
        self.assertFalse(marker.exists())
        self.assertTrue(guard.is_dir(), "a guard this run did not make is left alone")

    @pruned
    def test_the_guard_is_not_left_behind(self):
        self.assertEqual(self.gate("--", "true").returncode, 0)
        self.assertFalse(Path(str(self.lock) + ".guard").exists())

    @pruned
    def test_no_new_try_starts_at_the_deadline(self):
        # one try fails; the host is quiet again by the time the nap ends, but the deadline has passed, so nothing runs
        self.env["HEAVY_GATE_POLL"] = "5"
        self.set(pressure="4")
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        job = self.start("--wait", "2", "--", "touch", str(marker))
        try:
            self.assertTrue(self.wait_for(lambda: self.clock.sleep_count() >= 1), "the first try has read the busy host and entered its nap")
            self.set(pressure="1")
            self.clock.resume()
            job.communicate(timeout=30)
        finally:
            self.clock.resume()
            if job.poll() is None:
                job.kill()
                job.communicate()
        self.assertEqual(job.returncode, 75)
        self.assertFalse(marker.exists())

    @pruned
    def test_the_gate_is_released_when_the_job_is_killed(self):
        pidfile = Path(self.tmp.name) / "pid"
        job = self.start("--", "sh", "-c", f"echo $$ > {pidfile}; sleep infinity")
        self.assertTrue(self.wait_for(pidfile.exists), "the heavy command started")
        self.assertTrue(self.wait_for(lambda: pidfile.read_text().strip() != ""))
        command = int(pidfile.read_text())
        self.assertTrue(self.lock.is_symlink())
        os.killpg(job.pid, signal.SIGTERM)  # what Pi's process-tree kill does: the wrapper and everything under it
        job.communicate(timeout=HANG_GUARD)
        self.assertEqual(job.returncode, 143)
        self.assertTrue(self.wait_for(lambda: not self._alive(command)), "the heavy command is gone")
        self.assertFalse(self.lock.is_symlink(), "the gate is released")

    @staticmethod
    def _alive(pid):
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    # --- three slots by default ---
    def test_three_jobs_hold_the_gate_and_a_fourth_is_refused(self):
        a, release_a = self.hold("a")
        b, release_b = self.hold("b")
        c, release_c = self.hold("c")
        self.assertTrue(self.lock.is_symlink() and self.lock2.is_symlink() and self.lock3.is_symlink(), "slots are <lock>, <lock>.2, <lock>.3")
        fourth = self.gate("--", "true")
        self.assertEqual(fourth.returncode, 75, fourth.stderr)
        self.assertIn("all 3 heavy slot(s) are held", fourth.stderr)
        check = self.gate()
        self.assertEqual(check.returncode, 1)
        self.assertIn("all 3 heavy slot(s) are held", check.stderr)
        self.end(a, release_a)
        self.assertEqual(self.gate("--", "true").returncode, 0, "a slot is free again once a holder is done")
        self.end(b, release_b)
        self.end(c, release_c)
        for leftover in (self.lock, self.lock2, self.lock3, Path(str(self.lock) + ".admit"), Path(str(self.lock) + ".guard")):
            self.assertFalse(leftover.is_symlink() or leftover.exists(), leftover)
        self.assertEqual(list(self.waiters.glob("*")), [])

    @pruned
    def test_the_number_of_slots_is_HEAVY_GATE_SLOTS(self):
        self.env["HEAVY_GATE_SLOTS"] = "2"
        for name in "ab":
            self.hold(name)
        self.assertFalse(self.lock3.is_symlink())
        self.assertEqual(self.gate("--", "true").returncode, 75)
        self.env["HEAVY_GATE_SLOTS"] = "0"
        self.assertEqual(self.gate().returncode, 2)
        self.env["HEAVY_GATE_SLOTS"] = "two"
        self.assertEqual(self.gate().returncode, 2)

    RULE_CASES = [
        ({"pressure": "4"}, "memory pressure level 4"),
        ({"memory_pressure": "System-wide memory free percentage: 20%"}, "memory free 20%"),
    ]

    def assert_rules_refuse_a_start(self, slot):
        for figures, expected in self.RULE_CASES:
            with self.subTest(expected):
                self.set(**QUIET)
                (self.fake / "swapouts_step").unlink(missing_ok=True)
                self.set(**figures)
                marker = Path(self.tmp.name) / "ran"
                result = self.gate("--", "touch", str(marker))
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertFalse(marker.exists(), "a refused start must not run")
                self.assertFalse(slot.is_symlink(), "a refused start gives its slot back")

    @pruned
    def test_every_rule_still_refuses_a_second_start(self):
        self.hold("a")
        self.assert_rules_refuse_a_start(self.lock2)

    @pruned
    def test_the_removed_checks_do_not_refuse_a_second_or_third_start(self):
        # the slot cap is the only limit left: with one and then two jobs running, a start on a loaded, swapping host is admitted
        self.hold("a")
        for slot in (self.lock2, self.lock3):
            for name, figures in self.RELAXED:
                with self.subTest(f"{slot.name}: {name}"):
                    self.set_relaxed(figures)
                    result = self.gate("--", "true")
                    self.assertEqual(result.returncode, 0, result.stderr)
            self.set(**QUIET)
            self.hold(f"b{slot.name}")
        self.assertEqual(self.gate("--", "true").returncode, 75, "three hold the gate: the slot cap still refuses")

    @pruned
    def test_a_third_start_is_refused_if_the_host_turns_bad_during_its_check(self):
        # the figures are read again after the check window for a start on slot 3 too
        self.hold("a")
        self.hold("b")
        cases = [
            ("on_pressure", 'echo 4 > "$FAKE/pressure"', "memory pressure level 4"),
            ("on_memory_pressure", 'echo "System-wide memory free percentage: 12%" > "$FAKE/memory_pressure"', "memory free 12%"),
        ]
        for name, hook, expected in cases:
            with self.subTest(expected):
                self.set(**QUIET)
                (self.fake / name).write_text(f'rm -f "$FAKE/{name}"\n{hook}\n')
                marker = Path(self.tmp.name) / "ran"
                result = self.gate("--", "touch", str(marker))
                self.assertEqual(result.returncode, 75, result.stderr)
                self.assertIn(expected, result.stderr)
                self.assertFalse(marker.exists())
                self.assertFalse(self.lock3.is_symlink(), "a refused start gives its slot back")

    # --- the slot limit, in a file ---
    def end(self, job, release):
        release.release()
        job.wait(timeout=20)

    def slots_out(self, **extra):
        result = self.gate("slots", **extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @pruned
    def test_the_slots_file_can_lower_the_limit_below_the_default(self):
        self.slots_file.write_text("# how many\n\n2\n")
        for name in "ab":
            self.hold(name)
        third = self.gate("--", "true")
        self.assertEqual(third.returncode, 75, third.stderr)
        self.assertIn("all 2 heavy slot(s) are held", third.stderr)
        self.assertFalse(self.lock3.is_symlink())

    @pruned
    def test_the_slots_file_can_raise_the_limit_above_the_default(self):
        self.slots_file.write_text("4\n")
        for name in "abcd":
            self.hold(name)
        self.assertTrue(Path(str(self.lock) + ".4").is_symlink(), "a fourth job holds slot 4")
        fifth = self.gate("--", "true")
        self.assertEqual(fifth.returncode, 75, fifth.stderr)
        self.assertIn("all 4 heavy slot(s) are held", fifth.stderr)

    @pruned
    def test_a_limit_of_one_in_the_file_allows_one_job(self):
        self.slots_file.write_text("1\n")
        self.hold("a")
        second = self.gate("--", "true")
        self.assertEqual(second.returncode, 75, second.stderr)
        self.assertIn("all 1 heavy slot(s) are held", second.stderr)
        self.assertFalse(self.lock2.is_symlink())

    @pruned
    def test_every_rule_still_refuses_a_third_start(self):
        self.hold("a")
        self.hold("b")
        self.assert_rules_refuse_a_start(self.lock3)

    @pruned
    def test_the_environment_beats_the_file_and_the_file_beats_the_default(self):
        self.assertIn("slots: 3\nfrom: the default", self.slots_out())
        self.slots_file.write_text("4\n")
        self.assertIn("slots: 4\nfrom: the file " + str(self.slots_file), self.slots_out())
        out = self.slots_out(env={"HEAVY_GATE_SLOTS": "2"})
        self.assertIn("slots: 2\nfrom: HEAVY_GATE_SLOTS in the environment", out)
        # in action: a job with the variable is held to 1 although the file says 4
        self.hold("a")
        refused = self.gate("--", "true", env={"HEAVY_GATE_SLOTS": "1"})
        self.assertEqual(refused.returncode, 75, refused.stderr)
        self.assertIn("all 1 heavy slot(s) are held", refused.stderr)
        self.assertEqual(self.gate("--", "true").returncode, 0, "without the variable the file's 4 applies")

    @pruned
    def test_an_edit_reaches_a_waiting_job_without_a_restart(self):
        self.slots_file.write_text("1\n")
        self.hold("a")
        marker = Path(self.tmp.name) / "ran"
        self.clock.pause()
        waiter = self.start("--wait", "120", "--", "touch", str(marker))
        self.addCleanup(self.end_job, waiter)
        self.assertTrue(self.wait_for(lambda: (self.waiters / str(waiter.pid)).exists()), "the job is waiting")
        self.retried()
        self.assertIsNone(waiter.poll(), "one slot, held: still waiting")
        self.assertFalse(marker.exists())
        self.slots_file.write_text("2\n")
        self.clock.resume()
        self.assertTrue(self.wait_for(marker.exists, 120), "the waiting job took the new second slot on its next try")
        waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0)

    @pruned
    def test_lowering_the_limit_stops_nothing_and_admits_nobody_until_the_holders_are_below_it(self):
        self.slots_file.write_text("3\n")
        a, release_a = self.hold("a")
        b, release_b = self.hold("b")
        c, release_c = self.hold("c")
        self.slots_file.write_text("2\n")
        third = self.gate("--", "true")   # the gate that sees the lower limit: it must stop nobody
        self.assertEqual(third.returncode, 75, third.stderr)
        for job in (a, b, c):
            self.assertIsNone(job.poll(), "a running job is not stopped")
        self.assertIn("all 2 heavy slot(s) are held", third.stderr)
        self.end(a, release_a)
        self.assertEqual(self.gate("--", "true").returncode, 75, "two still hold the gate, and the limit is 2")
        self.end(b, release_b)
        self.assertEqual(self.gate("--", "true").returncode, 0, "one holds it: below the limit")
        # the last holder sits on slot 3, above a limit of 1: it still counts
        self.slots_file.write_text("1\n")
        self.assertTrue(self.lock3.is_symlink() and not self.lock.is_symlink() and not self.lock2.is_symlink())
        again = self.gate("--", "true")
        self.assertEqual(again.returncode, 75, again.stderr)
        self.assertIn("all 1 heavy slot(s) are held", again.stderr)
        self.assertEqual(self.gate().returncode, 1, "a plain check says the same")
        self.end(c, release_c)
        self.assertEqual(self.gate("--", "true").returncode, 0)
        for leftover in (self.lock, self.lock2, self.lock3):
            self.assertFalse(leftover.is_symlink(), leftover)
        self.assertEqual(list(self.waiters.glob("*")), [])

    @pruned
    def test_a_missing_empty_or_comment_only_file_means_three_without_a_warning(self):
        for text in (None, "", "\n\n", "# 5\n# only comments\n", "   \n"):
            with self.subTest(text):
                self.slots_file.unlink(missing_ok=True)
                if text is not None:
                    self.slots_file.write_text(text)
                out = self.slots_out()
                self.assertIn("slots: 3\nfrom: the default", out)
                self.assertNotIn("note:", out)
                check = self.gate()
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertNotIn("slots:", check.stderr)

    def test_a_bad_value_falls_back_to_three_and_says_so(self):
        for text in ("abc", "0", "000", "-1", "2.5", "3 jobs", "0x3", "1;2"):
            with self.subTest(text):
                self.slots_file.write_text(f"# comment\n{text}\n")
                out = self.slots_out()
                self.assertIn("slots: 3\nfrom: the default", out)
                self.assertIn("note: the slots file is", out)
                check = self.gate()
                self.assertEqual(check.returncode, 0, check.stderr)
                self.assertIn("WARN: slots: ", check.stderr)
                self.assertIn("using 3", check.stderr)
        # and it is a real limit of three, not zero and not unlimited
        self.slots_file.write_text("0\n")
        for name in "abc":
            self.hold(name)
        fourth = self.gate("--", "true")
        self.assertEqual(fourth.returncode, 75, fourth.stderr)
        self.assertIn("all 3 heavy slot(s) are held", fourth.stderr)

    @pruned
    def test_a_huge_value_counts_as_eight_and_leading_zeros_are_plain_decimal(self):
        for text, shown in (("8", "8"), ("9", "8"), ("100", "8"), ("99999999999999999999999999", "8"), ("0000000000000009", "8"),
                            ("007", "7"), ("08", "8"), ("0003", "3")):
            with self.subTest(text):
                self.slots_file.write_text(text + "\n")
                self.assertIn(f"slots: {shown}\nfrom: the file", self.slots_out())
        self.slots_file.write_text("100\n")
        self.assertIn("note: the slots file is 100, above the largest limit", self.slots_out())
        out = self.slots_out(env={"HEAVY_GATE_SLOTS": "99999999999999999999"})
        self.assertIn("slots: 8\nfrom: HEAVY_GATE_SLOTS in the environment", out)
        self.assertEqual(self.gate(env={"HEAVY_GATE_SLOTS": "9999"}).returncode, 0)

    @pruned
    def test_the_first_number_in_the_file_is_the_one_used(self):
        for text in ("# 5\n\n  3  \n7\n", "3\r\n7\r\n", "\t3\n"):
            with self.subTest(text):
                self.slots_file.write_text(text)
                self.assertIn("slots: 3\n", self.slots_out())

    def test_a_file_with_windows_line_endings_is_read_and_written_like_any_other(self):
        for number in ("1", "4"):
            with self.subTest(number):
                self.slots_file.write_bytes(f"# comment\r\n\r\n{number}\r\n".encode())
                self.assertIn(f"slots: {number}\nfrom: the file", self.slots_out())
        self.slots_file.write_bytes(b"# comment\r\n\r\n1\r\n# tail\r\n")
        self.assertEqual(self.gate("slots", "5").returncode, 0)
        self.assertEqual(self.slots_file.read_bytes(), b"# comment\r\n\r\n5\n# tail\r\n", "the number replaces the number, not a blank line")

    def fake_hooks(self, guard=None, readlink=None):
        """An older heavy-gate (which knows only slot 1) taking or giving up slot 1 at an exact point of a new start. guard: {N: shell
        command} run just before the start takes the claim guard ($HEAVY_GATE_LOCK.guard) for the Nth time: 1 is its claim of the admission
        lock, 2 its claim of slot 1 (after its count of the slots), 3 a claim of the next slot. readlink: {N: shell command} run just after the
        Nth readlink, which a start makes only for a slot link that is there (the first is its read of the slot it failed to claim). Both
        then do what the real command does."""
        def fake(name, plan, before):
            real = next(p for p in (f"/usr/bin/{name}", f"/bin/{name}") if os.path.exists(p))
            cases = "\n".join(f"  {n}) {command} ;;" for n, command in (plan or {}).items())
            count = f'n=$(cat "$FAKE/{name}s" 2>/dev/null || echo 0); n=$((n + 1)); echo $n > "$FAKE/{name}s"\ncase $n in\n{cases}\nesac'
            if before:   # only a take of the claim guard counts
                body = f'last=; for a; do last=$a; done\nif [ "$last" = "$HEAVY_GATE_LOCK.guard" ]; then\n{count}\nfi\nexec {real} "$@"\n'
            else:
                body = f'{real} "$@"; rc=$?\n{count}\nexit $rc\n'
            path = Path(self.tmp.name) / "bin" / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(0o755)
        fake("mkdir", guard, True)
        fake("readlink", readlink, False)

    def plant(self, name):
        sleeper = self.sleeper()
        (self.fake / name).write_text(f"{sleeper.pid}\n")
        return f'ln -s "$(cat "$FAKE/{name}")" "$HEAVY_GATE_LOCK"'

    def test_a_job_that_takes_the_free_slot_during_a_start_does_not_push_it_past_the_limit(self):
        # An older heavy-gate takes slot 1 right after this start's count. With a limit of 1 the start must not move on to slot 2.
        self.fake_hooks(guard={2: self.plant("holder_a")})
        self.slots_file.write_text("1\n")
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("all 1 heavy slot(s) are held", result.stderr)
        self.assertFalse(marker.exists())
        self.assertTrue(self.lock.is_symlink(), "the planted holder is there")
        self.assertFalse(self.lock2.is_symlink(), "and the start did not take slot 2 behind its back")

    def test_a_holder_that_comes_and_goes_during_a_start_does_not_push_it_past_the_limit(self):
        # Older job A takes slot 1 after the count and is gone again by the time the start looks (its read of slot 1 removes it); older
        # job B takes slot 1 before any further claim. A start that counted again and then went on to slot 2 would run next to B with a limit of 1.
        self.fake_hooks(guard={2: self.plant("holder_a"), 3: self.plant("holder_b")}, readlink={1: 'rm -f "$HEAVY_GATE_LOCK"'})
        self.slots_file.write_text("1\n")
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("slot 1 was just taken by another job", result.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(self.lock2.is_symlink(), "the start did not take slot 2")

    def test_a_bad_environment_value_is_a_usage_error_but_slots_still_reports(self):
        for value in ("0", "two", "-1", "1.5"):
            with self.subTest(value):
                self.assertEqual(self.gate(env={"HEAVY_GATE_SLOTS": value}).returncode, 2)
                self.assertEqual(self.gate("--", "true", env={"HEAVY_GATE_SLOTS": value}).returncode, 2)
                self.slots_file.write_text("3\n")
                out = self.slots_out(env={"HEAVY_GATE_SLOTS": value})
                self.assertIn("slots: 3\nfrom: the file", out)
                self.assertIn("note: HEAVY_GATE_SLOTS is", out)

    def test_the_slots_command_sets_the_number_and_keeps_the_comments(self):
        nested = Path(self.tmp.name) / "config/heavy-gate/slots"
        self.env["HEAVY_GATE_SLOTS_FILE"] = str(nested)
        result = self.gate("slots", "3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"slots 3 ({nested})", result.stdout)
        self.assertEqual(nested.read_text(), "3\n", "the file and its directory are created")
        nested.write_text("# header\n# more\n\n2\n# tail\n7\n")
        self.assertEqual(self.gate("slots", "4").returncode, 0)
        self.assertEqual(nested.read_text(), "# header\n# more\n\n4\n# tail\n7\n", "the first number is replaced in place")
        nested.write_text("# only comments\n")
        self.assertEqual(self.gate("slots", "5").returncode, 0)
        self.assertEqual(nested.read_text(), "# only comments\n5\n")
        self.assertEqual(self.gate("slots", "007").returncode, 0)
        self.assertEqual(nested.read_text(), "# only comments\n7\n")
        self.assertIn("slots: 7\n", self.slots_out())
        warned = self.gate("slots", "2", env={"HEAVY_GATE_SLOTS": "6"})
        self.assertIn("HEAVY_GATE_SLOTS=6 is set", warned.stdout)

    @pruned
    def test_the_slots_command_rejects_bad_arguments(self):
        for args in (("0",), ("9",), ("abc",), ("-1",), ("",), ("2.5",), ("1000",), ("99999999999999999999",), ("1", "2")):
            with self.subTest(args):
                self.assertEqual(self.gate("slots", *args).returncode, 2)
        self.assertFalse(self.slots_file.exists(), "a rejected command writes nothing")
        self.slots_file.write_text("3\n")
        self.assertEqual(self.gate("slots", "9").returncode, 2)
        self.assertEqual(self.slots_file.read_text(), "3\n")

    @pruned
    def test_slots_reports_the_holders_and_priorities_shows_the_limit(self):
        self.slots_file.write_text("3\n")
        self.hold("a")
        self.assertIn("holding the gate now: 1", self.slots_out())
        out = self.gate("priorities").stdout
        self.assertIn("slots: 3 (from the file", out)

    @pruned
    def test_starts_do_not_share_a_check_window(self):
        # the pressure level is read at the start and the end of each job's check; the log says which job read it
        self.env["HEAVY_GATE_CHECK_WINDOW"] = "2"
        (self.fake / "on_pressure").write_text('echo "$TAG" >> "$FAKE/pressure_log"\n')
        jobs = [self.start("--wait", "90", "--", "true", env={"TAG": tag}) for tag in "ABC"]
        for job in jobs:
            job.communicate(timeout=90)
            self.assertEqual(job.returncode, 0)
        log = (self.fake / "pressure_log").read_text().split()
        self.assertEqual(len(log), 6, log)
        for first, second in ((0, 1), (2, 3), (4, 5)):
            self.assertEqual(log[first], log[second], f"each start was alone in its window: {log}")
        self.assertEqual(len(set(log)), 3, f"three starts, three separate windows: {log}")

    @pruned
    def test_nothing_is_left_behind(self):
        self.assertEqual(self.gate("--", "true").returncode, 0)
        for leftover in (self.lock, self.lock2, self.lock3, Path(str(self.lock) + ".admit"), Path(str(self.lock) + ".guard")):
            self.assertFalse(leftover.is_symlink() or leftover.exists(), leftover)
        self.assertEqual(list(self.waiters.glob("*")) if self.waiters.exists() else [], [])

    # --- old and new gate side by side ---
    @pruned
    def test_an_old_holder_and_new_jobs_run_together_on_the_other_slots(self):
        old, _ = self.hold("old", script=OLD_SCRIPT)
        self.assertEqual(self.lock.readlink().as_posix(), str(old.pid), "the old gate holds slot 1 as it always did")
        self.assertFalse(self.lock2.exists())
        new, _ = self.hold("new")
        self.assertEqual(self.lock2.readlink().as_posix(), str(new.pid), "the new gate takes slot 2")
        newer, _ = self.hold("newer")
        self.assertEqual(self.lock3.readlink().as_posix(), str(newer.pid), "and slot 3")
        self.assertIsNone(old.poll())
        fourth = self.gate("--", "true")
        self.assertEqual(fourth.returncode, 75, "three are running; a fourth new job is refused")
        self.assertIn("all 3 heavy slot(s) are held", fourth.stderr)
        old_waiter = self.gate("--", "true", script=OLD_SCRIPT)
        self.assertEqual(old_waiter.returncode, 75, "an old job still sees slot 1 held")
        self.assertIn("another heavy job holds the gate", old_waiter.stderr)

    @pruned
    def test_a_new_holder_on_slot_1_keeps_an_old_job_out(self):
        new, release = self.hold("new")
        self.assertEqual(self.lock.readlink().as_posix(), str(new.pid), "a new job takes slot 1 first")
        old = self.gate("--", "true", script=OLD_SCRIPT)
        self.assertEqual(old.returncode, 75, old.stderr)
        self.assertIn("another heavy job holds the gate", old.stderr)
        release.release()
        new.wait(timeout=20)
        self.assertEqual(self.gate("--", "true", script=OLD_SCRIPT).returncode, 0, "the old gate runs once slot 1 is free")

    # --- priority ---
    def sleeper(self):
        process = subprocess.Popen(["cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def _stop():
            if process.stdin:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.wait()
        self.addCleanup(_stop)
        return process

    def entry(self, pid, number, state="waiting"):
        self.waiters.mkdir(exist_ok=True)
        (self.waiters / str(pid)).write_text(f"{number}\n{state}\n/somewhere\nsome command\n")

    @pruned
    def test_a_live_waiter_with_a_lower_number_defers_a_try(self):
        waiter = self.sleeper()
        marker = Path(self.tmp.name) / "ran"
        self.entry(waiter.pid, 1)
        result = self.gate("--wait", "1", "--", "touch", str(marker))
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn(f"deferring to the waiting job pid {waiter.pid}, priority 1 (this one is 5)", result.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(self.gate().returncode, 0, "a plain check does not wait, so it does not defer")

    @pruned
    def test_the_same_or_a_higher_number_or_a_running_job_does_not_defer(self):
        waiter = self.sleeper()
        for number, state in ((5, "waiting"), (9, "waiting"), (1, "running")):
            with self.subTest(f"{number} {state}"):
                self.entry(waiter.pid, number, state)
                self.assertEqual(self.gate("--", "true").returncode, 0)

    @pruned
    def test_a_stale_waiter_is_ignored(self):
        dead = subprocess.Popen(["true"])
        dead.wait()
        self.entry(dead.pid, 1)
        self.assertEqual(self.gate("--", "true").returncode, 0)

    def full_house_order(self, d_env=None, d_command="sh", before_release=None):
        """Two jobs hold both slots (the limit is 2 here); C (no priority) waits first, then D. A slot frees. Returns the order in which C and D ran."""
        self.env["HEAVY_GATE_SLOTS"] = "2"
        a, release_a = self.hold("a")
        self.hold("b")
        order = Path(self.tmp.name) / "order"
        # each job holds its slot until the test lets it go, so the order shows who took the freed slot first
        holds = {name: Hold(Path(self.tmp.name) / f"{name}.go") for name in ("C", "D")}
        for h in holds.values():
            self.addCleanup(h.close)
        hold_slot = lambda name: f"echo {name} >> {order}; {holds[name].cmd}"
        self.clock.pause()
        c = self.start("--wait", "120", "--", "sh", "-c", hold_slot("C"))
        self.assertTrue(self.wait_for(lambda: (self.waiters / str(c.pid)).exists(), 120), "C waits first")   # a condition, not a 0.5 s guess
        d = self.start("--wait", "120", "--", d_command, "-c", hold_slot("D"), env=d_env)
        self.addCleanup(lambda: [self.end_job(j) for j in (c, d)])
        self.assertTrue(self.wait_for(lambda: (self.waiters / str(d.pid)).exists() and (self.waiters / str(c.pid)).exists()), "both are waiting")
        self.retried(4)   # four refused tries between the two of them: they have each waited at least one poll
        self.assertFalse(order.exists(), "both slots are held, nobody runs yet")
        if before_release:
            before_release(d)
        release_a.release()
        self.clock.resume()
        # wait for the first name, not the file: `>>` creates the file before echo writes, and under load a read between the two saw
        # an empty file (relock of 2026-12-04: [] != ['D'])
        self.assertTrue(self.wait_for(lambda: order.exists() and order.read_text().split(), 120), "a freed slot is taken")
        first = order.read_text().split()
        for h in holds.values():
            h.release()
        for job in (c, d):
            job.communicate(timeout=HANG_GUARD)
            self.assertEqual(job.returncode, 0)
        self.assertEqual(first, order.read_text().split()[:1])
        return order.read_text().split()

    @pruned
    def test_a_waiter_with_a_lower_number_is_admitted_first(self):
        self.assertEqual(self.full_house_order(d_env={"HEAVY_GATE_PRIORITY": "1"}), ["D", "C"])

    def test_a_rule_set_while_jobs_wait_reaches_them(self):
        def set_rule(d):
            result = self.gate("priority", "echo D", "1")
            self.assertEqual(result.returncode, 0, result.stderr)
            # the waiting job reads the file on its next try (within the poll) and registers the new number
            while not (self.waiters / str(d.pid)).read_text().startswith("1\n"):
                self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
        self.assertEqual(self.full_house_order(before_release=set_rule), ["D", "C"])

    # --- central rank ---
    def use_rank(self, *rows, header="#workstream-rank v1\n", link=True):
        """Put the real workstream-rank reader on PATH and write a rank file with rows (rank, name, the thread reference)."""
        (self.bin / "workstream-rank").unlink(missing_ok=True)
        if link:
            (self.bin / "workstream-rank").symlink_to(RANK_READER)
            if not (self.bin.parent / "share").exists():
                (self.bin.parent / "share").symlink_to(RANK_SHARE)
        self.rank_file.write_text(header + "".join(f"{rank}\t{name}\t{ref}\n" for rank, name, ref in rows))

    def stub_reader(self, body):
        (self.bin / "workstream-rank").unlink(missing_ok=True)
        (self.bin / "workstream-rank").write_text(f"#!/bin/sh\n{body}\n")
        (self.bin / "workstream-rank").chmod(0o755)

    def waiting_number(self, env=None, cwd=None, within=None):
        """The number a job registers while it waits: it defers to a waiter of number 0, so it stays a waiter and its entry shows its number.

        `within` is how long to wait for the entry: a hang guard, not a measure (HANG_GUARD unless a test passes another)."""
        blocker = self.sleeper()
        self.entry(blocker.pid, 0)
        self.clock.pause()
        self.addCleanup(self.clock.resume)
        job = self.start("--wait", "60", "--", "sh", "-c", "echo D", env=env, cwd=cwd)
        self.addCleanup(self.end_job, job)
        entry = self.waiters / str(job.pid)
        self.assertTrue(self.wait_for(lambda: entry.exists() and entry.read_text().count("\n") >= 4, within or self.HANG_GUARD), "the job registered")
        return entry.read_text().split("\n")[0]

    RANKED = (("1", "first", "t3:w1"), ("3", "third", "t3:w3"), ("7", "seventh", "t3:w7"))

    @pruned
    def test_a_job_in_a_workstream_thread_takes_the_workstreams_rank(self):
        self.use_rank(*self.RANKED)
        for thread, number in (("w1", "1"), ("w3", "3"), ("w7", "7")):
            with self.subTest(thread):
                self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": thread}), number)

    def use_thread_tree(self, tree):
        """A small T3 database of {thread: parent}, which the reader walks to find the workstream a child thread belongs to."""
        path = self.bin.parent / "statev2.sqlite"
        db = sqlite3.connect(path)
        db.execute("create table orchestration_v2_projection_threads(thread_id text primary key, title text, payload_json text)")
        db.executemany("insert into orchestration_v2_projection_threads values(?, ?, ?)",
                       [(t, t, json.dumps({"lineage": {"parentThreadId": parent} if parent else None})) for t, parent in tree.items()])
        db.commit()
        db.close()
        self.env["WORKSTREAM_RANK_T3_DB"] = str(path)

    @pruned
    def test_a_builder_thread_takes_the_rank_of_the_lead_thread_above_it(self):
        self.use_rank(*self.RANKED)
        self.use_thread_tree({"w1": None, "w3": None, "builder-of-w1": "w1", "builder-of-w3": "w3", "helper-of-w3": "builder-of-w3", "stray": None})
        for thread, number in (("builder-of-w1", "1"), ("builder-of-w3", "3"), ("helper-of-w3", "3"), ("stray", "1005")):
            with self.subTest(thread):
                self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": thread}), number)

    @pruned
    def test_two_builders_go_in_the_order_of_their_leads_ranks(self):
        self.use_rank(("1", "third", "t3:w3"), ("2", "first", "t3:w1"))
        self.use_thread_tree({"w1": None, "w3": None, "builder-of-w1": "w1", "builder-of-w3": "w3"})
        # C is a builder under the lead of rank 2 and waits first; D is a builder under the lead of rank 1 and waits second: D goes first
        self.env["T3CODE_THREAD_ID"] = "builder-of-w1"
        self.assertEqual(self.full_house_order(d_env={"T3CODE_THREAD_ID": "builder-of-w3"}), ["D", "C"])

    @pruned
    def test_the_rank_beats_the_rules_and_the_environment_beats_the_rank(self):
        self.use_rank(*self.RANKED)
        self.priorities.write_text("1  echo D\n")
        self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "w7"}), "7", "a rule does not lower a ranked job")
        self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "w7", "HEAVY_GATE_PRIORITY": "2"}), "2")

    def test_a_herdr_pane_id_alone_no_longer_ranks_a_job(self):
        self.use_rank(("1", "first", "t3:w1"), ("2", "pane", "w:p1"))
        self.assertEqual(self.waiting_number(env={"HERDR_PANE_ID": "w:p1"}), "1005", "unranked: the default 5, after the stack")

    @pruned
    def test_a_job_with_no_workstream_goes_after_the_whole_stack_and_the_rules_still_order_it(self):
        self.use_rank(*self.RANKED)
        for label, env in (("unknown thread", {"T3CODE_THREAD_ID": "other"}), ("no thread at all", {}), ("empty thread", {"T3CODE_THREAD_ID": ""})):
            with self.subTest(label):
                self.assertEqual(self.waiting_number(env=env), "1005", "the default 5, after the stack")
        self.priorities.write_text("2  echo D\n08  nothing-matches-this\n")
        self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "other"}), "1002", "the rule's number, after the stack")
        self.priorities.write_text("08  echo D\n")
        self.assertEqual(self.waiting_number(), "1008", "a leading zero is plain decimal, not octal")
        self.priorities.write_text("999999  echo D\n")
        self.assertEqual(self.waiting_number(), "999999", "capped like every other number")

    @pruned
    def test_without_a_usable_rank_nothing_changes(self):
        self.priorities.write_text("2  echo D\n")
        cases = {
            "no reader on PATH, no file": lambda: None,
            "no reader on PATH, a file": lambda: self.use_rank(*self.RANKED, link=False),
            "reader, no file": lambda: (self.use_rank(*self.RANKED), self.rank_file.unlink()),
            "wrong header": lambda: self.use_rank(*self.RANKED, header="#workstream-rank v2\n"),
            "no header": lambda: self.use_rank(*self.RANKED, header=""),
            "header only": lambda: self.use_rank(),
            "garbage rows": lambda: self.use_rank(("soon", "x", "t3:w1"), ("-1", "y", "t3:w1")),
            "file is a directory": lambda: (self.use_rank(*self.RANKED), self.rank_file.unlink(), self.rank_file.mkdir()),
        }
        for label, setup in cases.items():
            with self.subTest(label):
                (self.bin / "workstream-rank").unlink(missing_ok=True)
                if self.rank_file.is_dir():
                    self.rank_file.rmdir()
                setup()
                self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "w1"}), "2", "the rule, on the old 1-to-5 scale")
        self.priorities.unlink()
        (self.bin / "workstream-rank").unlink(missing_ok=True)
        self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "w1"}), "5")

    @pruned
    def test_a_reader_that_fails_or_prints_nonsense_is_ignored(self):
        # (reader stub body, number of a job in w:p1 with the rule 2). A reader whose show fails, or prints nothing, leaves the rank off: the plain rule.
        # A reader whose show works but whose of fails or prints no number is a rank on and a job with no workstream: the rule plus 1000.
        self.priorities.write_text("2  echo D\n")
        stubs = (("exit 2", "exit 2", "2"),
                 ("nothing", "exit 0", "2"),
                 ("show prints a row, then fails", 'case "$1" in show) echo x; exit 1 ;; of) echo 1 ;; esac', "2"),
                 ("show fails", 'case "$1" in of) echo 4 ;; *) exit 1 ;; esac', "2"),
                 ("of prints words", 'case "$1" in show) echo x ;; of) echo high ;; esac', "1002"),
                 ("of prints a negative", 'case "$1" in show) echo x ;; of) echo -3 ;; esac', "1002"),
                 ("of fails", 'case "$1" in show) echo x ;; of) exit 1 ;; esac', "1002"),
                 ("of prints a rank, then fails", 'case "$1" in show) echo x ;; of) echo 4; exit 1 ;; esac', "1002"),
                 ("of prints nothing", 'case "$1" in show) echo x ;; esac', "1002"),
                 ("of prints a huge number", 'case "$1" in show) echo x ;; of) echo 99999999999999999999 ;; esac', "1002"))
        for label, body, expected in stubs:
            with self.subTest(label):
                self.stub_reader(body)
                self.assertEqual(self.waiting_number(env={"T3CODE_THREAD_ID": "w1"}), expected)

    HANG_GUARD = 120   # seconds to wait for a registration that only a gate that waits on its reader would never make

    @pruned
    def test_a_slow_reader_never_holds_the_gate_up(self):
        # Each reader below blocks for ten minutes (far longer than any test), so the only way the job can register is for the gate to cut
        # the reader off at HEAVY_GATE_RANK_TIMEOUT. That is the promise, checked by the job registering while the reader is still blocked: no
        # wall-clock bound on the whole test (a bar of 15 s failed in a loaded pod, where starting the gate alone took most of it). The wait
        # below is only a guard against a gate that waits on the reader, which never registers.
        self.priorities.write_text("2  echo D\n")
        for label, body, expected in (("both calls hang", "sleep infinity", "2"),
                                      ("of hangs", 'case "$1" in show) echo x ;; of) sleep infinity ;; esac', "1002"),
                                      ("a child of the reader hangs, holding its output", 'case "$1" in show) echo x ;; of) sleep infinity & wait ;; esac', "1002"),
                                      ("the reader exits and leaves a child holding its output", 'case "$1" in show) echo x ;; of) sleep infinity & echo 4 ;; esac', "4")):
            with self.subTest(label):
                self.stub_reader(body)
                env = {"T3CODE_THREAD_ID": "w1", "HEAVY_GATE_RANK_TIMEOUT": "1"}
                self.assertEqual(self.waiting_number(env=env, within=self.HANG_GUARD), expected, "the reader was cut off, not waited for")

    def test_a_hanging_reader_does_not_hold_up_a_job_or_its_deadline(self):
        self.priorities.write_text("2  echo D\n")
        # First run the real perl timeout + process-group kill once on a reader whose child holds stdout open, so default CI still catches
        # broken alarm/setpgrp/kill code in rank_read (mutate.py: "the reader is never cut off", "only the reader's shell is killed").
        self.stub_reader("sleep infinity & wait")
        marker_real = Path(self.tmp.name) / "ran_real"
        real_result = self.gate("--wait", "1", "--", "touch", str(marker_real), env={"HEAVY_GATE_RANK_TIMEOUT": "1"})
        self.assertEqual(real_result.returncode, 0, real_result.stderr)
        self.assertTrue(marker_real.exists())
        self.assertNotIn("Killed", real_result.stderr, "the shell's report of the killed reader is not shown")
        # Then verify timeout parsing (valid, bad, 0, 00, empty -> default 2) by recording the timeout passed to perl without waiting out 9 s.
        self.stub_reader("sleep infinity")
        timeouts = Path(self.tmp.name) / "rank_timeouts"
        real_perl = shutil.which("perl") or "/usr/bin/perl"
        spy = self.bin / "perl"
        spy.write_text(f'#!/bin/sh\nif [ "$1" = "-e" ]; then printf \'%s\\n\' "$3" >> \'{timeouts}\'; exit 124; fi\nexec \'{real_perl}\' "$@"\n')
        spy.chmod(0o755)
        for timeout, want in (("1", "1"), ("soon", "2"), ("0", "2"), ("00", "2"), ("", "2")):   # a bad value, or 0, means the default, 2 seconds
            with self.subTest(timeout):
                timeouts.unlink(missing_ok=True)
                marker = Path(self.tmp.name) / f"ran{timeout}"
                result = self.gate("--wait", "1", "--", "touch", str(marker), env={"HEAVY_GATE_RANK_TIMEOUT": timeout})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(timeouts.read_text().splitlines(), [want], "the gate passes the validated timeout to its perl wrapper")
                self.assertTrue(marker.exists())
                self.assertNotIn("Killed", result.stderr, "the shell's report of the killed reader is not shown")

    @pruned
    def test_the_readers_warnings_are_not_repeated_by_the_gate(self):
        self.stub_reader('echo "noise on stderr" >&2; case "$1" in show) echo x ;; of) echo 4 ;; esac')
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--", "touch", str(marker), env={"T3CODE_THREAD_ID": "w1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("noise", result.stderr, "the reader would warn at every try")
        self.assertTrue(marker.exists())

    @pruned
    def test_a_new_rank_reaches_a_job_that_is_already_waiting(self):
        self.use_rank(*self.RANKED)
        blocker = self.sleeper()
        self.entry(blocker.pid, 0)
        self.clock.pause()
        self.addCleanup(self.clock.resume)
        job = self.start("--wait", "60", "--", "sh", "-c", "echo D", env={"T3CODE_THREAD_ID": "w3"})
        self.addCleanup(self.end_job, job)
        entry = self.waiters / str(job.pid)
        self.assertTrue(self.wait_for(lambda: entry.exists() and entry.read_text().startswith("3\n")))
        self.use_rank(("1", "third", "t3:w3"), ("2", "first", "t3:w1"))
        while not entry.read_text().startswith("1\n"):
            self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))
        self.rank_file.unlink()
        while not entry.read_text().startswith("5\n"):
            self.clock.step(1, wait_fn=lambda c: self.assertTrue(self.wait_for(c)))

    @pruned
    def test_a_ranked_job_is_admitted_before_one_with_no_workstream(self):
        self.use_rank(*self.RANKED)
        self.assertEqual(self.full_house_order(d_env={"T3CODE_THREAD_ID": "w7"}), ["D", "C"], "even the worst rank beats a job with no workstream")

    @pruned
    def test_a_worse_rank_waits_for_a_better_one(self):
        self.use_rank(*self.RANKED)
        waiter = self.sleeper()
        self.entry(waiter.pid, 3)
        marker = Path(self.tmp.name) / "ran"
        result = self.gate("--wait", "1", "--", "touch", str(marker), env={"T3CODE_THREAD_ID": "w7"})
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn(f"deferring to the waiting job pid {waiter.pid}, priority 3 (this one is 7)", result.stderr)
        self.assertEqual(self.gate("--", "touch", str(marker), env={"T3CODE_THREAD_ID": "w1"}).returncode, 0, "a better rank does not defer")

    def test_a_waiter_from_the_older_version_is_ordered_by_its_own_1_to_5_number(self):
        # A waiter of a version before central-rank support registers its rule number (1 to 5) and never reads the rank.
        self.use_rank(*self.RANKED)
        waiter = self.sleeper()
        self.entry(waiter.pid, 5)
        marker = Path(self.tmp.name) / "ran"
        self.assertEqual(self.gate("--wait", "1", "--", "touch", str(marker), env={"T3CODE_THREAD_ID": "w7"}).returncode, 75, "rank 7 waits for the old 5")
        self.assertEqual(self.gate("--wait", "1", "--", "touch", str(marker)).returncode, 75, "no workstream (1005) waits for the old 5")
        self.assertEqual(self.gate("--", "touch", str(marker), env={"T3CODE_THREAD_ID": "w3"}).returncode, 0, "rank 3 goes first")

    @pruned
    def test_priorities_says_whether_the_central_rank_is_on(self):
        self.assertIn("central rank: off", self.gate("priorities").stdout)
        self.use_rank(*self.RANKED)
        self.assertIn("central rank: on", self.gate("priorities").stdout)
        self.use_rank()
        self.assertIn("central rank: off", self.gate("priorities").stdout)

    def test_priorities_prints_the_file_and_the_holders_and_waiters_with_their_numbers(self):
        self.priorities.write_text("# a comment\n\n2  pibolt-x\n7 a.started\n  1 \tcoordinator\n")
        self.env["HEAVY_GATE_SLOTS"] = "4"
        (Path(self.tmp.name) / "pibolt-x").mkdir()
        jobs = {
            "dir": self.hold("a", cwd=Path(self.tmp.name) / "pibolt-x"),    # directory matches rule 1; the command matches rule 2: first wins
            "command": self.hold("coordinator"),                             # the command matches the last rule
            "none": self.hold("plain"),                                      # no rule: the default
            "env": self.hold("envjob", env={"HEAVY_GATE_PRIORITY": "9"}),    # the environment beats every rule
        }
        self.clock.pause()
        self.addCleanup(self.clock.resume)
        waiter = self.start("--wait", "60", "--", "true", env={"HEAVY_GATE_PRIORITY": "4"})
        self.addCleanup(self.end_job, waiter)
        self.assertTrue(self.wait_for(lambda: (self.waiters / str(waiter.pid)).exists()))
        out = self.gate("priorities").stdout
        self.assertIn(f"priorities file: {self.priorities}", out)
        self.assertIn("# a comment", out)
        found = {}
        for line in out.splitlines():
            parts = line.split()
            if "pid" in parts and "priority" in parts:
                found[int(parts[parts.index("pid") + 1])] = parts[parts.index("priority") + 1]
        self.assertEqual(found[jobs["dir"][0].pid], "2")
        self.assertEqual(found[jobs["command"][0].pid], "1")
        self.assertEqual(found[jobs["none"][0].pid], "5")
        self.assertEqual(found[jobs["env"][0].pid], "9")
        self.assertEqual(found[waiter.pid], "4")
        self.assertIn(f"slot 1  pid {jobs['dir'][0].pid}", out)
        self.assertLess(out.index("holders:"), out.index(f"pid {waiter.pid}"))
        self.assertGreater(out.index("waiting:"), out.index(f"pid {jobs['env'][0].pid}"))
        self.assertLess(out.index("waiting:"), out.index(f"pid {waiter.pid}"))

    def test_priorities_without_a_file(self):
        result = self.gate("priorities")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("absent", result.stdout)

    def test_the_priority_command_sets_updates_and_puts_a_new_rule_first(self):
        self.env["HEAVY_GATE_PRIORITIES"] = str(Path(self.tmp.name) / "config/heavy-gate/priorities")
        file = Path(self.env["HEAVY_GATE_PRIORITIES"])
        self.assertEqual(self.gate("priority", "coordinator", "1").returncode, 0)
        self.assertEqual(file.read_text(), "1  coordinator\n", "the file and its directory are created")
        file.write_text("# header\n#\n# 1  example\n\n3  pibolt\n4  other\n")
        self.assertEqual(self.gate("priority", "pi bolt", "2").returncode, 0)
        self.assertEqual(file.read_text(), "# header\n#\n# 1  example\n\n2  pi bolt\n3  pibolt\n4  other\n", "a new rule goes before the others; comments stay")
        self.assertEqual(self.gate("priority", "pibolt", "1").returncode, 0)
        self.assertEqual(file.read_text(), "# header\n#\n# 1  example\n\n2  pi bolt\n1  pibolt\n4  other\n", "the same pattern is updated in place")
        self.assertEqual(self.gate("priority", "  other  ", "6").returncode, 0)
        self.assertIn("\n6  other\n", file.read_text())
        file.write_text("# only comments\n")
        self.assertEqual(self.gate("priority", "x", "8").returncode, 0)
        self.assertEqual(file.read_text(), "# only comments\n8  x\n")

    @pruned
    def test_the_priority_command_rejects_bad_arguments(self):
        for args in (("x",), ("x", "soon"), ("x", "-1"), ("x", ""), ("  ", "1"), ("", "1"), ("x", "1", "2")):
            with self.subTest(args):
                self.assertEqual(self.gate("priority", *args).returncode, 2)
        self.assertFalse(self.priorities.exists(), "a rejected command writes nothing")
        self.assertEqual(self.gate("priorities", "extra").returncode, 2)

    @pruned
    def test_a_huge_number_still_ranks_below_a_lower_one(self):
        waiter = self.sleeper()
        self.entry(waiter.pid, 1)
        self.priorities.write_text("99999999999999999999999999  big\n")
        result = self.gate("--wait", "1", "--", "echo", "big")
        self.assertEqual(result.returncode, 75, "a 26-digit number does not slip past a priority-1 waiter")
        self.assertIn("deferring to the waiting job", result.stderr)
        self.assertEqual(self.gate("priority", "x", "1000000").returncode, 2)

    def test_a_bad_priority_in_the_environment_is_a_usage_error(self):
        for value in ("high", "-1", "1.5", "1234567"):
            with self.subTest(value):
                self.assertEqual(self.gate(env={"HEAVY_GATE_PRIORITY": value}).returncode, 2)

    def test_the_usage_text_covers_the_new_parts(self):
        result = self.gate("--help")
        self.assertEqual(result.returncode, 2)
        for expected in ("HEAVY_GATE_SLOTS", "HEAVY_GATE_SLOTS_FILE", "heavy-gate slots", "heavy-gate slots N", "Slots:", "heavy-gate priorities", "heavy-gate priority PATTERN NUMBER", "HEAVY_GATE_PRIORITY", "slot 2",
                         "Memory pressure, free disk space and the 5-minute load average gate a start", "Load limit:", "HEAVY_GATE_MAX_LOAD", "HEAVY_GATE_MAX_LOAD_FILE", "5-minute load average <= the limit", "HEAVY_GATE_MIN_FREE_GB", "HEAVY_GATE_VOLUMES_FILE", "REFUSED: /Volumes/Workshop is not mounted; mount it and retry", "REFUSED: 9.8 GB free on /System/Volumes/Data, under the 15 GB floor", "memory pressure level 1 or 2", "owner decision 2026-10-30: admit at level 2 when free >= 30%", "Not checked, on purpose: free swap", "HEAVY_GATE_CHECK_WINDOW"):
            self.assertIn(expected, result.stderr)
        for stale in ("load1 < 8", "Swapouts flat", "500 MB", "safety floor", "HEAVY_GATE_SWAP_WINDOW", "and the load average. A start", "Not checked, on purpose: free swap (macOS grows swap on demand), whether Swapouts are rising, and"):
            self.assertNotIn(stale, result.stderr)
        self.assertNotIn("set -eu", result.stderr)

    # --- usage ---
    def test_bad_arguments_exit_2(self):
        self.assertEqual(self.gate("--wait").returncode, 2)
        self.assertEqual(self.gate("--wait", "soon", "--", "true").returncode, 2)
        self.assertEqual(self.gate("--nope").returncode, 2)

    def test_refuses_an_os_that_is_neither_macos_nor_linux(self):
        # Linux is supported since the Linux port (tests/heavy-gate/test_linux.py); any other OS still exits 2
        (Path(self.tmp.name) / "bin/uname").write_text("#!/bin/sh\necho FreeBSD\n")
        result = self.gate()
        self.assertEqual(result.returncode, 2)
        self.assertIn("macOS and Linux only", result.stderr)


if __name__ == "__main__":
    unittest.main()
