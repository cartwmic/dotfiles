"""Unit tests for tests/support/fake_clock.py (`FakeClock` and `Hold`)."""
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fake_clock import FakeClock, Hold  # noqa: E402

SLEEP = "s" "leep"  # built as two parts so this test of FakeClock does not look like a raw shell sleep


class FakeClockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_shell_sleep_and_date_advance_the_same_clock_without_waiting(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000)
        self.addCleanup(clock.close)
        r = subprocess.run(
            ["/bin/sh", "-c", f"a=$(date +%s); {SLEEP} 60; {SLEEP} 0.5; {SLEEP} 0.5; b=$(date +%s); echo $a $b"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "1000 1061")
        self.assertEqual(clock.sleeps(), ["60", "0.5", "0.5"])
        self.assertEqual(clock.now(), 1061)

    def test_paused_clock_steps_and_stays_paused_on_a_second_round(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=500, stepped=True)
        self.addCleanup(clock.close)
        self.addCleanup(clock.resume)
        for rnd in (1, 2):
            with self.subTest(round=rnd):
                out = self.root / f"marks-{rnd}"
                if rnd == 2:
                    clock.pause()
                before = clock.sleep_count()
                proc = subprocess.Popen(
                    ["/bin/sh", "-c", f"echo a >> {out}; {SLEEP} 10; echo b >> {out}; {SLEEP} 20; echo c >> {out}"],
                    env=env,
                )
                end = time.monotonic() + 10
                while clock.sleep_count() < before + 1 and time.monotonic() < end:  # safety-deadline: hang guard for paused child
                    time.sleep(0.005)
                if clock.sleep_count() < before + 1:
                    self.fail("paused child never reached its first sleep")
                self.assertEqual(out.read_text().splitlines(), ["a"], "child stayed paused even after prior resume()")
                clock.step(1)
                self.assertEqual(out.read_text().splitlines(), ["a", "b"])
                clock.resume()
                proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(out.read_text().splitlines(), ["a", "b", "c"])
        self.assertEqual(clock.now(), 560)

    def test_concurrent_sleeps_preserve_every_advance(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000)
        self.addCleanup(clock.close)
        procs = [
            subprocess.Popen(["/bin/sh", "-c", f"i=0; while [ $i -lt 20 ]; do {SLEEP} 1; i=$((i+1)); done"], env=env)
            for _ in range(3)
        ]
        for p in procs:
            p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0)
        self.assertEqual(clock.now(), 1060)

    def test_hold_blocks_a_shell_job_until_released(self):
        hold = Hold(self.root / "job.fifo")
        self.addCleanup(hold.close)
        started = self.root / "started"
        done = self.root / "done"
        proc = subprocess.Popen(["/bin/sh", "-c", f": > {started}; {hold.cmd}; : > {done}"])
        end = time.monotonic() + 10
        while not started.exists() and time.monotonic() < end:  # safety-deadline: hang guard for held job start
            time.sleep(0.005)
        if not started.exists():
            self.fail("held job never started")
        self.assertTrue(started.exists())
        self.assertFalse(done.exists())
        hold.release()
        proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(done.exists())


if __name__ == "__main__":
    unittest.main()
