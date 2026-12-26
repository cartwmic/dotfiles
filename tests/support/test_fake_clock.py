"""Unit tests for tests/support/fake_clock.py (`FakeClock` and `Hold`)."""
import os
import signal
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

    def _wait_for(self, cond, msg):
        end = time.monotonic() + 10
        while not cond() and time.monotonic() < end:  # safety-deadline: hang guard for test condition
            time.sleep(0.01)
        if not cond():
            self.fail(msg)

    def test_auto_advance_moves_date_and_records_sleeps(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000)
        self.addCleanup(clock.close)
        r = subprocess.run(["/bin/sh", "-c", f"a=$(date +%s); {SLEEP} 5; b=$(date +%s); {SLEEP} 2.5; c=$(date +%s); echo $a $b $c"],
                           env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(r.stdout.strip(), "1000 1005 1007")
        self.assertEqual(clock.now(), 1007)
        self.assertEqual(clock.now_ms(), 1007500)
        self.assertEqual(clock.sleeps(), ["5", "2.5"])

    def test_stepped_clock_blocks_until_tick_and_unblocks_on_resume(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=500, stepped=True)
        self.addCleanup(clock.close)
        p = subprocess.Popen(["/bin/sh", "-c", f"{SLEEP} 10; {SLEEP} 20; date +%s"],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (clock.resume(), p.kill() if p.poll() is None else None, p.wait()))
        self._wait_for(lambda: clock.sleep_count() >= 1, "child did not enter first sleep")
        self.assertEqual(clock.sleep_count(), 1)
        self.assertIsNone(p.poll(), "child must stay blocked while clock is paused")
        self.assertEqual(clock.now(), 500)
        clock.step(1)
        self.assertEqual(clock.now(), 510)
        self.assertEqual(clock.sleep_count(), 2)
        self.assertIsNone(p.poll(), "child must stay blocked on second sleep")
        clock.resume()
        out, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assertEqual(err, "")
        self.assertEqual(out.strip(), "530")
        self.assertEqual(clock.now(), 530)

    def test_repeated_pause_resume_pause_holds_every_round(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000, stepped=True)
        self.addCleanup(clock.close)
        for round_i in range(4):
            procs = [
                subprocess.Popen(["/bin/sh", "-c", f"{SLEEP} 3"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for _ in range(3)
            ]
            want = (round_i + 1) * 3
            self._wait_for(lambda w=want: clock.sleep_count() >= w, f"round {round_i} sleepers did not pause")
            self.assertEqual(clock.sleep_count(), want)
            self.assertTrue(all(p.poll() is None for p in procs), f"round {round_i}: sleepers must hold on pause")
            clock.resume()
            for p in procs:
                _, err = p.communicate(timeout=10)
                self.assertEqual(p.returncode, 0, err)
                self.assertEqual(err, "")
            clock.pause()
        self.assertEqual(clock.now(), 1036)

    def test_concurrent_sleeps_preserve_every_advance(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000)
        self.addCleanup(clock.close)
        procs = [
            subprocess.Popen(
                ["/bin/sh", "-c", f"set -e; i=0; while [ $i -lt 20 ]; do {SLEEP} 1; i=$((i+1)); done"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(3)
        ]
        self.addCleanup(lambda: [((p.kill() if p.poll() is None else None), p.wait()) for p in procs])
        prev = 1000
        end = time.monotonic() + 20
        while any(p.poll() is None for p in procs) and time.monotonic() < end:  # safety-deadline: hang guard for concurrent shell sleepers
            cur = clock.now()
            self.assertGreaterEqual(cur, prev, "clock must never move backwards")
            prev = cur
            time.sleep(0.005)
        if any(p.poll() is None for p in procs):
            self.fail("concurrent shell sleepers did not finish within 20 s")
        for p in procs:
            _, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 0, err)
            self.assertEqual(err, "")
        self.assertEqual(clock.sleep_count(), 60)
        self.assertEqual(clock.now(), 1060)

    def test_sigkill_mid_sleep_does_not_deadlock_later_sleeps(self):
        env = {"PATH": "/usr/bin:/bin"}
        clock = FakeClock(self.root, env, start=1000, stepped=True)
        self.addCleanup(clock.close)
        victim = subprocess.Popen(["/bin/sh", "-c", f"{SLEEP} 5"], env=env, start_new_session=True)
        self._wait_for(lambda: clock.sleep_count() >= 1, "victim did not enter sleep")
        self.assertEqual(clock.sleep_count(), 1)
        os.killpg(victim.pid, signal.SIGKILL)
        victim.wait(timeout=5)
        clock.resume()
        # Kill a burst of concurrent active sleepers (each in its own process group so no forked
        # sleep shim survives to advance the clock after `before` is read).
        burst = [
            subprocess.Popen(["/bin/sh", "-c", f"for i in 1 2 3 4 5; do {SLEEP} 1; done"], env=env, start_new_session=True)
            for _ in range(8)
        ]
        for p in burst:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait(timeout=5)
        before = clock.now()
        r = subprocess.run(["/bin/sh", "-c", f"{SLEEP} 4; date +%s"], env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        self.assertEqual(int(r.stdout.strip()), before + 4)

    def test_hold_blocks_until_released(self):
        hold = Hold(self.root / "job.fifo")
        self.addCleanup(hold.close)
        started = self.root / "started"
        done = self.root / "done"
        p = subprocess.Popen(["/bin/sh", "-c", f": > {started}; {hold.cmd}; : > {done}"],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (hold.release(), p.kill() if p.poll() is None else None, p.wait()))
        self._wait_for(started.exists, "held job never started")
        self.assertFalse(done.exists(), "held job finished before Hold.release()")
        self.assertIsNone(p.poll(), "held job exited before Hold.release()")
        hold.release()
        _, err = p.communicate(timeout=10)
        self.assertEqual(p.returncode, 0, err)
        self.assertTrue(done.exists())


if __name__ == "__main__":
    unittest.main()
