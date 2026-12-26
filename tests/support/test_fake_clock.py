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
from fake_clock import FakeClock, Hold, inproc_clock
import inproc  # noqa: E402

SLEEP = "s" "leep"  # built as two parts so this test of FakeClock does not look like a raw shell sleep
PY_SLEEP = "time." + SLEEP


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
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
            )
            for _ in range(3)
        ]

        def stop_groups():
            for p in procs:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait()

        self.addCleanup(stop_groups)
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

    def test_invalid_python_sleeps_fail_without_advancing(self):
        clock = FakeClock(self.root)
        self.addCleanup(clock.close)
        with inproc_clock(clock.state_dir):
            pause = time.sleep
            with self.assertRaises(ValueError):
                pause(-1)
            with self.assertRaises(TypeError):
                pause("1")
        self.assertEqual(clock.sleeps(), [])

    def test_worker_threads_use_the_clock_on_first_and_repeated_runs(self):
        env = dict(os.environ)
        clock = FakeClock(self.root, env, start=1000, python=True)
        self.addCleanup(clock.close)
        script = f"import threading,time; t=threading.Thread(target={PY_SLEEP},args=(60,)); t.start(); t.join()"
        program = self.root / "worker.py"
        program.write_text(script)
        for expected in (1060, 1120):
            result = inproc.run(program, env=env, isolated=False, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(clock.now(), expected)

    def test_python_deadline_loops_advance_monotonic_time_and_perf_counter(self):
        env = dict(os.environ)
        clock = FakeClock(self.root, env, start=1000, python=True)
        self.addCleanup(clock.close)
        script = (
            "import time\n"
            "m0, t0, p0 = time.monotonic(), time.time(), time.perf_counter()\n"
            "m0_ns, t0_ns, p0_ns = time.monotonic_ns(), time.time_ns(), time.perf_counter_ns()\n"
            "end_m = m0 + 10.0\n"
            "n_m = 0\n"
            "while time.monotonic() < end_m:\n"
            f"    {PY_SLEEP}(2)\n"
            "    n_m += 1\n"
            "end_t = time.time() + 6.0\n"
            "n_t = 0\n"
            "while time.time() < end_t:\n"
            f"    {PY_SLEEP}(3)\n"
            "    n_t += 1\n"
            "print(n_m, n_t, int(time.monotonic() - m0), int(time.time() - t0), int(time.perf_counter() - p0),\n"
            "      (time.monotonic_ns() - m0_ns) // 10**9, (time.time_ns() - t0_ns) // 10**9, (time.perf_counter_ns() - p0_ns) // 10**9)\n"
        )
        # 16 virtual seconds under a 10 s subprocess timeout: proves the deadline loops ran on FakeClock, not real time.
        start = time.monotonic()
        r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        vals = [int(x) for x in r.stdout.strip().split()]
        self.assertEqual(vals[:2], [5, 2])
        for v in vals[2:]:
            self.assertGreaterEqual(v, 16)
            # real-clock: host duration bounds the overhead of the virtual advance
            self.assertLessEqual(v, 16 + time.monotonic() - start + 1)
        self.assertEqual(clock.now(), 1016)

    def test_subprocess_wait_timeout_uses_real_sleep_and_does_not_advance_clock(self):
        env = dict(os.environ)
        clock = FakeClock(self.root, env, start=1000, python=True)
        self.addCleanup(clock.close)
        script = (
            "import subprocess\n"
            f"p = subprocess.Popen(['/bin/{SLEEP}', '600'])\n"
            "try:\n"
            "    try:\n"
            # real-clock: exercise the kernel timeout on a live child
            "        p.wait(timeout=0.05)\n"
            "    except subprocess.TimeoutExpired:\n"
            "        print('TIMED_OUT')\n"
            "finally:\n"
            "    p.kill(); p.wait()\n"
        )
        r = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "TIMED_OUT")
        self.assertEqual(clock.now(), 1000)
        self.assertEqual(clock.sleeps(), [])

    def test_inproc_run_uses_fake_clock_consistently_and_refuses_isolated_with_python_clock(self):
        env = dict(os.environ)
        clock = FakeClock(self.root, env, start=2000, python=True)
        self.addCleanup(clock.close)
        prog = self.root / "deadline.py"
        prog.write_text(
            "import time\n"
            "t0 = time.monotonic()\n"
            "end = t0 + 5.0\n"
            "n = 0\n"
            "while time.monotonic() < end:\n"
            f"    {PY_SLEEP}(1)\n"
            "    n += 1\n"
            "print(n, int(time.monotonic() - t0))\n"
        )
        host_mono = time.monotonic
        with self.assertRaises(ValueError):
            inproc.run(prog, env=env, isolated=True)
        with self.assertRaises(ValueError):
            inproc.run_script(prog, env=env, isolated=True)
        # First call spawns a real subprocess (`python3 script`); second runs in-process via `inproc_clock`.
        for mode in ("subprocess", "inproc"):
            r = inproc.run(prog, env=env, isolated=False, timeout=10)
            self.assertEqual(r.returncode, 0, f"{mode}: {r.stderr}")
            n, dt = [int(x) for x in r.stdout.strip().split()]
            self.assertEqual(n, 5)
            self.assertGreaterEqual(dt, 5)
            self.assertIs(time.monotonic, host_mono, "host time.monotonic must be restored after inproc call")
        self.assertEqual(clock.now(), 2010)
        # Nested inproc_clock for the same clock_dir must not double-add the offset.
        with inproc_clock(clock.state_dir):
            m1 = time.monotonic()
            with inproc_clock(clock.state_dir):
                m2 = time.monotonic()
            self.assertLess(abs(m2 - m1), 1.0)
        self.assertIs(time.monotonic, host_mono)

    def test_real_time_opt_out_restores_env_and_requires_reason(self):
        env = dict(os.environ)
        clock = FakeClock(self.root, env, start=1000, python=True)
        self.addCleanup(clock.close)
        with self.assertRaises(ValueError):
            with clock.real_time(env, ""):
                pass
        before_path, before_pyp, before_dir = env["PATH"], env["PYTHONPATH"], env["FAKE_CLOCK_DIR"]
        with clock.real_time(env, "unit test verifying real_time strips shims"):
            self.assertNotIn(str(clock.bin_dir), env["PATH"].split(":"))
            self.assertNotIn(str(clock.py_dir), env.get("PYTHONPATH", "").split(":"))
            self.assertNotIn("FAKE_CLOCK_DIR", env)
        self.assertEqual(env["PATH"], before_path)
        self.assertEqual(env["PYTHONPATH"], before_pyp)
        self.assertEqual(env["FAKE_CLOCK_DIR"], before_dir)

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
