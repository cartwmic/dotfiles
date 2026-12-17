"""scripts/ci-par.py: passing suites exit 0; a failing suite or per-test id exits 1 and prints its output; empty dirs fail."""
import importlib.util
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

    def test_hold_without_shards_and_a_bad_count_are_refused(self):
        for args in (["--hold", "x", "good"], ["--shards", "0", "good"], ["--shards", "two", "good"]):
            with self.subTest(args=args):
                rc, out = self.run_runner(*args)
                self.assertEqual(rc, 2, out)

    def test_all_task_timings_are_printed_beyond_slowest_three_and_existing_summaries_stay(self):
        names = ["s1", "s2", "s3", "s4", "s5"]
        for name in names:
            (self.root / name).mkdir()
            (self.root / name / f"test_{name}.py").write_text(PASS)
        rc, out = self.run_runner(*names)
        self.assertEqual(rc, 0, out)
        self.assertIn("suite counts (ran, skipped):", out)
        self.assertIn("ci-par: 5 suites", out)
        self.assertIn("wall ", out)
        self.assertIn("serial sum ", out)
        self.assertIn("0 failed", out)
        slowest_line = next((line for line in out.splitlines() if line.startswith("slowest: ")), "")
        self.assertTrue(slowest_line, out)
        self.assertEqual(len(slowest_line[len("slowest: "):].split(", ")), 3, slowest_line)
        lines = out.splitlines()
        idx = next((i for i, line in enumerate(lines) if line.startswith("task timings (")), None)
        self.assertIsNotNone(idx, out)
        header = lines[idx]
        self.assertIn("summed overlapping task seconds", header)
        self.assertIn("vs elapsed", header)
        self.assertIn("diff ", header)
        block = lines[idx + 1:idx + 1 + len(names)]
        self.assertEqual(len(block), len(names), out)
        for name in names:
            self.assertTrue(any(line.startswith(f"  {name}: ") and line.endswith("s") for line in block), (name, block))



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


class FormatTaskTimingsTest(unittest.TestCase):
    def test_format_task_timings_orders_every_task_and_shows_sum_vs_elapsed(self):
        mod = load_runner()
        results = [
            ("alpha", 0, "", 1.2, "alpha"),
            ("beta", 0, "", 4.5, "beta"),
            ("delta", 0, "", 2.0, "delta"),
            ("charlie", 0, "", 2.0, "charlie"),
            ("echo", 0, "", 0.4, "echo"),
        ]
        lines = mod.format_task_timings(results, 5.0)
        self.assertEqual(lines, [
            "task timings (slowest first; summed overlapping task seconds 10.1s vs elapsed 5.0s, diff +5.1s):",
            "  beta: 4.5s",
            "  charlie: 2.0s",
            "  delta: 2.0s",
            "  alpha: 1.2s",
            "  echo: 0.4s",
        ])
        self.assertEqual(mod.format_task_timings([], 1.5), [
            "task timings (slowest first; summed overlapping task seconds 0.0s vs elapsed 1.5s, diff -1.5s):",
        ])

if __name__ == "__main__":
    unittest.main()
