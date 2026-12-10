"""scripts/ci-par-suites.py: each suite runs in its own forked process that starts as a new `python3 -m unittest discover` would, and a
parent that would hand its children changed state (a leak) fails every suite instead of running it."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

SUITES = Path(__file__).resolve().parents[2] / "scripts" / "ci-par-suites.py"

# what a test sees of its process at its start: compared between the forked runner and a new `python3 -m unittest`
PROBE = textwrap.dedent("""\
    import json, os, sys, tempfile, unittest
    class T(unittest.TestCase):
        def test_state(self):
            with open(os.environ["PROBE_OUT"], "w") as f:
                json.dump({"path0": sys.path[0], "path_has_suite": os.path.abspath("probe") in sys.path, "cwd": os.getcwd(),
                           "argv": sys.argv, "tempdir": tempfile.gettempdir(), "env": sorted(k for k in os.environ if k != "PROBE_OUT"),
                           "warnings": sys.warnoptions}, f)
    """)


def load_runner():
    spec = importlib.util.spec_from_file_location("ci_par_suites", SUITES)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeUse:
    """A clock and a CPU counter the test moves by hand: `at(seconds, cpu)` sets both, so no test waits on time."""
    def __init__(self):
        self.now, self.cpu = 100.0, 0.0

    def at(self, now, cpu):
        self.now, self.cpu = now, cpu

    def usage(self):
        return self.cpu

    def clock(self):
        return self.now


class AdmissionTest(unittest.TestCase):
    """Admission decides when a suite beyond the JOBS slots may start: only on a reading, taken over at least a tick, that shows half a
    CPU or more idle, one suite a reading, up to 2 x JOBS."""
    def setUp(self):
        self.mod = load_runner()
        self.use = FakeUse()
        self.adm = self.mod.Admission(4, usage=self.use.usage, clock=self.use.clock)

    def reading(self, secs, cpus_busy):
        """Move on `secs` with the pod using `cpus_busy` CPUs on average over them, and read."""
        self.use.at(self.use.now + secs, self.use.cpu + secs * cpus_busy)
        self.adm.read()

    def test_a_free_slot_always_starts_a_suite(self):
        self.assertTrue(self.adm.may_start(0))
        self.assertTrue(self.adm.may_start(3))

    def test_no_reading_yet_or_a_busy_pod_starts_nothing_beyond_the_slots(self):
        self.assertFalse(self.adm.may_start(4), "no reading yet")
        self.reading(0.5, 3.75)   # 0.25 CPU idle
        self.assertFalse(self.adm.may_start(4))
        self.reading(0.5, 4.0)
        self.assertFalse(self.adm.may_start(4))

    def test_an_idle_cpu_admits_one_suite_a_reading_up_to_twice_the_slots(self):
        self.reading(0.5, 2.5)   # 1.5 idle
        self.assertTrue(self.adm.may_start(4))
        self.assertFalse(self.adm.may_start(5), "the same reading does not admit a second")
        for running in (5, 6, 7):
            self.reading(0.5, 2.5)
            self.assertTrue(self.adm.may_start(running))
        self.reading(0.5, 2.5)
        self.assertFalse(self.adm.may_start(8), "the cap is 8 for 4 slots")

    def test_exactly_half_an_idle_cpu_admits_and_a_reading_shorter_than_a_tick_does_not_count(self):
        self.reading(0.5, 3.5)
        self.assertTrue(self.adm.may_start(4))
        self.reading(0.125, 0.0)   # shorter than a tick (0.25 s): not a reading, so the used one stays used
        self.assertFalse(self.adm.may_start(4))
        self.reading(0.125, 0.0)   # now a whole tick since the last reading, and nothing used in it: 4 CPUs idle
        self.assertTrue(self.adm.may_start(4))

    def test_a_counter_that_cannot_be_read_never_admits_beyond_the_slots(self):
        self.use.usage = lambda: None
        adm = self.mod.Admission(4, usage=self.use.usage, clock=self.use.clock)
        self.use.at(self.use.now + 5, 0.0)
        adm.read()
        self.assertFalse(adm.may_start(4))
        self.assertTrue(adm.may_start(3))

    def test_the_counter_is_the_pods_cgroup_cpu_stat_and_none_when_it_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            no_stat = str(root / "no-proc-stat")   # the cgroup is the only counter in these cases
            (root / "grp").mkdir()
            (root / "grp" / "cpu.stat").write_text("usage_usec 2500000\nuser_usec 1\n")
            (root / "cpu.stat").write_text("usage_usec 7000000\n")
            own = root / "own"
            own.write_text("0::/grp\n")
            self.assertEqual(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=no_stat), 2.5)
            own.write_text("0::/\n")
            self.assertEqual(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=no_stat), 7.0, "a pod whose cgroup is the mount's root")
            own.write_text("0::/missing\n")
            self.assertIsNone(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=no_stat))
            own.write_text("12:cpu:/grp\n")   # cgroup v1: no counter of this kind
            self.assertIsNone(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=no_stat))
            (root / "cpu.stat").write_text("user_usec 1\n")
            own.write_text("0::/\n")
            self.assertIsNone(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=no_stat))

    def test_where_the_cgroup_counter_cannot_be_read_the_machines_busy_seconds_are_the_counter(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            own, stat = root / "own", root / "stat"
            own.write_text("12:cpu:/grp\n")   # cgroup v1: no cgroup counter
            # user nice system idle iowait irq softirq steal guest guest_nice: busy is all but idle and iowait; guest is already in user
            stat.write_text("cpu  300 20 100 9000 50 30 40 10 5 0\ncpu0 1 2 3 4 5 6 7 8 0 0\nintr 123\n")
            hz = os.sysconf("SC_CLK_TCK")
            self.assertEqual(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=str(stat)), (300 + 20 + 100 + 30 + 40 + 10) / hz)
            stat.write_text("intr 123\n")
            self.assertIsNone(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=str(stat)), "no cpu line")
            stat.write_text("cpu  1 2\n")
            self.assertIsNone(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=str(stat)), "too few fields")
            stat.write_text("cpu  300 20 100 9000 50 30 40 10 5 0\n")
            (root / "cpu.stat").write_text("usage_usec 4000000\n")
            own.write_text("0::/\n")
            self.assertEqual(self.mod.cpu_seconds(cgroup=str(root), own=str(own), stat=str(stat)), 4.0, "a readable cgroup counter is used first")


class CiParSuitesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def suite(self, name, body, fname=None):
        (self.root / name).mkdir()
        (self.root / name / (fname or f"test_{name}.py")).write_text(textwrap.dedent(body))

    def run_suites(self, *specs, jobs=2, env=None, pre=None):
        """Run the runner over specs from self.root. pre: python run in the parent after the runner's imports and before main()."""
        if pre is None:
            cmd = [sys.executable, str(SUITES), str(jobs), *specs]
        else:
            cmd = [sys.executable, "-c", "import runpy, sys; sys.argv = sys.argv[1:]; g = runpy.run_path(sys.argv[0]); "
                   + pre + "; sys.exit(g['main']())", str(SUITES), str(jobs), *specs]
        r = subprocess.run(cmd, cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return {x["suite"]: x for x in json.loads(r.stdout)}

    def test_each_suite_runs_in_its_own_process_and_nothing_it_changes_reaches_the_next(self):
        self.suite("a", """\
            import os, unittest
            class T(unittest.TestCase):
                def test_a(self):
                    os.environ["CI_PAR_SUITES_LEAK"] = "a"; os.chdir("/"); unittest.CI_PAR_SUITES_LEAK = True
                    open(os.environ["MARKS"] + ".a", "w").write(str(os.getpid()))
            """)
        self.suite("b", """\
            import os, unittest
            class T(unittest.TestCase):
                def test_b(self):
                    self.assertNotIn("CI_PAR_SUITES_LEAK", os.environ)
                    self.assertFalse(hasattr(unittest, "CI_PAR_SUITES_LEAK"), "a module change in suite a reached suite b")
                    self.assertNotEqual(os.getcwd(), "/")
                    open(os.environ["MARKS"] + ".b", "w").write(str(os.getpid()))
            """)
        marks = str(self.root / "marks")
        res = self.run_suites("a", "b", jobs=1, env=dict(os.environ, MARKS=marks))
        self.assertEqual([res["a"]["rc"], res["b"]["rc"]], [0, 0], res)
        pids = {Path(marks + ".a").read_text(), Path(marks + ".b").read_text()}
        self.assertEqual(len(pids), 2, "one process per suite")
        self.assertIn("Ran 1 test", res["b"]["out"])
        self.assertGreater(res["a"]["cpu"], 0)

    def test_an_idle_pod_starts_a_suite_beyond_the_slots(self):
        """Three suites, two slots, a counter that reads no CPU used: all three block on a barrier that opens only when all three run at once
        (it breaks after 60 s and fails them), so it opens only if the pool admitted the third beside the two. (That a busy pod admits
        none is AdmissionTest's: it needs a pod that stays busy, which a test can set only on the counter.)"""
        for name in "abc":
            self.suite(name, "import builtins, unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        builtins.BARRIER.wait()\n")
        pre = ("import builtins, multiprocessing; builtins.BARRIER = multiprocessing.get_context('fork').Barrier(3, timeout=60); "
               "g['main'].__globals__['cpu_seconds'] = lambda: 0.0")   # main's own globals: run_path's dict is a copy
        res = self.run_suites("a", "b", "c", jobs=2, pre=pre)
        self.assertEqual([res[n]["rc"] for n in "abc"], [0, 0, 0], res)

    def test_a_suite_starts_as_a_new_python3_m_unittest_discover_would(self):
        self.suite("probe", PROBE)
        tmpdir = self.root / "own-tmp"
        tmpdir.mkdir()
        env = dict(os.environ, TMPDIR=str(tmpdir), PROBE_OUT=str(self.root / "forked.json"))
        res = self.run_suites("probe", env=env)
        self.assertEqual(res["probe"]["rc"], 0, res["probe"]["out"])
        env["PROBE_OUT"] = str(self.root / "fresh.json")
        r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "probe", "-v"], cwd=self.root, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        forked, fresh = (json.loads((self.root / n).read_text()) for n in ("forked.json", "fresh.json"))
        self.assertEqual(forked["tempdir"], str(tmpdir), "the suite's own TMPDIR is read, not a choice cached by the parent")
        forked["argv"][0] = fresh["argv"][0] = "-"   # the program name differs only in how the interpreter path is spelled
        self.assertEqual(forked, fresh)
        self.assertEqual(r.stderr.splitlines()[0], res["probe"]["out"].splitlines()[0], "the same -v line for the test")

    def test_an_environment_change_in_the_parent_is_caught_and_fails_the_suite(self):
        self.suite("good", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n")
        res = self.run_suites("good", pre="import os; os.environ['PLANTED_LEAK'] = '1'")
        self.assertEqual(res["good"]["rc"], 1)
        self.assertIn("a forked suite must start as a new `python3 -m unittest` would", res["good"]["out"])
        self.assertIn("environment changed: PLANTED_LEAK", res["good"]["out"])
        self.assertNotIn("Ran 1 test", res["good"]["out"], "the suite does not run on a changed state")

    def test_a_temporary_folder_choice_cached_in_the_parent_is_caught(self):
        self.suite("good", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n")
        res = self.run_suites("good", pre="import tempfile; tempfile.gettempdir()")
        self.assertEqual(res["good"]["rc"], 1)
        self.assertIn("tempfile.tempdir is cached", res["good"]["out"])

    def test_a_working_directory_change_in_the_parent_is_caught(self):
        self.suite("good", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n")
        (self.root / "elsewhere").mkdir()
        (self.root / "elsewhere" / "good").symlink_to(self.root / "good")
        res = self.run_suites("good", pre="import os; os.chdir('elsewhere')")
        self.assertEqual(res["good"]["rc"], 1)
        self.assertIn("working directory changed", res["good"]["out"])

    def test_a_failing_suite_and_a_pattern_and_the_order_of_results(self):
        self.suite("mixed", """\
            import unittest
            class T(unittest.TestCase):
                def test_ok(self):
                    pass
                def test_bad(self):
                    self.assertEqual(1, 2, "marker-from-fail")
            """)
        (self.root / "mixed" / "only_this.py").write_text("import unittest\nclass O(unittest.TestCase):\n    def test_o(self):\n        pass\n")
        r = subprocess.run([sys.executable, str(SUITES), "2", "mixed", "mixed:only_*.py"], cwd=self.root, capture_output=True, text=True, timeout=60)
        out = json.loads(r.stdout)
        self.assertEqual([x["suite"] for x in out], ["mixed", "mixed:only_*.py"])
        self.assertEqual(out[0]["rc"], 1)
        self.assertIn("marker-from-fail", out[0]["out"])
        self.assertIn("Ran 2 tests", out[0]["out"])
        self.assertEqual(out[1]["rc"], 0)
        self.assertIn("Ran 1 test", out[1]["out"])
        self.assertIn("test_o (only_this.O", out[1]["out"], "-v names each test")

    def test_an_import_error_fails_the_suite_as_unittest_would(self):
        self.suite("broken", "import no_such_module_here\n")
        res = self.run_suites("broken")
        self.assertEqual(res["broken"]["rc"], 1)
        self.assertIn("no_such_module_here", res["broken"]["out"])

    def held_run(self, code):
        """`held` is listed first and held until DONE exists; `other` makes DONE with `code` in it, then ends. Returns ({suite: result}, ran marker path)."""
        done, log, ran = self.root / "warm.rc", self.root / "warm.log", self.root / "held-ran"
        log.write_text("warm-up log line\n")
        self.suite("held", f"import os, unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertTrue(os.path.exists({str(done)!r}), 'ran before its done-file existed')\n        self.assertNotIn('CI_PAR_HOLD_UNTIL', os.environ)\n        open({str(ran)!r}, 'w').close()\n")
        self.suite("other", f"import os, unittest\nclass T(unittest.TestCase):\n    def test_it(self):\n        self.assertNotIn('CI_PAR_HOLD_UNTIL', os.environ)\n        with open({str(done)!r}, 'w') as f:\n            f.write('{code}\\n')\n")
        env = dict(os.environ, CI_PAR_HOLD_UNTIL=f"held={done}:{log}")
        return self.run_suites("held", "other", jobs=1, env=env), ran

    def test_a_held_suite_waits_for_its_done_file_while_the_others_start_at_once(self):
        res, ran = self.held_run(0)
        self.assertEqual(res["other"]["rc"], 0)
        self.assertEqual(res["held"]["rc"], 0)
        self.assertTrue(ran.exists(), "with code 0 the held suite runs, after the others made the done-file")

    def test_a_held_suite_fails_with_the_log_when_the_step_it_waits_for_failed(self):
        res, ran = self.held_run(3)
        self.assertEqual(res["held"]["rc"], 1)
        self.assertIn("warm-up log line", res["held"]["out"])
        self.assertIn("code 3", res["held"]["out"])
        self.assertFalse(ran.exists(), "the held suite must not run after a failed step")

    def test_a_done_file_that_is_not_a_number_fails_the_held_suite(self):
        res, ran = self.held_run("oops")
        self.assertEqual(res["held"]["rc"], 1)
        self.assertFalse(ran.exists())

    def test_a_hold_that_names_no_suite_is_an_error_not_a_dropped_test(self):
        self.suite("good", "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n")
        env = dict(os.environ, CI_PAR_HOLD_UNTIL="gone=/nope:/nope.log")
        r = subprocess.run([sys.executable, str(SUITES), "1", "good"], cwd=self.root, capture_output=True, text=True, timeout=60, env=env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not among the suites", r.stderr)


if __name__ == "__main__":
    unittest.main()
