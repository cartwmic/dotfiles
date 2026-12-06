"""heavy-gate and its watchdog on Linux (the macOS tests are test_heavy_gate.py and test_watchdog.py; they stay as they are).

Same shape as those: the real scripts run as real processes; only the host's figures are scripted. On Linux the figures are files, so
HEAVY_GATE_PROC points at a fake /proc (meminfo, loadavg) and `uname` is a fake that says Linux. sysctl and memory_pressure are fakes that
fail the test if they are ever called: the Linux branch must not read the macOS figures. `df` and `ps` are the real ones for ps, a fake for df.
"""
import configparser
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import test_heavy_gate as macos
import test_watchdog as macos_watchdog
from test_heavy_gate import SCRIPT
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
import old_suite  # noqa: E402
from old_suite import pruned  # noqa: E402
import source_slice  # noqa: E402

TOTAL_KB = 16_000_000
DF_HEADER = "Filesystem     1K-blocks      Used Available Use% Mounted on"
POISON = 'echo "called $0 $*" >> "$FAKE/macos_figure_calls"; exit 99'
LINUX_FAKES = {
    "uname": "echo Linux",
    "df": macos.FAKES["df"],
    "sysctl": POISON,
    "memory_pressure": POISON,
}


def meminfo(free_pct, total_kb=TOTAL_KB):
    avail = total_kb * free_pct // 100
    return (f"MemTotal:       {total_kb} kB\nMemFree:         1234567 kB\nMemAvailable:   {avail} kB\nBuffers:           12345 kB\n"
            "Cached:          2345678 kB\n")


def df_output(free_gb, mount="/"):
    """What `df -k $HOME` prints on Linux for a volume with this much free space (GiB; the volume is 1 TiB)."""
    kb = int(free_gb * 1048576)
    total = 1024 * 1048576
    return f"{DF_HEADER}\n/dev/nvme0n1p5 {total} {total - kb} {kb}  99% {mount}"


def loadavg(one, five, fifteen="1.00"):
    return f"{one} {five} {fifteen} 3/1234 56789\n"


