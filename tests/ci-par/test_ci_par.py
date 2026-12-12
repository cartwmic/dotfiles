"""scripts/ci-par.py: passing suites exit 0; a failing suite or per-test id exits 1 and prints its output; empty dirs fail."""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

RUNNER = Path(__file__).resolve().parents[2] / "scripts" / "ci-par.py"

PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n"
MIXED = textwrap.dedent("""\
    import unittest
    class T(unittest.TestCase):
        def test_ok(self):
            self.assertTrue(True)
        def test_fails_here(self):
            self.assertEqual(1, 2, "marker-from-fail")
    """)


class CiParTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "good").mkdir()
        (self.root / "good" / "test_good.py").write_text(PASS)
        (self.root / "many").mkdir()
        (self.root / "many" / "test_many.py").write_text(MIXED)
        (self.root / "empty").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def run_runner(self, *args):
        r = subprocess.run([sys.executable, str(RUNNER), *args], cwd=self.root, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout

    def test_all_passing_exits_zero_and_reports_wall_time(self):
        rc, out = self.run_runner("--per-test", "good", "good")
        self.assertEqual(rc, 0, out)
        self.assertIn("0 failed", out)
        self.assertIn("wall", out)

    def test_failing_per_test_id_exits_one_and_prints_only_that_failure(self):
        rc, out = self.run_runner("--per-test", "many", "good")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL test_many.T.test_fails_here", out)
        self.assertIn("marker-from-fail", out, "the failing test's output is printed")
        self.assertNotIn("FAIL test_many.T.test_ok", out)
        self.assertIn("1 failed", out)

    def test_every_per_test_id_runs_in_its_own_process_that_shares_no_state_with_the_others(self):
        (self.root / "iso").mkdir()
        (self.root / "iso" / "test_iso.py").write_text(textwrap.dedent("""\
            import os, unittest
            SEEN = []
            class T(unittest.TestCase):
                def test_a(self):
                    SEEN.append("a"); os.environ["CI_PAR_ISO"] = "a"
                    open("pid.a", "w").write(str(os.getpid()))
                def test_b(self):
                    self.assertEqual(SEEN, [], "state set by another id leaked into this one")
                    self.assertNotIn("CI_PAR_ISO", os.environ)
                    open("pid.b", "w").write(str(os.getpid()))
            """))
        rc, out = self.run_runner("--per-test", "iso")
        self.assertEqual(rc, 0, out)
        pids = {(self.root / "iso" / f"pid.{n}").read_text() for n in "ab"}
        self.assertEqual(len(pids), 2, "one process per id")
        self.assertNotIn(str(os.getpid()), pids)

    def test_split_deals_the_ids_to_n_processes_and_reports_a_failing_part(self):
        (self.root / "spl").mkdir()
        (self.root / "spl" / "test_spl.py").write_text(textwrap.dedent("""\
            import os, unittest
            class T(unittest.TestCase):
                def test_a(self): open("pid.a", "w").write(str(os.getpid()))
                def test_b(self): open("pid.b", "w").write(str(os.getpid()))
                def test_c(self): open("pid.c", "w").write(str(os.getpid()))
            """))
        rc, out = self.run_runner("--split", "2", "spl")
        self.assertEqual(rc, 0, out)
        pids = {n: (self.root / "spl" / f"pid.{n}").read_text() for n in "abc"}
        self.assertEqual(pids["a"], pids["c"], "round-robin: the first and third id share the first part")
        self.assertNotEqual(pids["a"], pids["b"])
        self.assertNotIn(str(os.getpid()), pids.values())
        self.assertIn("  spl: 3 ran, 0 skipped", out)
        (self.root / "spl" / "other_spl.py").write_text("import unittest\nclass O(unittest.TestCase):\n    def test_o(self):\n        pass\n")
        rc, out = self.run_runner("--split", "2", "spl:other_*.py")
        self.assertEqual(rc, 0, out)
        self.assertIn("  spl:other_*.py: 1 ran, 0 skipped", out)
        (self.root / "spl" / "test_spl.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n    def test_b(self):\n        self.fail('marker-from-split')\n")
        rc, out = self.run_runner("--split", "2", "spl")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL spl [part 2 of 2]", out)
        self.assertIn("marker-from-split", out)
        self.assertNotIn("FAIL spl [part 1 of 2]", out)

    def test_a_split_runs_a_modules_prepare_once_before_forking_and_every_part_sees_what_it_made(self):
        (self.root / "prep").mkdir()
        (self.root / "prep" / "test_prep.py").write_text(textwrap.dedent("""\
            import os, unittest
            MADE = []
            def ci_par_prepare():
                open("prepared", "a").write(str(os.getpid()) + "\\n")
                MADE.append(os.getpid())
            class T(unittest.TestCase):
                def check(self, n):
                    self.assertEqual(len(MADE), 1, "the part inherits the one prepare")
                    self.assertNotEqual(MADE[0], os.getpid(), "it ran before the fork, not in this part")
                    open("pid." + n, "w").write(str(os.getpid()))
                def test_a(self): self.check("a")
                def test_b(self): self.check("b")
            """))
        rc, out = self.run_runner("--split", "2", "prep")
        self.assertEqual(rc, 0, out)
        self.assertEqual(len((self.root / "prep" / "prepared").read_text().split()), 1, "one prepare for both parts")
        self.assertNotEqual((self.root / "prep" / "pid.a").read_text(), (self.root / "prep" / "pid.b").read_text())
        (self.root / "prep" / "test_prep.py").write_text(textwrap.dedent("""\
            import unittest
            def ci_par_prepare():
                raise RuntimeError("no compiler here")
            class T(unittest.TestCase):
                def test_a(self): pass
                def test_b(self): pass
            """))
        rc, out = self.run_runner("--split", "2", "prep")
        self.assertEqual(rc, 0, "a prepare that fails leaves each part to make its own: " + out)

    def test_hold_until_holds_one_suite_for_its_done_file_and_fails_it_with_the_log(self):
        log = self.root / "warm.log"
        log.write_text("warm-up said: no disk\n")
        probe = "import os, unittest\nclass T(unittest.TestCase):\n    def test_hold_is_not_seen(self):\n        self.assertNotIn('CI_PAR_HOLD_UNTIL', os.environ)\n"
        for d in ("probe_pool", "probe_each"):   # a suite of the pool and a per-test dir: neither, nor anything they start, may see the variable
            (self.root / d).mkdir(exist_ok=True)
            (self.root / d / "test_probe.py").write_text(probe)
        for code, want_rc in (("0", 0), ("2", 1)):
            done = self.root / f"warm-{code}.rc"
            done.write_text(code + "\n")   # already finished: the suite starts at once (or fails at once)
            env = dict(os.environ, CI_PAR_HOLD_UNTIL=f"good={done}:{log}")
            r = subprocess.run([sys.executable, str(RUNNER), "--per-test", "probe_each", "good", "probe_pool", "many"], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
            self.assertIn("probe_each: 1 ran, 0 skipped", r.stdout, r.stdout)   # both probes ran (and so passed: no FAIL line for them)
            self.assertIn("probe_pool: 1 ran, 0 skipped", r.stdout, r.stdout)
            self.assertNotRegex(r.stdout, r"(?m)^FAIL .*(probe|hold_is_not_seen)")
            self.assertIn("FAIL many", r.stdout)   # an ordinary failing suite is not hidden by the hold
            self.assertEqual("FAIL good" in r.stdout, bool(want_rc), r.stdout)
            if want_rc:
                self.assertIn("warm-up said: no disk", r.stdout)

    def test_failing_suite_exits_one_and_prints_its_output(self):
        rc, out = self.run_runner("many")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL many", out)
        self.assertIn("marker-from-fail", out)

    def test_it_prints_ran_and_skipped_counts_per_suite_and_per_test_dir(self):
        (self.root / "skippy").mkdir()
        (self.root / "skippy" / "test_s.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n"
            "    @unittest.skip('why')\n    def test_b(self):\n        pass\n")
        rc, out = self.run_runner("--per-test", "skippy", "skippy", "good")
        self.assertEqual(rc, 0, out)
        self.assertIn("  skippy: 4 ran, 2 skipped", out)  # 2 ids run alone, then the whole suite: 2 + 2 ran, 1 + 1 skipped
        self.assertIn("  good: 1 ran, 0 skipped", out)

    def test_counts_use_the_last_summary_not_an_echoed_child_run(self):
        mod = load_runner()
        echoed = "Ran 19 tests in 1s\nOK (skipped=3)\n.\n----\nRan 2 tests in 0.1s\n\nOK (skipped=1)\n"
        self.assertEqual(mod.counts(echoed), (2, 1))
        self.assertEqual(mod.counts("no summary"), (0, 0))

    def test_empty_per_test_dir_fails_closed(self):
        rc, out = self.run_runner("--per-test", "empty")
        self.assertEqual(rc, 1, out)
        self.assertIn("could not list tests in empty", out)


    # -- --shards N DIR: one dir's tests in N processes, each id in exactly one
    def marking_dir(self):
        """A dir of 5 tests (two files) that each append their own id to the file named by MARKS, so a test can see which ran, and how often."""
        (self.root / "five").mkdir()
        def module(cls, names):
            tests = "".join(f"    def test_{n}(self):\n        open(os.environ['MARKS'], 'a').write(self.id() + '\\n')\n" for n in names)
            return f"import os, unittest\nclass {cls}(unittest.TestCase):\n{tests}"
        (self.root / "five" / "test_one.py").write_text(module("A", "abc"))
        (self.root / "five" / "test_two.py").write_text(module("B", "de"))
        self.marks = self.root / "marks.txt"
        return ["test_one.A.test_a", "test_one.A.test_b", "test_one.A.test_c", "test_two.B.test_d", "test_two.B.test_e"]

    def run_marking(self, *args):
        env = {**os.environ, "MARKS": str(self.marks)}
        r = subprocess.run([sys.executable, str(RUNNER), *args], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        return r.returncode, r.stdout, sorted(self.marks.read_text().split()) if self.marks.exists() else []

    def test_shards_run_every_test_id_exactly_once_and_sum_the_counts_under_the_dir(self):
        ids = self.marking_dir()
        rc, out, ran = self.run_marking("--shards", "2", "five")
        self.assertEqual(rc, 0, out)
        self.assertEqual(ran, sorted(ids))
        self.assertIn("  five: 5 ran, 0 skipped", out)

    def test_more_shards_than_tests_run_no_test_twice(self):
        ids = self.marking_dir()
        rc, out, ran = self.run_marking("--shards", "9", "five")   # four parts would be empty: an empty part must not discover the whole dir
        self.assertEqual(rc, 0, out)
        self.assertEqual(ran, sorted(ids))

    def test_each_shard_is_started_through_the_pyfork_shim_when_pyfork_is_on(self):
        ids = self.marking_dir()
        shim = self.root / "shim" / "python3"   # a stand-in for scripts/ci-pyfork-client: records each start, then runs real python
        shim.parent.mkdir()
        shim.write_text('#!/bin/sh\necho started >> "$SHIM_LOG"\nexec "%s" "$@"\n' % sys.executable)
        shim.chmod(0o755)
        log = self.root / "shim.log"
        env = {**os.environ, "MARKS": str(self.marks), "CI_PY_FORK_BIN": str(shim), "SHIM_LOG": str(log)}
        r = subprocess.run([sys.executable, str(RUNNER), "--shards", "2", "five"], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(sorted(self.marks.read_text().split()), sorted(ids))
        started = log.read_text().splitlines() if log.exists() else []
        self.assertEqual(started, ["started", "started"], "one start through the shim per shard, and none outside it")

    def test_a_held_id_is_left_out_of_every_shard_and_a_stale_one_fails_closed(self):
        ids = self.marking_dir()
        rc, out, ran = self.run_marking("--shards", "2", "five", "--hold", ids[2])
        self.assertEqual(rc, 0, out)
        self.assertEqual(ran, sorted(ids[:2] + ids[3:]))
        self.assertIn("  five: 4 ran, 0 skipped", out)
        self.marks.unlink()
        rc, out, ran = self.run_marking("--shards", "2", "five", "--hold", "test_one.A.test_gone")
        self.assertEqual(rc, 1, out)
        self.assertIn("does not hold", out)
        self.assertEqual(ran, [], "a stale --hold must stop the run, not run the tests it failed to leave out")

    def test_the_selection_is_printed_with_the_listed_count_the_held_count_and_each_parts_size(self):
        ids = self.marking_dir()
        rc, out, _ = self.run_marking("--shards", "2", "five")
        self.assertIn("five: 5 ids, 0 held, the other 5 dealt round-robin to 2 parts: 3, 2\n", out)
        self.marks.unlink()
        rc, out, _ = self.run_marking("--shards", "2", "five", "--hold", ids[2])
        self.assertIn("five: 5 ids, 1 held, the other 4 dealt round-robin to 2 parts: 2, 2\n", out)

    def test_a_hold_file_holds_every_id_in_it_and_a_stale_one_fails_closed(self):
        ids = self.marking_dir()
        held = self.root / "held.txt"
        held.write_text(f"{ids[0]}\n\n{ids[4]}\n")
        rc, out, ran = self.run_marking("--shards", "2", "five", "--hold-file", str(held))
        self.assertEqual(rc, 0, out)
        self.assertEqual(ran, sorted(ids[1:4]))
        self.assertIn("five: 5 ids, 2 held, the other 3 dealt round-robin to 2 parts: 2, 1\n", out)
        self.marks.unlink()
        held.write_text(f"{ids[0]}\ntest_one.A.test_gone\n")
        rc, out, ran = self.run_marking("--shards", "2", "five", "--hold-file", str(held))
        self.assertEqual((rc, ran), (1, []), out)
        rc, out, _ = self.run_marking("--shards", "2", "five", "--hold-file", str(self.root / "no-such-file"))
        self.assertEqual(rc, 2, out)

    def test_a_failing_test_in_a_shard_exits_one_and_is_named(self):
        rc, out = self.run_runner("--shards", "2", "many")
        self.assertEqual(rc, 1, out)
        self.assertIn("marker-from-fail", out)
        self.assertIn("many [part ", out)

    # -- unit-cpu: each leaf unit's CPU, the coverage of the machine's busy time, and the JSON the run recorder reads
    def test_unit_cpu_table_covers_suites_per_test_ids_and_shard_parts_and_writes_the_json(self):
        self.marking_dir()
        out_json = self.root / "unit-cpu.json"
        env = {**os.environ, "MARKS": str(self.marks), "CI_PAR_UNIT_CPU_JSON": str(out_json)}
        r = subprocess.run([sys.executable, str(RUNNER), "--per-test", "many", "--shards", "2", "five", "good"], cwd=self.root,
                           capture_output=True, text=True, timeout=120, env=env)
        self.assertIn("unit-cpu total:", r.stdout)
        data = json.loads(out_json.read_text())
        names = sorted(u["name"] for u in data["units"])
        self.assertIn("good", names)                                # a suite from the suite pool
        self.assertIn("test_many.T.test_ok", names)                 # a forked per-test id
        self.assertIn("five [part 1 of 2]", names)                  # a kgate-style shard part
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(u["cpu"] >= 0 and u["wall"] >= 0 for u in data["units"]))
        self.assertAlmostEqual(data["sigma_unit_cpu"], sum(u["cpu"] for u in data["units"]), delta=0.05 * len(data["units"]))
        self.assertNotIn("the suite pool", names)   # a wrapper's rusage holds its children's: counting it would count every CPU-s twice
        for line in r.stdout.splitlines():   # ci-main-status and counts() read lines that start so
            if "unit-cpu" in line:
                self.assertFalse(line.startswith(("FAIL ", "Ran ")), line)

    def test_a_busy_suite_and_a_busy_forked_id_each_report_their_own_cpu(self):
        (self.root / "burn").mkdir()
        (self.root / "burn" / "test_burn.py").write_text(textwrap.dedent("""\
            import time, unittest
            class T(unittest.TestCase):
                def test_burn(self):
                    s = time.process_time()
                    while time.process_time() - s < 0.3:
                        pass
            """))
        out_json = self.root / "burn.json"
        env = {**os.environ, "CI_PAR_UNIT_CPU_JSON": str(out_json)}
        subprocess.run([sys.executable, str(RUNNER), "--per-test", "burn", "burn", "good"], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        units = {u["name"]: u for u in json.loads(out_json.read_text())["units"]}
        self.assertGreaterEqual(units["burn"]["cpu"], 0.25, "the suite pool's own wait4 rusage")
        self.assertGreaterEqual(units["test_burn.T.test_burn"]["cpu"], 0.25, "the fork runner's own wait4 rusage")
        self.assertLess(units["good"]["cpu"], 0.25)

    def test_unit_cpu_report_is_unknown_not_zero_when_the_machine_counter_cannot_be_read(self):
        mod = load_runner()
        text, rec = mod.unit_cpu_report([("a", "a", 2.0, 1.0), ("b", "b", 1.0, 3.0)], None, 4, 2.0)
        self.assertIsNone(rec["coverage"])
        self.assertIsNone(rec["utilisation"])
        self.assertEqual(rec["sigma_unit_cpu"], 4.0)
        self.assertIn("machine busy unknown", text)
        self.assertLess(text.index("  b\n"), text.index("  a\n"))   # by CPU, largest first
        text, rec = mod.unit_cpu_report([("a", "a", 2.0, 4.0)], 8.0, 4, 2.0)
        self.assertEqual(rec["coverage"], 0.5)
        self.assertEqual(rec["utilisation"], 1.0)

    def test_busy_cpu_falls_back_to_proc_stat_and_returns_none_when_nothing_reads(self):
        mod = load_runner()
        with tempfile.TemporaryDirectory() as d:
            stat = Path(d, "stat")
            stat.write_text("cpu  100 0 50 800 20 5 5 10 0 0\ncpu0 1 2 3\n")   # busy = 100+0+50+5+5+10 = 170 jiffies
            got = mod.busy_cpu_seconds(cgroup=d, own=str(Path(d, "no-cgroup")), stat=str(stat))
            self.assertAlmostEqual(got, 170 / os.sysconf("SC_CLK_TCK"))
            self.assertIsNone(mod.busy_cpu_seconds(cgroup=d, own=str(Path(d, "no-cgroup")), stat=str(Path(d, "missing"))))

    def test_run_returns_the_cpu_of_its_own_job(self):
        mod = load_runner()
        rc, out, secs, cpu = mod.run([sys.executable, "-c", "t = __import__('time').process_time\ns = t()\nwhile t() - s < 0.2: pass\nprint('x')"], os.getcwd())
        self.assertEqual((rc, out.strip()), (0, "x"))
        self.assertGreaterEqual(cpu, 0.15)
        rc, out, secs, cpu = mod.run([sys.executable, "-c", "import sys; sys.exit(3)"], os.getcwd())
        self.assertEqual(rc, 3)

    def test_hold_without_shards_and_a_bad_count_are_refused(self):
        for args in (["--hold", "x", "good"], ["--shards", "0", "good"], ["--shards", "two", "good"]):
            with self.subTest(args=args):
                rc, out = self.run_runner(*args)
                self.assertEqual(rc, 2, out)



def load_runner():
    spec = importlib.util.spec_from_file_location("ci_par", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class AvailableCpusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cg = self.tmp.name
        env = mock.patch.dict(os.environ)  # hermetic: kgate's fallback command sets CI_PAR_JOBS
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CI_PAR_JOBS", None)
        self.mod = load_runner()
        self.base = min(self.mod.os.cpu_count() or 1, len(os.sched_getaffinity(0)))

    def tearDown(self):
        self.tmp.cleanup()

    def cpu_max(self, text):
        Path(self.cg, "cpu.max").write_text(text)

    def test_a_cgroup_v2_quota_below_the_cpu_count_caps_the_pool(self):
        self.cpu_max("100000 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg), 1)

    def test_a_fractional_quota_rounds_up(self):
        self.cpu_max("150000 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg), min(2, self.base))

    def test_a_quota_above_the_cpu_count_does_not_raise_it(self):
        self.cpu_max("%d 100000\n" % (self.base * 100000 * 4))
        self.assertEqual(self.mod.available_cpus(self.cg), self.base)

    def test_max_means_no_cap(self):
        self.cpu_max("max 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg), self.base)

    def test_cgroup_v1_quota(self):
        (Path(self.cg) / "cpu").mkdir()
        (Path(self.cg) / "cpu/cpu.cfs_quota_us").write_text("100000\n")
        (Path(self.cg) / "cpu/cpu.cfs_period_us").write_text("100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg), 1)

    def test_no_cgroup_files_falls_back_to_the_cpu_count(self):
        self.assertEqual(self.mod.available_cpus(self.cg), self.base)

    def test_ci_par_jobs_wins_over_the_computed_cap(self):
        self.cpu_max("100000 100000\n")
        with mock.patch.dict(os.environ, {"CI_PAR_JOBS": "7"}):
            self.assertEqual(self.mod.available_cpus(self.cg), 7)

    def test_a_bad_ci_par_jobs_is_ignored(self):
        self.cpu_max("100000 100000\n")
        for bad in ("0", "-2", "x", ""):
            with mock.patch.dict(os.environ, {"CI_PAR_JOBS": bad}):
                self.assertEqual(self.mod.available_cpus(self.cg), 1, bad)

    def test_the_pool_uses_it(self):
        self.assertEqual(self.mod.SUITE_PROCESSES, self.mod.available_cpus())

if __name__ == "__main__":
    unittest.main()