class LinuxBase(unittest.TestCase):
    """Fakes first on PATH, a fake /proc, and the same temp-dir environment the macOS tests use."""

    def build(self, root, env):
        fake = root / "fake"
        fake.mkdir(exist_ok=True)
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        for name, body in LINUX_FAKES.items():
            (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
            (bin_dir / name).chmod(0o755)
        proc = root / "proc"
        proc.mkdir(exist_ok=True)
        self.proc = proc
        self.fake = fake
        self.set_memory(62)
        self.set_load("2.10", "3.00")
        (fake / "df").write_text(df_output(500) + "\n")
        env = dict(env, PATH=":".join([str(bin_dir), *[d for d in env["PATH"].split(":") if d != str(root / "bin")]]), HEAVY_GATE_PROC=str(proc), FAKE=str(fake))
        return env

    def set_memory(self, free_pct):
        tmp = self.proc / "meminfo.new"
        tmp.write_text(meminfo(free_pct))
        os.replace(tmp, self.proc / "meminfo")

    def set_load(self, one, five):
        tmp = self.proc / "loadavg.new"
        tmp.write_text(loadavg(one, five))
        os.replace(tmp, self.proc / "loadavg")

    def set_free(self, free_gb, mount="/"):
        tmp = self.fake / "df.new"
        tmp.write_text(df_output(free_gb, mount) + "\n")
        os.replace(tmp, self.fake / "df")

    def no_macos_figure_was_read(self):
        calls = self.fake / "macos_figure_calls"
        self.assertFalse(calls.exists(), calls.read_text() if calls.exists() else "")


class LinuxGateCase(LinuxBase):
    def setUp(self):
        macos.HeavyGate.setUp(self)           # the temp dir, the lock and priority files, the env, the macOS fakes
        self.root = Path(self.tmp.name)
        self.env = self.build(self.root, self.env)

    set = macos.HeavyGate.set
    gate = macos.HeavyGate.gate
    start = macos.HeavyGate.start
    hold = macos.HeavyGate.hold
    finish = staticmethod(macos.HeavyGate.finish)
    wait_for = macos.HeavyGate.wait_for


class LinuxGate(LinuxGateCase):
    @pruned
    def test_quiet_linux_host_is_allowed_without_reading_a_macos_figure(self):
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[heavy-gate] INFO: allowed", result.stderr)
        self.no_macos_figure_was_read()

    def test_the_check_line_does_not_promise_a_pressure_level_on_linux(self):
        result = self.gate()
        self.assertIn("memory free >= 30%", result.stderr)
        self.assertNotIn("level 1 to", result.stderr)

    @pruned
    def test_memory_free_is_the_rule_and_30_percent_is_the_edge(self):
        for free, rc in ((62, 0), (31, 0), (30, 0), (29, 1), (4, 1)):
            with self.subTest(free):
                self.set_memory(free)
                result = self.gate()
                self.assertEqual(result.returncode, rc, result.stderr)
                if rc:
                    self.assertIn(f"refused: memory free {free}% (needs >= 30%)", result.stderr)
        self.no_macos_figure_was_read()

    @pruned
    def test_an_unreadable_meminfo_refuses(self):
        (self.proc / "meminfo").unlink()
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("refused: memory free unreadable% (needs >= 30%)", result.stderr)

    @pruned
    def test_the_load_rule_reads_the_5_minute_figure(self):
        self.set_load("40.00", "3.00")           # a spike in the 1-minute figure does not refuse
        self.assertEqual(self.gate().returncode, 0)
        self.set_load("1.00", "14.20")
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertRegex(result.stderr, r"refused: 5-minute load average 14\.20 is above the 12 limit \(\d+ cores\); no new heavy job starts until it falls")
        self.no_macos_figure_was_read()

    @pruned
    def test_an_unreadable_loadavg_refuses(self):
        (self.proc / "loadavg").unlink()
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("5-minute load average is unreadable", result.stderr)

    @pruned
    def test_the_disk_floor_reads_linux_df(self):
        self.set_free(10)
        result = self.gate()
        self.assertEqual(result.returncode, 76, result.stderr)
        self.assertIn("REFUSED: 10.0 GB free on /, under the 15 GB floor", result.stderr)
        self.set_free(15)
        self.assertEqual(self.gate().returncode, 0)

    @pruned
    def test_a_job_runs_with_its_exit_status_and_holds_a_slot(self):
        result = self.gate("--", "sh", "-c", "exit 7")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("allowed; running: sh -c exit 7", result.stderr)
        job, release = self.hold("a")
        self.assertTrue(self.lock.is_symlink(), "the job holds slot 1")
        self.assertEqual(os.readlink(self.lock), str(job.pid))
        release.write_text("")
        job.wait(timeout=30)
        self.assertFalse(self.lock.is_symlink(), "the slot is released at exit")

    @pruned
    def test_waiting_for_memory_runs_the_job_once_it_is_free(self):
        self.set_memory(10)
        # The job waits as long as the test lets it (--wait 600): the memory change below, not a deadline, is what lets it run. The two
        # waits are hang guards (60 s), so a slow start in a loaded pod cannot fail the test.
        job = self.start("--wait", "600", "--", "sh", "-c", "echo ran")
        self.addCleanup(macos.HeavyGate.end_job, job)
        self.assertTrue(self.wait_for(lambda: self.waiters.exists(), 60), "the job is waiting")
        self.set_memory(60)
        out, err = job.communicate(timeout=60)
        self.assertEqual(job.returncode, 0, err)
        self.assertIn("ran", out)

    def test_an_os_that_is_neither_is_refused(self):
        (self.bin / "uname").write_text("#!/bin/sh\necho FreeBSD\n")
        result = self.gate()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("macOS and Linux only", result.stderr)


def pressure(avg10):
    return f"some avg10={avg10} avg60=1.00 avg300=1.00 total=123\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n"


class LinuxDiskPressure(LinuxGateCase):
    def setUp(self):
        super().setUp()
        (self.proc / "pressure").mkdir()
        self.set_pressure("1.00")
        (self.bin / "sleep").write_text('#!/bin/sh\nif [ -f "$FAKE/on_sleep" ]; then sh "$FAKE/on_sleep"; rm -f "$FAKE/on_sleep"; fi\nexec /bin/sleep "$@"\n')
        (self.bin / "sleep").chmod(0o755)

    def set_pressure(self, avg10):
        tmp = self.proc / "pressure" / "io.new"
        tmp.write_text(pressure(avg10))
        os.replace(tmp, self.proc / "pressure" / "io")

    def limit(self, value):
        return {"env": {"HEAVY_GATE_MAX_IO_PRESSURE": value}}

    @pruned
    def test_a_limit_refuses_above_it_at_either_reading(self):
        for first, second, rc, line in (("2.00", None, 0, ""), ("5.00", None, 0, ""), ("7.50", None, 1, "refused: disk pressure (some avg10) 7.50 is above the 5 limit"),
                                        ("2.00", "9.00", 1, "refused: disk pressure (some avg10) 9.00 is above the 5 limit")):
            with self.subTest(first=first, second=second):
                self.set_pressure(first)
                if second:
                    (self.fake / "on_sleep").write_text(f'printf "%s" "{pressure(second)}" > "{self.proc}/pressure/io"\n')
                result = self.gate(**self.limit("5"))
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertIn(line, result.stderr)

    def test_the_limit_comes_from_the_environment_then_the_file(self):
        self.set_pressure("7.00")
        (self.root / "max-io-pressure").write_text("# busy disks\n\n8\n")
        self.assertEqual(self.gate().returncode, 0)
        result = self.gate(**self.limit("6"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("above the 6 limit", result.stderr)
        self.set_pressure("9.00")
        result = self.gate()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("above the 8 limit", result.stderr)

    def test_waiting_runs_the_job_once_pressure_falls(self):
        self.set_pressure("9.00")
        job = self.start("--wait", "600", "--", "sh", "-c", "echo ran", env={"HEAVY_GATE_MAX_IO_PRESSURE": "5"})   # released by the pressure change, not a deadline
        self.addCleanup(macos.HeavyGate.end_job, job)
        self.assertTrue(self.wait_for(lambda: self.log_file.exists() and "refused" in self.log_file.read_text(), 60), "the job was refused and is waiting")
        self.set_pressure("1.00")
        out, err = job.communicate(timeout=60)   # hang guard
        self.assertEqual(job.returncode, 0, err)
        self.assertIn("refused: disk pressure (some avg10) 9.00 is above the 5 limit", err)
        self.assertIn("ran", out)

    def test_a_limit_that_cannot_be_used_refuses(self):
        (self.proc / "pressure" / "no-avg10").write_text("some total=1\n")
        for what, limit, change in (("not a number", "busy", None), ("no pressure file", "5", lambda: (self.proc / "pressure" / "io").unlink()),
                                    ("no avg10 on the some line", "5", lambda: os.replace(self.proc / "pressure" / "no-avg10", self.proc / "pressure" / "io"))):
            with self.subTest(what):
                if change:
                    change()
                result = self.gate(**self.limit(limit))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertRegex(result.stderr, r"refused: disk pressure (limit: .* is \"busy\", not a number|\(some avg10\) is unreadable and a limit of 5 is set)")

    @pruned
    def test_no_limit_changes_nothing(self):
        self.set_pressure("99.00")
        result = self.gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("disk pressure", result.stderr)


class LinuxGateLog(LinuxGateCase):
    def entries(self):
        return [json.loads(line) for line in self.log_file.read_text().splitlines()]

    @pruned
    def test_a_check_writes_one_line_with_the_readings(self):
        (self.proc / "pressure").mkdir()
        (self.proc / "pressure" / "io").write_text(pressure("3.50"))
        self.set_load("2.10", "3.00")
        self.assertEqual(self.gate().returncode, 0)
        (entry,) = self.entries()
        self.assertRegex(entry.pop("ts"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(entry, {"event": "allowed", "reason": None, "load1": 2.1, "load5": 3.0, "load15": 1.0, "mem_free_pct": 62, "io_pressure_some_avg10": 3.5,
                                 "free_gb": 500.0, "slots_in_use": 0, "command": None})

    def test_a_wrapped_job_logs_start_and_end(self):
        result = self.gate("--", "sh", "-c", "exit 7")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual([(e["event"], e["command"]) for e in self.entries()], [("allowed", "sh -c exit 7"), ("start", "sh -c exit 7"), ("end", "sh -c exit 7")])
        end = self.entries()[-1]
        self.assertEqual(end["exit_code"], 7)
        self.assertIsInstance(end["seconds"], int)

    @pruned
    def test_a_refused_start_logs_no_start(self):
        self.set_memory(10)
        result = self.gate("--", "true")
        self.assertEqual(result.returncode, 75, result.stderr)
        (entry,) = self.entries()
        self.assertEqual(entry["event"], "refused")
        self.assertEqual(entry["reason"], "memory free 10% (needs >= 30%)")

    def test_a_refusal_before_the_readings_still_logs_them(self):
        (self.proc / "pressure").mkdir()
        (self.proc / "pressure" / "io").write_text(pressure("3.50"))
        self.set_load("2.10", "3.00")
        self.set_free(1)
        self.assertEqual(self.gate().returncode, 76)
        (entry,) = self.entries()
        self.assertEqual(entry["event"], "refused")
        self.assertEqual((entry["load5"], entry["mem_free_pct"], entry["io_pressure_some_avg10"]), (3.0, 62, 3.5))

    def test_a_watchdog_stop_logs_its_end(self):
        result = self.gate("--", "sh", "-c", 'echo low memory > "$HEAVY_GATE_LOCK.stopped.$PPID"; exit 1')
        self.assertEqual(result.returncode, 137, result.stderr)
        self.assertEqual([(e["event"], e.get("exit_code")) for e in self.entries()][-1], ("end", 137))

    @pruned
    def test_an_unwritable_log_changes_nothing(self):
        blocker = self.root / "blocker"
        blocker.write_text("")
        result = self.gate("--", "sh", "-c", "exit 7", env={"HEAVY_GATE_LOG": str(blocker / "log.jsonl")})
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stderr.count("could not write the log"), 1, result.stderr)


class LinuxWatchdog(LinuxBase, macos_watchdog.WatchdogBase):
    """The daemon on Linux: the same stop-the-biggest-tree behaviour, reading MemAvailable instead of memory_pressure."""

    def setUp(self):
        macos_watchdog.WatchdogBase.setUp(self)
        self.env = self.build(self.root, self.env)

    gate = macos_watchdog.WatchdogBase.gate
    err = macos_watchdog.WatchdogBase.err
    daemon = macos_watchdog.WatchdogBase.daemon
    daemon_log = macos_watchdog.WatchdogBase.daemon_log

    def test_low_memory_stops_the_biggest_job_with_137_and_a_reason(self):
        small = self.gate("small", macos_watchdog.SMALL)
        big = self.gate("big", macos_watchdog.BIG)
        self.assertTrue(self.wait_for((self.root / "ready.big").exists, 20), "the big job has its memory")
        self.daemon()
        self.set_memory(4)
        self.step(2)  # two low readings in a row
        big.wait(timeout=macos_watchdog.HANG_GUARD)
        self.assertEqual(big.returncode, 137, self.err("big"))
        self.assertIn("[heavy-gate] ERROR: the memory watchdog (heavy-gate-watchdog) stopped this job; exit 137 is not a failure of the job itself: free memory 4% (floor 10%)", self.err("big"))
        self.assertIsNone(small.poll(), "the smaller job is still alive")
        self.assertTrue(any("heavy-gate-watchdog stopped pid" in line and "free memory 4%" in line for line in self.daemon_log().splitlines()), self.daemon_log())
        self.no_macos_figure_was_read()

    @pruned
    def test_healthy_memory_stops_nothing(self):
        job = self.held_job("a", 5)
        self.daemon()
        self.step(3)  # three polls with memory fine
        self.release_job(job)
        self.assertEqual(job.returncode, 5, self.err("a"))
        self.assertNotIn("stopped pid", self.daemon_log())

    def test_a_meminfo_it_cannot_read_counts_as_not_low(self):
        job = self.held_job("a", 5)
        (self.proc / "meminfo").unlink()
        self.daemon()
        self.step(3)  # three polls with no reading
        self.release_job(job)
        self.assertEqual(job.returncode, 5, self.err("a"))
        self.assertNotIn("stopped pid", self.daemon_log())


REPO = Path(__file__).resolve().parents[2]


def ignored(profile, chezmoi_os):
    """The destination patterns .chezmoiignore lists for this profile and OS (a render with the OS overridden)."""
    text = (REPO / ".chezmoiignore").read_text()
    src = REPO if old_suite.OLD else source_slice.source_for(text)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("{}\n")
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "execute-template", "--override-data",
                            json.dumps({"profile": profile, "chezmoi": {"os": chezmoi_os}})],
                           input=text, capture_output=True, text=True, timeout=120, env={**os.environ, "HOME": tmp})
    assert r.returncode == 0, r.stderr
    return {line.strip() for line in r.stdout.splitlines() if line.strip() and not line.startswith("#")}


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi is not installed")
class LinuxInstall(unittest.TestCase):
    UNIT = REPO / "dot_config/systemd/user/heavy-gate-watchdog.service"
    LOAD = REPO / "run_onchange_after_73_heavy_gate_watchdog_systemd.sh.tmpl"
    DAEMON = ".local/bin/heavy-gate-watchdog"
    UNIT_DEST = ".config/systemd/user/heavy-gate-watchdog.service"
    PLIST_DEST = "Library/LaunchAgents/local.heavy-gate-watchdog.plist"

    def test_the_unit_runs_the_daemon_forever(self):
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.optionxform = str
        parser.read_string(self.UNIT.read_text())
        self.assertEqual(parser["Service"]["ExecStart"], "/bin/sh %h/.local/bin/heavy-gate-watchdog")
        self.assertEqual(parser["Service"]["Restart"], "always")
        self.assertEqual(parser["Install"]["WantedBy"], "default.target")
        self.assertNotIn("Nice", parser["Service"], "no Nice: it has to run exactly when memory is short")

    def test_the_loader_is_valid_sh_and_reruns_when_the_unit_or_the_daemon_changes(self):
        text = self.LOAD.read_text()
        src = REPO if old_suite.OLD else source_slice.source_for(text)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "chezmoi.yaml"
            cfg.write_text("{}\n")
            r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "execute-template", "--override-data", json.dumps({"profile": "personal"})],
                               input=text, capture_output=True, text=True, timeout=60, env={**os.environ, "HOME": tmp})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(subprocess.run(["sh", "-n"], input=r.stdout, text=True, capture_output=True).returncode, 0)
        for source in (self.UNIT, REPO / "dot_local/bin/executable_heavy-gate-watchdog"):
            self.assertIn(hashlib.sha256(source.read_bytes()).hexdigest(), r.stdout, source.name)

    def test_the_loader_is_a_clean_notice_when_there_is_no_user_manager(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "bin"
            stub.mkdir()
            (stub / "systemctl").write_text("#!/bin/sh\nexit 1\n")
            (stub / "systemctl").chmod(0o755)
            script = Path(tmp) / "load.sh"
            script.write_text("".join(line for line in self.LOAD.read_text().splitlines(True) if "{{" not in line))   # the two hash comments are the only template lines
            r = subprocess.run(["sh", str(script)], capture_output=True, text=True, env={"PATH": f"{stub}:/usr/bin:/bin", "HOME": tmp})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no systemd user manager here", r.stdout)

    def test_each_os_deploys_its_own_watchdog_pieces_and_no_other(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile, os="linux"):
                ig = ignored(profile, "linux")
                self.assertNotIn(self.DAEMON, ig)
                self.assertNotIn(self.UNIT_DEST, ig)
                self.assertNotIn("73_heavy_gate_watchdog_systemd.sh", ig)
                self.assertIn(self.PLIST_DEST, ig)
                self.assertIn("72_heavy_gate_watchdog_launchd.sh", ig)
            with self.subTest(profile, os="darwin"):
                ig = ignored(profile, "darwin")
                self.assertNotIn(self.DAEMON, ig)
                self.assertNotIn(self.PLIST_DEST, ig)
                self.assertNotIn("72_heavy_gate_watchdog_launchd.sh", ig)
                self.assertIn(self.UNIT_DEST, ig)
                self.assertIn("73_heavy_gate_watchdog_systemd.sh", ig)
        with self.subTest("termux"):
            ig = ignored("termux", "android")
            for name in (self.DAEMON, self.UNIT_DEST, "73_heavy_gate_watchdog_systemd.sh", self.PLIST_DEST):
                self.assertIn(name, ig)


if __name__ == "__main__":
    unittest.main()
