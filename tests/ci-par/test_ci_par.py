"""scripts/ci-par.py: passing suites exit 0; a failing suite or per-test id exits 1 and prints its output; empty dirs fail."""
import hashlib
import http.server
import importlib.util
import io
import json
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "scripts" / "ci-par.py"
CI_LINUX = REPO / "scripts" / "ci-linux.sh"
CI_LINUX_MAIN_MARKER = "# --- ci-linux main ---"
SH = shutil.which("dash") or "/bin/sh"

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


def _sample_pool_inputs():
    """Consistent in-memory workflow and 3-leg pool evidence dicts for pure _reconcile_pool tests."""
    mod = load_runner()
    ordinary = ["tests/a", "tests/b", "tests/c", "tests/d", *mod.POOL_LEG_3_SUITES]
    manifest = {
        "ordinary": ordinary,
        "per_test": ["tests/pt"],
        "split": [[2, "tests/sp"]],
        "shards": [2, "tests/kg"],
    }
    workflow_evs = {
        1: {"shard": 1, "of": 2, "leg_start_mono": 100.0, "first_mono": 110.0, "last_mono": 150.0, "failed": False},
        2: {"shard": 2, "of": 2, "leg_start_mono": 200.0, "first_mono": 212.0, "last_mono": 260.0, "failed": False},
    }
    leg3_results = [
        {
            "suite": s, "rc": 0, "ran": 2, "skipped": 0, "seconds": 1.0,
            "start_mono": 311.0 + i, "end_mono": 312.0 + i, "cpu": 0.5,
        }
        for i, s in enumerate(mod.POOL_LEG_3_SUITES)
    ]
    pevs = {
        1: {
            "shard": 1, "of": 3, "run_id": "42", "run_attempt": "1", "sha": "abc123", "slots": 4,
            "manifest": manifest,
            "assigned_ordinary": ["tests/a", "tests/c"],
            "launch_order": mod.pool_launch_order(1, ["tests/a", "tests/c"]),
            "assigned_special": [
                {"kind": "per_test", "group": "tests/pt", "expected_ran": 2, "parts": ["test_pt.T.test_1", "test_pt.T.test_2"]},
                {"kind": "split", "group": "tests/sp", "expected_ran": 3, "parts": ["tests/sp [part 1 of 2]", "tests/sp [part 2 of 2]"]},
                {"kind": "shards", "group": "tests/kg", "expected_ran": 5, "parts": ["tests/kg [part 1 of 2]", "tests/kg [part 2 of 2]"]},
            ],
            "ordinary_results": [
                {"suite": "tests/a", "rc": 0, "ran": 10, "skipped": 1, "seconds": 3.0, "start_mono": 153.0, "end_mono": 156.0, "cpu": 2.5},
                {"suite": "tests/c", "rc": 0, "ran": 5, "skipped": 0, "seconds": 2.0, "start_mono": 157.0, "end_mono": 159.0, "cpu": 1.5},
            ],
            "special_results": [
                {"kind": "per_test", "group": "tests/pt", "name": "test_pt.T.test_1", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.5},
                {"kind": "per_test", "group": "tests/pt", "name": "test_pt.T.test_2", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.5},
                {"kind": "split", "group": "tests/sp", "name": "tests/sp [part 1 of 2]", "rc": 0, "ran": 2, "skipped": 0, "seconds": 1.0},
                {"kind": "split", "group": "tests/sp", "name": "tests/sp [part 2 of 2]", "rc": 0, "ran": 1, "skipped": 0, "seconds": 1.0},
                {"kind": "shards", "group": "tests/kg", "name": "tests/kg [part 1 of 2]", "rc": 0, "ran": 3, "skipped": 0, "seconds": 2.0},
                {"kind": "shards", "group": "tests/kg", "name": "tests/kg [part 2 of 2]", "rc": 0, "ran": 2, "skipped": 1, "seconds": 2.0},
            ],
            "leg_start_mono": 100.0, "pool_start_mono": 152.0, "pool_end_mono": 182.0,
            "pool_seconds": 30.0, "leg_seconds": 82.0, "failed_items": [], "failed": False,
        },
        2: {
            "shard": 2, "of": 3, "run_id": "42", "run_attempt": "1", "sha": "abc123", "slots": 4,
            "manifest": json.loads(json.dumps(manifest)),
            "assigned_ordinary": ["tests/b", "tests/d"],
            "launch_order": mod.pool_launch_order(2, ["tests/b", "tests/d"]),
            "assigned_special": [],
            "ordinary_results": [
                {"suite": "tests/b", "rc": 0, "ran": 8, "skipped": 2, "seconds": 4.0, "start_mono": 262.0, "end_mono": 266.0, "cpu": 3.2},
                {"suite": "tests/d", "rc": 0, "ran": 6, "skipped": 0, "seconds": 3.0, "start_mono": 267.0, "end_mono": 270.0, "cpu": 2.1},
            ],
            "special_results": [],
            "leg_start_mono": 200.0, "pool_start_mono": 261.0, "pool_end_mono": 301.0,
            "pool_seconds": 40.0, "leg_seconds": 101.0, "failed_items": [], "failed": False,
        },
        3: {
            "shard": 3, "of": 3, "run_id": "42", "run_attempt": "1", "sha": "abc123", "slots": 4,
            "manifest": json.loads(json.dumps(manifest)),
            "assigned_ordinary": list(mod.POOL_LEG_3_SUITES),
            "launch_order": mod.pool_launch_order(3, list(mod.POOL_LEG_3_SUITES)),
            "assigned_special": [],
            "ordinary_results": leg3_results,
            "special_results": [],
            "leg_start_mono": 300.0, "pool_start_mono": 310.0, "pool_end_mono": 335.0,
            "pool_seconds": 25.0, "leg_seconds": 35.0, "failed_items": [], "failed": False,
        },
    }
    return {"TESTS_RESULT": "success", "TESTS_POOL_3_RESULT": "success"}, pevs, workflow_evs


class SplitOrdinarySpecsAndHelpersTest(unittest.TestCase):
    def test_split_ordinary_specs_preserves_alternating_parity_and_moves_leg3_suites(self):
        mod = load_runner()
        cases = [
            (["a", "l1", "b", "c", "l2", "d"], ("l1", "l2"), ["a", "b"], ["c", "d"], ["l1", "l2"]),
            (["l1", "a", "b", "l2", "c"], ("l2", "l1"), ["b", "c"], ["a"], ["l1", "l2"]),
            (["l1", "l2"], ("l1", "l2"), [], [], ["l1", "l2"]),
        ]
        for specs, leg3_suites, want1, want2, want3 in cases:
            with self.subTest(specs=specs):
                l1, l2, l3 = mod.split_ordinary_specs(specs, leg3_suites=leg3_suites)
                self.assertEqual((l1, l2, l3), (want1, want2, want3))
                self.assertEqual(set(l1) & set(l2), set())
                self.assertEqual(set(l1) & set(l3), set())
                self.assertEqual(set(l2) & set(l3), set())
                self.assertEqual(sorted(l1 + l2 + l3), sorted(specs))

    def _real_ci_linux_ordinary(self, mod):
        repo = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location("runlist", repo / "dot_local" / "share" / "test-ledger" / "runlist.py")
        runlist = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runlist)
        text = (repo / "scripts" / "ci-linux.sh").read_text(encoding="utf-8")
        # Extract the exact positional ordinary suites passed to python3 scripts/ci-par.py (excluding SHARD_DIR and flagged special suites).
        block = re.search(r"python3 scripts/ci-par\.py(.*?)\|\| status=1", runlist.uncommented(text).replace("\\\n", " "), re.S).group(1)
        words = [w.strip("'\"") for w in block.split()]
        ordinary, i = [], 0
        while i < len(words):
            w = words[i]
            if w in ("--split", "--shards"):
                i += 3
            elif w in ("--per-test", "--hold", "--hold-file"):
                i += 2
            elif w != mod.SHARD_DIR:
                ordinary.append(w)
                i += 1
            else:
                i += 1
        return ordinary

    def test_split_ordinary_specs_on_real_ci_linux_manifest(self):
        mod = load_runner()
        ordinary = self._real_ci_linux_ordinary(mod)
        l1, l2, l3 = mod.split_ordinary_specs(ordinary)
        self.assertEqual((len(ordinary), len(l1), len(l2), len(l3)), (148, 71, 70, 7))
        self.assertEqual(set(l3), set(mod.POOL_LEG_3_SUITES))
        self.assertIn("tests/shx", l3)
        self.assertNotIn("tests/shx", l1)
        self.assertNotIn("tests/shx", l2)
        leg3_set = set(mod.POOL_LEG_3_SUITES)
        self.assertEqual(l1, [s for s in ordinary[0::2] if s not in leg3_set])
        self.assertEqual(l2, [s for s in ordinary[1::2] if s not in leg3_set])

    def test_slice10_moved_suites_ownership_order_and_fault_rejection_pure(self):
        mod = load_runner()
        ordinary = self._real_ci_linux_ordinary(mod)
        l1, l2, l3 = mod.split_ordinary_specs(ordinary)
        expected_moved = ("tests/release-skills", "tests/run-and-wake")
        expected_l3 = [
            "tests/agent-desktop",
            "tests/seat-policy",
            "tests/seat-guard",
            "tests/seat-models",
            "tests/ci-par",
            "tests/shx",
            "tests/running-a-design-trial",
        ]
        expected_tools = ("tests/agent-desktop", "tests/shx")
        expected_early = ("tests/ci-par", "tests/running-a-design-trial")
        expected_l3_launch = [
            "tests/ci-par",
            "tests/running-a-design-trial",
            "tests/agent-desktop",
            "tests/seat-policy",
            "tests/seat-guard",
            "tests/seat-models",
            "tests/shx",
        ]
        for suite in expected_moved:
            self.assertEqual(ordinary.index(suite) % 2, 1, f"{suite} must sit at an odd manifest index")
            self.assertIn(suite, l2)
            self.assertNotIn(suite, l1)
            self.assertNotIn(suite, l3)
        self.assertEqual(l3, expected_l3)
        self.assertEqual(mod.POOL_LEG_3_TOOL_SUITES, expected_tools)
        for tool_suite in expected_tools:
            self.assertIn(tool_suite, l3)
            self.assertNotIn(tool_suite, l1)
            self.assertNotIn(tool_suite, l2)
        self.assertEqual(mod.POOL_LEG_3_EARLY_LAUNCH, expected_early)
        self.assertEqual(mod.pool_launch_order(3, l3), expected_l3_launch)
        self.assertEqual(mod.pool_launch_order(1, l1), l1)
        self.assertEqual(mod.pool_launch_order(2, l2), l2)
        self.assertEqual(set(l1) & set(l2), set())
        self.assertEqual(set(l1) & set(l3), set())
        self.assertEqual(set(l2) & set(l3), set())
        self.assertEqual(len(l1) + len(l2) + len(l3), len(ordinary))
        self.assertEqual(set(l1) | set(l2) | set(l3), set(ordinary))

        for dup in expected_moved:
            with self.subTest(duplicate_manifest=dup):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs([*ordinary, dup])
        for missing_l3 in expected_l3:
            with self.subTest(missing_from_manifest=missing_l3):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs([s for s in ordinary if s != missing_l3])
        for tool_suite in expected_tools:
            with self.subTest(misplaced_tool_owner=tool_suite):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs(ordinary, leg3_suites=[s for s in expected_l3 if s != tool_suite])

        def moved_pool_inputs():
            env, pevs, workflow_evs = _sample_pool_inputs()
            moved_ordinary = ["tests/a", "tests/release-skills", "tests/c", "tests/run-and-wake", *expected_l3]
            for leg in pevs.values():
                leg["manifest"]["ordinary"] = list(moved_ordinary)
            pevs[2]["assigned_ordinary"] = list(expected_moved)
            pevs[2]["launch_order"] = list(expected_moved)
            pevs[2]["ordinary_results"] = [
                {"suite": "tests/release-skills", "rc": 0, "ran": 8, "skipped": 0, "seconds": 4.0, "start_mono": 262.0, "end_mono": 266.0, "cpu": 3.2},
                {"suite": "tests/run-and-wake", "rc": 0, "ran": 6, "skipped": 0, "seconds": 3.0, "start_mono": 267.0, "end_mono": 270.0, "cpu": 2.1},
            ]
            pevs[3]["assigned_ordinary"] = list(expected_l3)
            pevs[3]["launch_order"] = list(expected_l3_launch)
            return env, pevs, workflow_evs

        env_ok, pevs_ok, wf_ok = moved_pool_inputs()
        summary = mod._reconcile_pool(env_ok, [], pevs_ok, wf_ok, "42", "1", "abc123")
        self.assertIn("pool 53 ran, 2 skipped", summary)

        def assert_reconcile_rejects(label, mutator):
            with self.subTest(reconcile_fault=label):
                env, pevs, workflow_evs = moved_pool_inputs()
                mutator(pevs)
                with self.assertRaises(mod.ShardFail):
                    mod._reconcile_pool(env, [], pevs, workflow_evs, "42", "1", "abc123")

        for idx, suite in enumerate(expected_moved):
            assert_reconcile_rejects(
                f"duplicate {suite} on leg 1",
                lambda p, s=suite: p[1]["ordinary_results"].append(
                    {"suite": s, "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 153.0, "end_mono": 153.1, "cpu": 0.1}
                ),
            )
            assert_reconcile_rejects(
                f"duplicate {suite} on leg 3",
                lambda p, s=suite: p[3]["ordinary_results"].append(
                    {"suite": s, "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 311.0, "end_mono": 311.1, "cpu": 0.1}
                ),
            )
            assert_reconcile_rejects(
                f"duplicate {suite} within leg 2",
                lambda p, i=idx: p[2]["ordinary_results"].append(dict(p[2]["ordinary_results"][i])),
            )
            assert_reconcile_rejects(
                f"omitted {suite} on leg 2",
                lambda p, i=idx: p[2]["ordinary_results"].pop(i),
            )
        for tool_suite in expected_tools:
            assert_reconcile_rejects(
                f"misplaced {tool_suite} on leg 1",
                lambda p, s=tool_suite: p[1]["ordinary_results"].append(
                    {"suite": s, "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 153.0, "end_mono": 153.1, "cpu": 0.1}
                ),
            )
            assert_reconcile_rejects(
                f"misplaced {tool_suite} on leg 2",
                lambda p, s=tool_suite: p[2]["ordinary_results"].append(
                    {"suite": s, "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 262.0, "end_mono": 262.1, "cpu": 0.1}
                ),
            )

    def test_pool_launch_order_and_misplaced_tool_owners_pure(self):
        mod = load_runner()
        leg3_assigned = [
            "tests/agent-desktop", "tests/release-skills", "tests/run-and-wake",
            "tests/ci-par", "tests/seat-policy", "tests/seat-guard",
            "tests/seat-models", "tests/shx", "tests/running-a-design-trial",
        ]
        self.assertEqual(mod.pool_launch_order(1, leg3_assigned), leg3_assigned)
        self.assertEqual(mod.pool_launch_order(2, leg3_assigned), leg3_assigned)
        launched = mod.pool_launch_order(3, leg3_assigned)
        self.assertEqual(launched[:2], ["tests/ci-par", "tests/running-a-design-trial"])
        self.assertIn("tests/ci-par", launched[:4])
        self.assertIn("tests/running-a-design-trial", launched[:4])
        self.assertEqual(
            launched[2:],
            [s for s in leg3_assigned if s not in ("tests/ci-par", "tests/running-a-design-trial")],
        )
        for tool_suite in mod.POOL_LEG_3_TOOL_SUITES:
            with self.subTest(tool_suite=tool_suite):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs([tool_suite, "tests/other"], leg3_suites=("tests/other",))

    def test_final_solo_time_pure(self):
        mod = load_runner()
        self.assertEqual(mod._final_solo_time([]), (0.0, None))
        self.assertEqual(
            mod._final_solo_time([{"suite": "tests/a", "start_mono": 10.0, "end_mono": 14.5}]),
            (4.5, "tests/a"),
        )
        self.assertEqual(
            mod._final_solo_time([
                {"suite": "tests/a", "start_mono": 10.0, "end_mono": 14.0},
                {"suite": "tests/b", "start_mono": 12.0, "end_mono": 18.0},
            ]),
            (4.0, "tests/b"),
        )
        self.assertEqual(
            mod._final_solo_time([
                {"suite": "tests/a", "start_mono": 10.0, "end_mono": 12.0},
                {"suite": "tests/b", "start_mono": 15.0, "end_mono": 18.0},
            ]),
            (3.0, "tests/b"),
        )
        solo, _ = mod._final_solo_time([
            {"suite": "tests/a", "start_mono": 10.0, "end_mono": 18.0},
            {"suite": "tests/b", "start_mono": 12.0, "end_mono": 18.0},
        ])
        self.assertEqual(solo, 0.0)

    def test_split_ordinary_specs_rejects_empty_malformed_duplicates_and_missing_leg3(self):
        mod = load_runner()
        for bad in ([], "abc", [""], ["a", 1], ["a", "b", "a"]):
            with self.subTest(bad=bad):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs(bad, leg3_suites=("a",))
        for bad_leg3 in ([], "", ("missing",), ("a", "a"), (1,)):
            with self.subTest(bad_leg3=bad_leg3):
                with self.assertRaises(mod.ShardFail):
                    mod.split_ordinary_specs(["a", "b"], leg3_suites=bad_leg3)
        with self.assertRaises(mod.ShardFail):
            mod.split_ordinary_specs(["a", "b"])  # default POOL_LEG_3_SUITES missing from ["a", "b"]

    def test_pool_manifest_and_ordinary_failures_pure(self):
        mod = load_runner()
        m = mod._pool_manifest(["tests/a", "tests/b"], ["tests/pt"], [["2", "tests/sp"]], ["2", "tests/kg"])
        self.assertEqual(m, {
            "ordinary": ["tests/a", "tests/b"],
            "per_test": ["tests/pt"],
            "split": [[2, "tests/sp"]],
            "shards": [2, "tests/kg"],
        })
        self.assertEqual(mod._pool_ordinary_failures(["tests/a"], [{"suite": "tests/a", "rc": 0, "ran": 3, "seconds": 1.0}]), [])
        bad = mod._pool_ordinary_failures(
            ["tests/a", "tests/b"],
            [
                {"suite": "tests/a", "rc": 0, "ran": 0, "seconds": 0.1},
                {"suite": "tests/a", "rc": 0, "ran": 1, "seconds": 0.1},
                {"suite": "tests/extra", "rc": 0, "ran": 1, "seconds": 0.1},
            ],
        )
        msgs = {}
        for suite, _, msg in bad:
            msgs.setdefault(suite, []).append(msg)
        self.assertTrue(any("ran 0 tests" in m for m in msgs["tests/a"]), msgs["tests/a"])
        self.assertTrue(any("ran 2 times, expected once" in m for m in msgs["tests/a"]), msgs["tests/a"])
        self.assertTrue(any("ran 0 times, expected once" in m for m in msgs["tests/b"]), msgs["tests/b"])
        self.assertTrue(any("unexpected" in m for m in msgs["tests/extra"]), msgs["tests/extra"])


class ReconcilePoolPureTest(unittest.TestCase):
    def test_reconcile_pool_passes_and_logs_assignments_outcomes_and_timings(self):
        mod = load_runner()
        env, pevs, workflow_evs = _sample_pool_inputs()
        report = []
        summary = mod._reconcile_pool(env, report, pevs, workflow_evs, "42", "1", "abc123")
        self.assertIn("pool 53 ran, 4 skipped", summary)
        joined = "\n".join(report)
        self.assertIn("pool manifest: 11 ordinary specs (leg 1: 2, leg 2: 2, leg 3: 7), 3 special groups (6 parts on leg 1)", joined)
        self.assertIn("pool leg 1: slots 4, assigned 2 ordinary + 3 special groups, ran 25 (ok 23, skipped 2), setup 10.000s, workflow 40.000s, wait 2.000s, pool 30.000s, leg 82.000s, pool_start 152.000, pool_end 182.000, ordinary_cpu 4.000s, final_solo 2.000s (tests/c)", joined)
        self.assertIn("pool leg 2: slots 4, assigned 2 ordinary + 0 special groups, ran 14 (ok 12, skipped 2), setup 12.000s, workflow 48.000s, wait 1.000s, pool 40.000s, leg 101.000s, pool_start 261.000, pool_end 301.000, ordinary_cpu 5.300s, final_solo 3.000s (tests/d)", joined)
        self.assertIn("pool leg 3: slots 4, assigned 7 ordinary + 0 special groups, ran 14 (ok 14, skipped 0), setup 10.000s, workflow 0.000s, wait 0.000s, pool 25.000s, leg 35.000s, pool_start 310.000, pool_end 335.000, ordinary_cpu 3.500s, final_solo 1.000s (tests/shx)", joined)
        self.assertIn("pool leg 1 ordinary specs: tests/a, tests/c", joined)
        self.assertIn("pool leg 2 ordinary specs: tests/b, tests/d", joined)
        self.assertIn(f"pool leg 3 launch order: {', '.join(mod.pool_launch_order(3, list(mod.POOL_LEG_3_SUITES)))}", joined)
        self.assertIn("pool leg 3 suite tests/seat-models: ran 2, skipped 0, seconds 1.000s, cpu 0.500s, start 311.000, end 312.000", joined)
        self.assertIn("slower pool leg 2 (40.000s), slower full leg 2 (101.000s)", joined)

    def test_parse_utc_and_format_job_timings(self):
        mod = load_runner()
        self.assertIsNone(mod._parse_utc(None))
        self.assertIsNone(mod._parse_utc("not-a-timestamp"))
        self.assertIsNone(mod._parse_utc("2026-13-01T00:00:00Z"))
        self.assertIsInstance(mod._parse_utc("2026-12-17T08:00:00Z"), int)
        with tempfile.TemporaryDirectory() as td:
            jobs_file = Path(td) / "jobs.jsonl"
            jobs_file.write_text("\n".join([
                json.dumps({"name": "tests", "run_attempt": 1, "created_at": "2026-12-17T08:00:00Z", "started_at": "2026-12-17T08:00:05Z", "completed_at": "2026-12-17T08:01:10Z"}),
                json.dumps({"name": "tests-pool-3", "run_attempt": 1, "created_at": "2026-12-17T08:00:00Z", "started_at": "2026-12-17T08:00:10Z", "completed_at": "2026-12-17T08:01:10Z"}),
                json.dumps({"name": "ci-time-budget", "run_attempt": 1, "created_at": "2026-12-17T08:01:10Z", "started_at": "2026-12-17T08:01:12Z", "completed_at": None}),
                json.dumps({"name": "old-attempt", "run_attempt": 2, "created_at": "2026-12-17T08:00:00Z", "started_at": "2026-12-17T08:00:01Z", "completed_at": "2026-12-17T08:00:11Z"}),
            ]) + "\n", encoding="utf-8")
            lines = mod._format_job_timings({"CI_JOBS_FILE": str(jobs_file)}, "1")
            joined = "\n".join(lines)
            self.assertIn("actions job tests: queue 5s, job 65s, runner 1.08m (rounded up 2m)", joined)
            self.assertIn("actions job tests-pool-3: queue 10s, job 60s, runner 1.00m (rounded up 1m)", joined)
            self.assertIn("actions job ci-time-budget: queue 2s, job in-progress", joined)
            self.assertNotIn("old-attempt", joined)
            self.assertNotIn("billed", joined)
            self.assertIn("actions snapshot (3 jobs): queue 17s, job 125s, runner 2.08m (rounded per job 3m)", joined)
            self.assertEqual(mod._format_job_timings({"CI_JOBS_FILE": str(jobs_file)}, "9"), ["actions jobs: none for this attempt"])
            self.assertEqual(mod._format_job_timings({"CI_JOBS_FILE": str(Path(td) / "missing.jsonl")}, "1"), ["actions jobs: missing or unreadable"])

    def test_reconcile_pool_fails_closed_on_seeded_faults(self):
        mod = load_runner()

        def mutate(fn):
            env, pevs, workflow_evs = _sample_pool_inputs()
            fn(env, pevs, workflow_evs)
            with self.assertRaises(mod.ShardFail):
                mod._reconcile_pool(env, [], pevs, workflow_evs, "42", "1", "abc123")

        faults = [
            ("tests failed", lambda e, p, w: e.__setitem__("TESTS_RESULT", "failure")),
            ("tests-pool-3 failed", lambda e, p, w: e.__setitem__("TESTS_POOL_3_RESULT", "failure")),
            ("tests-pool-3 skipped", lambda e, p, w: e.__setitem__("TESTS_POOL_3_RESULT", "skipped")),
            ("missing leg 2 pool", lambda e, p, w: p.pop(2)),
            ("missing leg 3 pool", lambda e, p, w: p.pop(3)),
            ("missing leg 2 workflow", lambda e, p, w: w.pop(2)),
            ("wrong shard id", lambda e, p, w: p[2].__setitem__("shard", 1)),
            ("wrong of=2", lambda e, p, w: p[3].__setitem__("of", 2)),
            ("wrong sha", lambda e, p, w: p[3].__setitem__("sha", "other")),
            ("failed leg 2", lambda e, p, w: p[2].__setitem__("failed", True)),
            ("failed leg 3", lambda e, p, w: p[3].__setitem__("failed", True)),
            ("bad slots", lambda e, p, w: p[1].__setitem__("slots", 0)),
            ("missing leg_start_mono", lambda e, p, w: p[2].__setitem__("leg_start_mono", None)),
            ("non-finite pool_start_mono", lambda e, p, w: p[2].__setitem__("pool_start_mono", float("nan"))),
            ("leg 3 reversed timestamps", lambda e, p, w: p[3].__setitem__("leg_start_mono", 315.0)),
            ("leg_start mismatch vs workflow", lambda e, p, w: p[2].__setitem__("leg_start_mono", 201.0)),
            ("pool overlaps workflow", lambda e, p, w: p[2].__setitem__("pool_start_mono", 259.0)),
            ("inconsistent pool_seconds", lambda e, p, w: p[1].__setitem__("pool_seconds", 29.0)),
            ("inconsistent leg_seconds", lambda e, p, w: p[1].__setitem__("leg_seconds", 80.0)),
            ("manifest mismatch", lambda e, p, w: p[3]["manifest"]["ordinary"].append("tests/z")),
            ("invalid part name", lambda e, p, w: p[1]["assigned_special"][0]["parts"].append([])),
            ("wrong parity assigned", lambda e, p, w: p[1].__setitem__("assigned_ordinary", ["tests/a", "tests/b"])),
            ("missing launch_order leg 3", lambda e, p, w: p[3].pop("launch_order")),
            ("wrong launch_order leg 3", lambda e, p, w: p[3].__setitem__("launch_order", list(mod.POOL_LEG_3_SUITES))),
            ("misplaced shx on leg 1", lambda e, p, w: p[1]["ordinary_results"].append({"suite": "tests/shx", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 153.0, "end_mono": 153.1, "cpu": 0.1})),
            ("misplaced agent-desktop on leg 2", lambda e, p, w: p[2]["ordinary_results"].append({"suite": "tests/agent-desktop", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 262.0, "end_mono": 262.1, "cpu": 0.1})),
            ("omitted ordinary result", lambda e, p, w: p[3]["ordinary_results"].pop()),
            ("duplicate ordinary result", lambda e, p, w: p[1]["ordinary_results"].append(dict(p[1]["ordinary_results"][0]))),
            ("unexpected ordinary result", lambda e, p, w: p[3]["ordinary_results"].append({"suite": "tests/z", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": 320.0, "end_mono": 320.1, "cpu": 0.1})),
            ("failed ordinary suite", lambda e, p, w: p[3]["ordinary_results"][0].__setitem__("rc", 1)),
            ("zero ran ordinary suite", lambda e, p, w: p[2]["ordinary_results"][0].__setitem__("ran", 0)),
            ("missing suite start_mono", lambda e, p, w: p[3]["ordinary_results"][0].pop("start_mono")),
            ("negative suite cpu", lambda e, p, w: p[1]["ordinary_results"][0].__setitem__("cpu", -0.1)),
            ("suite outside pool window", lambda e, p, w: p[3]["ordinary_results"][0].__setitem__("start_mono", 309.0)),
            ("suite seconds mismatch", lambda e, p, w: p[2]["ordinary_results"][0].__setitem__("seconds", 9.0)),
            ("special assigned on leg 2", lambda e, p, w: p[2]["assigned_special"].append({"kind": "split", "group": "x", "expected_ran": 1, "parts": ["x"]})),
            ("special ran on leg 2", lambda e, p, w: p[2]["special_results"].append({"kind": "split", "group": "x", "name": "x", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1})),
            ("special assigned on leg 3", lambda e, p, w: p[3]["assigned_special"].append({"kind": "split", "group": "x", "expected_ran": 1, "parts": ["x"]})),
            ("special ran on leg 3", lambda e, p, w: p[3]["special_results"].append({"kind": "split", "group": "x", "name": "x", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1})),
            ("omitted special part", lambda e, p, w: p[1]["special_results"].pop()),
            ("duplicate special part", lambda e, p, w: p[1]["special_results"].append(dict(p[1]["special_results"][0]))),
            ("unexpected special group", lambda e, p, w: p[1]["special_results"].append({"kind": "split", "group": "tests/extra", "name": "tests/extra [part 1 of 1]", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1})),
            ("failed special part", lambda e, p, w: p[1]["special_results"][2].__setitem__("rc", 1)),
            ("special ran mismatch", lambda e, p, w: p[1]["special_results"][2].__setitem__("ran", 99)),
        ]
        for label, fn in faults:
            with self.subTest(label=label):
                mutate(fn)

    def test_empty_parts_are_omitted_and_results_can_arrive_out_of_order(self):
        mod = load_runner()
        env, legs, workflow = _sample_pool_inputs()
        first = legs[1]
        first["special_results"] = first["special_results"][:2]
        for group in first["assigned_special"][1:]:
            denominator = 1 if group["kind"] == "split" else 2
            name = f"{group['group']} [part 1 of {denominator}]"
            group.update(expected_ran=1, parts=[name])
            first["special_results"].append(dict(kind=group["kind"], group=group["group"], name=name,
                                                 rc=0, ran=1, skipped=1, seconds=0.2))
        first["special_results"].reverse()
        summary = mod._reconcile_pool(env, [], legs, workflow, "42", "1", "abc123")
        self.assertIn("pool 47 ran, 5 skipped", summary)

    def test_matching_assignment_and_results_cannot_override_the_manifest(self):
        mod = load_runner()
        for fault in ("out-of-range part", "folded part", "wrong distribution", "invalid per-test spec", "ordinary and special"):
            with self.subTest(fault=fault):
                env, legs, workflow = _sample_pool_inputs()
                first = legs[1]
                parts = first["assigned_special"][-1]["parts"]
                results = first["special_results"]
                if fault == "out-of-range part":
                    parts[-1] = results[-1]["name"] = "tests/kg [part 7 of 2]"
                elif fault == "folded part":
                    parts.pop()
                    removed = results.pop()
                    results[-1]["ran"] += removed["ran"]
                    results[-1]["skipped"] += removed["skipped"]
                elif fault == "wrong distribution":
                    results[-2]["ran"], results[-1]["ran"] = 4, 1
                elif fault == "invalid per-test spec":
                    for leg in legs.values():
                        leg["manifest"]["per_test"].append([])
                else:
                    for leg in legs.values():
                        leg["manifest"]["ordinary"][0] = "tests/kg"
                    first["assigned_ordinary"][0] = first["ordinary_results"][0]["suite"] = "tests/kg"
                with self.assertRaises(mod.ShardFail):
                    mod._reconcile_pool(env, [], legs, workflow, "42", "1", "abc123")

    def test_skips_cannot_exceed_runs_in_any_pool_result(self):
        mod = load_runner()
        for leg, field in ((1, "ordinary_results"), (2, "ordinary_results"), (3, "ordinary_results"), (1, "special_results")):
            with self.subTest(leg=leg, field=field):
                env, legs, workflow = _sample_pool_inputs()
                result = legs[leg][field][0]
                result["skipped"] = result["ran"] + 1
                with self.assertRaises(mod.ShardFail):
                    mod._reconcile_pool(env, [], legs, workflow, "42", "1", "abc123")

    def test_describe_pool_and_failed_pool_items_never_raise_on_partial_or_malformed(self):
        mod = load_runner()
        _, pevs, _ = _sample_pool_inputs()
        pevs[2]["failed"] = True
        pevs[2]["failed_items"] = ["tests/b"]
        pevs[3] = {"failed": "weird", "ordinary_results": "bad", "special_results": []}
        lines = mod._describe_pool(pevs)
        self.assertIn("pool shard 1: passed, slots 4, 2 ordinary + 6 special parts, 25 ran (2 skipped)", lines[0])
        self.assertIn("pool shard 2: failed, slots 4, 2 ordinary + 0 special parts, 14 ran (2 skipped)", lines[1])
        self.assertIn("pool shard 3: status not recorded, slots not recorded, pool results not recorded", lines[2])
        self.assertEqual(lines[-1], "failed pool items: pool shard 2: tests/b")


class WorkflowTimerHygieneTest(unittest.TestCase):
    def test_ci_yml_labels_runner1_timer_and_removes_misleading_full_suite_wall_time(self):
        repo = Path(__file__).resolve().parents[2]
        ci_yml = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertNotIn("full-suite wall time:", ci_yml)
        self.assertNotIn("Start the full-suite timer", ci_yml)
        self.assertNotIn("Stop the full-suite timer", ci_yml)
        self.assertNotIn("Log the full-suite wall time", ci_yml)
        self.assertIn("Start the runner-1 timer", ci_yml)
        self.assertIn("Stop the runner-1 timer", ci_yml)
        self.assertIn("Log the runner-1 wall time", ci_yml)
        self.assertIn("runner 1 only; not full CI", ci_yml)
        self.assertIn("CI_POOL_SHARD: ${{ matrix.shard }}/3", ci_yml)
        self.assertIn("pool-shard-${{ matrix.shard }}-attempt-${{ github.run_attempt }}", ci_yml)
        self.assertIn("CI_POOL_EVIDENCE_1", ci_yml)
        self.assertIn("CI_POOL_EVIDENCE_2", ci_yml)
        self.assertIn("CI_POOL_EVIDENCE_3", ci_yml)
        self.assertIn("TESTS_POOL_3_RESULT", ci_yml)
        self.assertIn("CI_JOBS_FILE", ci_yml)
        apt_block = ci_yml.split("- name: apt packages for the Linux suites", 1)[1].split("- name:", 1)[0]
        self.assertNotIn("matrix.shard == 1", apt_block)
        pool3_block = ci_yml.split("\n  tests-pool-3:\n", 1)[1].split("\n  suite-time-budget:\n", 1)[0]
        self.assertIn("runs-on: ubuntu-latest", pool3_block)
        self.assertIn("github.event_name != 'pull_request'", pool3_block)
        self.assertIn("needs.plan.outputs.run == ''", pool3_block)
        self.assertIn("CI_POOL_SHARD: 3/3", pool3_block)
        self.assertIn("pool-shard-3-attempt-${{ github.run_attempt }}", pool3_block)
        self.assertNotIn("CI_WORKFLOW_SHARD", pool3_block)
        budget_block = ci_yml.split("\n  suite-time-budget:\n", 1)[1].split("\n  release-pins:\n", 1)[0]
        self.assertIn("needs: [tests, tests-pool-3]\n", budget_block)
        self.assertIn("needs.tests.result == 'success' || needs.tests.result == 'failure' || needs.tests-pool-3.result == 'success' || needs.tests-pool-3.result == 'failure'", budget_block)
        self.assertIn("pool-shard-3-attempt-$GITHUB_RUN_ATTEMPT", budget_block)

    def test_ci_linux_sh_keeps_one_canonical_ci_par_list_and_leg2_parity(self):
        repo = Path(__file__).resolve().parents[2]
        ci_linux = (repo / "scripts" / "ci-linux.sh").read_text(encoding="utf-8")
        self.assertRegex(ci_linux, r"(?m)^pi_sdk_version=")
        self.assertIn('tools="chezmoi node python3 zsh lsof rsync"', ci_linux)
        self.assertIn("ci_pool_shard=${CI_POOL_SHARD:-}", ci_linux)
        self.assertIn("ci_pool_evidence_file=${CI_POOL_EVIDENCE_FILE:-}", ci_linux)
        self.assertIn("CI_POOL_SHARD", ci_linux)
        self.assertIn("CI_POOL_EVIDENCE_FILE", ci_linux)
        self.assertIn("is_secondary_pool", ci_linux)
        self.assertEqual(ci_linux.count("python3 scripts/ci-par.py"), 1)


class ShardedPoolEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mod = load_runner()
        self.marks = self.root / "marks.log"
        self.ev_dir = self.root / "ev"
        self.ev_dir.mkdir()
        self._build_fixture_repo()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_suite(self, rel, filename, body):
        d = self.root / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(textwrap.dedent(body), encoding="utf-8")

    def _build_fixture_repo(self, crash_fails=False, ord_fail=None, ord_empty=None, split_fail=False, extra_ordinary=()):
        wf_body_crash = (
            "self.fail('crash-shard2-fail')" if crash_fails else "pass"
        )
        self._write_suite(
            "tests/t3-workflows",
            "test_t3_workflows_gate_and_watchdog.py",
            f"""\
            import unittest
            class T3WorkflowsTests(unittest.TestCase):
                def test_watchdog_is_crash_aware_logs_every_scan_first_and_triages_only_on_candidates(self):
                    {wf_body_crash}
                def test_gate_other(self):
                    pass
            """,
        )
        skips_code = [
            "import unittest",
            "class VouchConverges(unittest.TestCase):",
            "    @unittest.skip('fixture')",
            "    def test_live_a_non_converging_stop_sends_a_real_notice_to_the_coordinator_thread(self): pass",
            "    @unittest.skip('fixture')",
            "    def test_the_recorded_ci_speed_and_pr_triage_reports_through_the_workflow(self): pass",
            "    def test_vouch_ok(self): pass",
            "class VouchRecordedRepair(unittest.TestCase):",
        ]
        for tid in self.mod.PUBLIC_FIXTURE_IDS:
            if ".VouchRecordedRepair." in tid:
                method = tid.rsplit(".", 1)[1]
                skips_code.append("    @unittest.skip('fixture')")
                skips_code.append(f"    def {method}(self): pass")
        self._write_suite("tests/t3-workflows", "test_vouch_workflow.py", "\n".join(skips_code) + "\n")
        self._write_suite("tests/t3-workflows", "test_bars.py", "import unittest\nclass B(unittest.TestCase):\n    def test_b(self): pass\n")
        for name in ("ord1", "ord2", "ord3", "ord4", *extra_ordinary, *self.mod.POOL_LEG_3_SUITES):
            test_file = f"test_{Path(name).name.replace('-', '_')}.py"
            if name == ord_empty:
                self._write_suite(name, test_file, "import unittest\n")
            else:
                fail_line = f"self.fail('marker-{name}-fail')" if name == ord_fail else "pass"
                self._write_suite(
                    name,
                    test_file,
                    f"""\
                    import os, unittest
                    class T(unittest.TestCase):
                        def test_one(self):
                            with open(os.environ['MARKS'], 'a') as fh:
                                fh.write(os.environ.get('LEG_TAG', '') + ':{name}\\n')
                            {fail_line}
                    """,
                )
        sp_fail = "self.fail('marker-split-fail')" if split_fail else "pass"
        self._write_suite(
            "sp_split",
            "test_sp.py",
            f"""\
            import os, unittest
            class S(unittest.TestCase):
                def test_1(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_split_1\\n')
                def test_2(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_split_2\\n')
                    {sp_fail}
            """,
        )
        self._write_suite(
            "sp_shards",
            "test_kg.py",
            """\
            import os, unittest
            class K(unittest.TestCase):
                def test_a(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_shards_a\\n')
                def test_b(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_shards_b\\n')
                def test_c(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_shards_c\\n')
            """,
        )
        self._write_suite(
            "sp_pt",
            "test_pt.py",
            """\
            import os, unittest
            class P(unittest.TestCase):
                def test_x(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_pt_x\\n')
                def test_y(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':sp_pt_y\\n')
            """,
        )

    def _run_ci_par(self, args, extra_env):
        env = {k: v for k, v in os.environ.items() if k not in self.mod.SHARD_ENV}
        env.update({"MARKS": str(self.marks), "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "deadbeef"})
        env.update(extra_env)
        r = subprocess.run([sys.executable, str(RUNNER), *args], cwd=self.root, env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def _run_three_legs(self, extra_leg2_created_offset=0, omit_leg_start=None, omit_leg3_suite=None, ordinary_specs=None):
        leg3_list = [s for s in self.mod.POOL_LEG_3_SUITES if s != omit_leg3_suite]
        ordinary = list(ordinary_specs) if ordinary_specs is not None else ["ord1", "ord2", "ord3", "ord4", *leg3_list]
        pool_args = ["--per-test", "sp_pt", "--split", "2", "sp_split", "--shards", "2", "sp_shards", "tests/t3-workflows", *ordinary]
        artifacts_lines = []
        leg_rcs = {}
        for n in (1, 2):
            leg_start = self.ev_dir / f"leg-start-{n}"
            if omit_leg_start == n:
                leg_start.unlink(missing_ok=True)
            else:
                leg_start.write_text(repr(time.monotonic()), encoding="utf-8")
            marker_file = self.ev_dir / f"marker-{n}.json"
            wf_file = self.ev_dir / f"workflow-shard-{n}.json"
            pool_file = self.ev_dir / f"pool-shard-{n}.json"
            wf_file.unlink(missing_ok=True)
            pool_file.unlink(missing_ok=True)
            before = time.monotonic()
            utc = time.gmtime(time.time() + (extra_leg2_created_offset if n == 2 else 0))
            created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", utc)
            after = time.monotonic()
            marker_name = f"workflow-shard-{n}-marker-attempt-1"
            marker_file.write_text(json.dumps({"name": marker_name, "artifact_id": 100 + n, "before_mono": before, "after_mono": after}), encoding="utf-8")
            artifacts_lines.append(json.dumps({"id": 100 + n, "name": marker_name, "expired": False, "created_at": created_at, "workflow_run": {"id": 99, "head_sha": "deadbeef"}}))
            wf_rc, wf_out = self._run_ci_par([], {
                "CI_WORKFLOW_SHARD": f"{n}/2",
                "CI_WORKFLOW_SHARD_FILE": str(wf_file),
                "CI_LEG_START_FILE": str(leg_start),
                "CI_MARKER_FILE": str(marker_file),
                "LEG_TAG": f"leg{n}",
            })
            pool_rc, pool_out = self._run_ci_par(pool_args, {
                "CI_WORKFLOW_SHARD": f"{n}/2",
                "CI_WORKFLOW_SHARD_FILE": str(wf_file),
                "CI_POOL_SHARD": f"{n}/3",
                "CI_LEG_START_FILE": str(leg_start),
                "CI_POOL_EVIDENCE_FILE": str(pool_file),
                "LEG_TAG": f"leg{n}",
            })
            leg_rcs[n] = (wf_rc, wf_out, pool_rc, pool_out)
        leg3_start = self.ev_dir / "leg-start-3"
        if omit_leg_start == 3:
            leg3_start.unlink(missing_ok=True)
        else:
            leg3_start.write_text(repr(time.monotonic()), encoding="utf-8")
        pool3_file = self.ev_dir / "pool-shard-3.json"
        pool3_file.unlink(missing_ok=True)
        pool3_rc, pool3_out = self._run_ci_par(pool_args, {
            "CI_POOL_SHARD": "3/3",
            "CI_LEG_START_FILE": str(leg3_start),
            "CI_POOL_EVIDENCE_FILE": str(pool3_file),
            "LEG_TAG": "leg3",
        })
        leg_rcs[3] = (None, "", pool3_rc, pool3_out)
        art_file = self.ev_dir / "artifacts.jsonl"
        art_file.write_text("\n".join(artifacts_lines) + "\n", encoding="utf-8")
        jobs_file = self.ev_dir / "jobs.jsonl"
        jobs_file.write_text("\n".join([
            json.dumps({"name": "tests", "run_attempt": 1, "created_at": "2026-12-17T08:00:00Z", "started_at": "2026-12-17T08:00:05Z", "completed_at": "2026-12-17T08:01:05Z"}),
            json.dumps({"name": "tests-pool-3", "run_attempt": 1, "created_at": "2026-12-17T08:00:00Z", "started_at": "2026-12-17T08:00:07Z", "completed_at": "2026-12-17T08:00:57Z"}),
        ]) + "\n", encoding="utf-8")
        return leg_rcs, art_file, jobs_file

    def _reconcile(self, art_file, jobs_file=None, tests_result="success", pool3_result="success"):
        summary = self.ev_dir / "summary.txt"
        if summary.exists():
            summary.unlink()
        env = {
            "CI_RECONCILE_SHARDS": "1",
            "TESTS_RESULT": tests_result,
            "TESTS_POOL_3_RESULT": pool3_result,
            "CI_SHARD_EVIDENCE_1": str(self.ev_dir / "workflow-shard-1.json"),
            "CI_SHARD_EVIDENCE_2": str(self.ev_dir / "workflow-shard-2.json"),
            "CI_POOL_EVIDENCE_1": str(self.ev_dir / "pool-shard-1.json"),
            "CI_POOL_EVIDENCE_2": str(self.ev_dir / "pool-shard-2.json"),
            "CI_POOL_EVIDENCE_3": str(self.ev_dir / "pool-shard-3.json"),
            "CI_ARTIFACTS_FILE": str(art_file),
            "GITHUB_STEP_SUMMARY": str(summary),
        }
        if jobs_file is not None:
            env["CI_JOBS_FILE"] = str(jobs_file)
        rc, out = self._run_ci_par([], env)
        return rc, out, summary.read_text(encoding="utf-8") if summary.exists() else ""

    def test_three_legs_preserve_alternating_move_leg3_run_special_once_and_reconcile_cleanly(self):
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        for n in (1, 2):
            self.assertEqual(leg_rcs[n][0], 0, leg_rcs[n][1])
            self.assertEqual(leg_rcs[n][2], 0, leg_rcs[n][3])
        self.assertEqual(leg_rcs[3][2], 0, leg_rcs[3][3])
        marks = self.marks.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(m for m in marks if m.startswith("leg1:")), sorted([
            "leg1:ord1", "leg1:ord3", "leg1:sp_pt_x", "leg1:sp_pt_y",
            "leg1:sp_split_1", "leg1:sp_split_2", "leg1:sp_shards_a", "leg1:sp_shards_b", "leg1:sp_shards_c",
        ]))
        self.assertEqual(sorted(m for m in marks if m.startswith("leg2:")), ["leg2:ord2", "leg2:ord4"])
        self.assertEqual(sorted(m for m in marks if m.startswith("leg3:")), sorted(f"leg3:{s}" for s in self.mod.POOL_LEG_3_SUITES))
        ev3 = json.loads((self.ev_dir / "pool-shard-3.json").read_text(encoding="utf-8"))
        self.assertEqual((ev3["shard"], ev3["of"]), (3, 3))
        self.assertEqual(ev3["assigned_ordinary"], list(self.mod.POOL_LEG_3_SUITES))
        expected_launch = self.mod.pool_launch_order(3, list(self.mod.POOL_LEG_3_SUITES))
        self.assertEqual(ev3["launch_order"], expected_launch)
        self.assertEqual(ev3["launch_order"][:2], ["tests/ci-par", "tests/running-a-design-trial"])
        self.assertEqual([r["suite"] for r in ev3["ordinary_results"]], expected_launch)
        for rec in ev3["ordinary_results"]:
            self.assertIn("start_mono", rec)
            self.assertIn("end_mono", rec)
            self.assertIn("cpu", rec)
            self.assertGreaterEqual(rec["end_mono"], rec["start_mono"])
            self.assertGreaterEqual(rec["cpu"], 0.0)
        rc, out, summary = self._reconcile(art_file, jobs_file=jobs_file)
        self.assertEqual(rc, 0, out)
        self.assertIn("ci-time-budget: OK -", out)
        for expected in (
            "pool manifest:", "pool leg 1:", "pool leg 2:", "pool leg 3:",
            "pool leg 1 ordinary specs: ord1, ord3", "pool leg 2 ordinary specs: ord2, ord4",
            f"pool leg 3 ordinary specs: {', '.join(self.mod.POOL_LEG_3_SUITES)}",
            f"pool leg 3 launch order: {', '.join(expected_launch)}",
            "final_solo ",
            "pool leg 3 suite tests/seat-models:", "pool leg 1 special groups:", "pool totals:",
            "actions snapshot (2 jobs): queue 12s, job 110s, runner 1.83m (rounded per job 2m)",
        ):
            self.assertIn(expected, out)
            self.assertIn(expected, summary)

    def test_failing_second_leg_ordinary_suite_prevents_false_pass(self):
        self._build_fixture_repo(ord_fail="ord2")
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual((leg_rcs[1][0], leg_rcs[1][2], leg_rcs[3][2]), (0, 0, 0))
        self.assertEqual(leg_rcs[2][2], 1, leg_rcs[2][3])
        self.assertIn("FAIL ord2", leg_rcs[2][3])
        self.assertIn("marker-ord2-fail", leg_rcs[2][3])
        ev2 = json.loads((self.ev_dir / "pool-shard-2.json").read_text(encoding="utf-8"))
        self.assertTrue(ev2["failed"])
        self.assertIn("ord2", ev2["failed_items"])
        for tests_result in ("failure", "success"):
            with self.subTest(tests_result=tests_result):
                rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file, tests_result=tests_result)
                self.assertEqual(rc, 1, out)
                self.assertIn("ci-time-budget: FAIL -", out)
                self.assertIn("ord2", out)

    def test_failing_third_leg_ordinary_suite_is_caught_and_rejected(self):
        self._build_fixture_repo(ord_fail="tests/seat-models")
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual((leg_rcs[1][0], leg_rcs[1][2], leg_rcs[2][0], leg_rcs[2][2]), (0, 0, 0, 0))
        self.assertEqual(leg_rcs[3][2], 1, leg_rcs[3][3])
        self.assertIn("FAIL tests/seat-models", leg_rcs[3][3])
        ev3 = json.loads((self.ev_dir / "pool-shard-3.json").read_text(encoding="utf-8"))
        self.assertTrue(ev3["failed"])
        self.assertIn("tests/seat-models", ev3["failed_items"])
        for pool3_result in ("failure", "success"):
            with self.subTest(pool3_result=pool3_result):
                rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file, pool3_result=pool3_result)
                self.assertEqual(rc, 1, out)
                self.assertIn("ci-time-budget: FAIL -", out)

    def test_failing_second_leg_workflow_shard_is_caught_on_leg2_and_reconciliation(self):
        self._build_fixture_repo(crash_fails=True)
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual(leg_rcs[2][0], 1)
        self.assertEqual(leg_rcs[2][2], 1, leg_rcs[2][3])
        self.assertIn("FAIL tests/t3-workflows", leg_rcs[2][3])
        ev2 = json.loads((self.ev_dir / "pool-shard-2.json").read_text(encoding="utf-8"))
        self.assertTrue(ev2["failed"])
        self.assertIn("tests/t3-workflows", ev2["failed_items"])
        rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file, tests_result="failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("ci-time-budget: FAIL -", out)

    def test_slower_second_leg_workflow_overrun_fails_budget_even_with_fast_green_leg1(self):
        leg_rcs, art_file, jobs_file = self._run_three_legs(extra_leg2_created_offset=125)
        self.assertEqual((leg_rcs[1][0], leg_rcs[1][2], leg_rcs[2][0], leg_rcs[2][2], leg_rcs[3][2]), (0, 0, 0, 0, 0))
        rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file)
        self.assertEqual(rc, 1, out)
        self.assertIn("ci-time-budget: FAIL -", out)
        self.assertIn("not under 120 s", out)

    def test_slower_second_leg_pool_is_reported_distinctly(self):
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual((leg_rcs[1][2], leg_rcs[2][2], leg_rcs[3][2]), (0, 0, 0))
        for n in (2, 3):
            with self.subTest(leg=n):
                path = self.ev_dir / f"pool-shard-{n}.json"
                original = path.read_text(encoding="utf-8")
                pool = json.loads(original)
                for field in ("pool_end_mono", "pool_seconds", "leg_seconds"):
                    pool[field] += 25.0
                path.write_text(json.dumps(pool), encoding="utf-8")
                try:
                    rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file)
                    self.assertEqual(rc, 0, out)
                    self.assertIn(f"slower pool leg {n}", out)
                    self.assertIn(f"slower full leg {n}", out)
                finally:
                    path.write_text(original, encoding="utf-8")

    def test_failing_first_leg_ordinary_and_special_are_visible_and_rejected(self):
        self._build_fixture_repo(ord_fail="ord1", split_fail=True)
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual(leg_rcs[1][2], 1, leg_rcs[1][3])
        self.assertIn("FAIL ord1", leg_rcs[1][3])
        self.assertIn("FAIL sp_split [part ", leg_rcs[1][3])
        ev1 = json.loads((self.ev_dir / "pool-shard-1.json").read_text(encoding="utf-8"))
        self.assertTrue(ev1["failed"])
        self.assertIn("ord1", ev1["failed_items"])
        rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file, tests_result="failure")
        self.assertEqual(rc, 1, out)
        self.assertIn("ci-time-budget: FAIL -", out)
        self.assertIn("ord1", out)

    def test_seeded_reconciliation_faults_on_real_evidence_fail_closed(self):
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual((leg_rcs[1][2], leg_rcs[2][2], leg_rcs[3][2]), (0, 0, 0))
        p1_orig = (self.ev_dir / "pool-shard-1.json").read_text(encoding="utf-8")
        p2_orig = (self.ev_dir / "pool-shard-2.json").read_text(encoding="utf-8")
        p3_orig = (self.ev_dir / "pool-shard-3.json").read_text(encoding="utf-8")

        def check_tamper(label, mutate1=None, mutate2=None, mutate3=None, drop2=False, drop3=False):
            p1_path = self.ev_dir / "pool-shard-1.json"
            p2_path = self.ev_dir / "pool-shard-2.json"
            p3_path = self.ev_dir / "pool-shard-3.json"
            d1, d2, d3 = json.loads(p1_orig), json.loads(p2_orig), json.loads(p3_orig)
            if mutate1:
                mutate1(d1)
            if mutate2:
                mutate2(d2)
            if mutate3:
                mutate3(d3)
            p1_path.write_text(json.dumps(d1), encoding="utf-8")
            if drop2:
                p2_path.unlink(missing_ok=True)
            else:
                p2_path.write_text(json.dumps(d2), encoding="utf-8")
            if drop3:
                p3_path.unlink(missing_ok=True)
            else:
                p3_path.write_text(json.dumps(d3), encoding="utf-8")
            rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file)
            self.assertEqual(rc, 1, f"{label}: {out}")
            self.assertIn("ci-time-budget: FAIL -", out, label)

        check_tamper("omitted ordinary leg 2", mutate2=lambda d: d["ordinary_results"].pop())
        check_tamper("omitted ordinary leg 3", mutate3=lambda d: d["ordinary_results"].pop())
        check_tamper("omitted special leg 1", mutate1=lambda d: d["special_results"].pop())
        check_tamper("duplicate ordinary leg 1", mutate1=lambda d: d["ordinary_results"].append(dict(d["ordinary_results"][0])))
        check_tamper("duplicate ordinary leg 3", mutate3=lambda d: d["ordinary_results"].append(dict(d["ordinary_results"][0])))
        check_tamper("duplicate special leg 1", mutate1=lambda d: d["special_results"].append(dict(d["special_results"][0])))
        check_tamper("unexpected ordinary leg 2", mutate2=lambda d: d["ordinary_results"].append({"suite": "ordX", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1, "start_mono": d["pool_start_mono"], "end_mono": d["pool_start_mono"] + 0.1, "cpu": 0.05}))
        check_tamper("misplaced leg-3 suite on leg 2", mutate2=lambda d: d["ordinary_results"].append(dict(json.loads(p3_orig)["ordinary_results"][0], start_mono=d["pool_start_mono"], end_mono=d["pool_start_mono"] + 0.1, seconds=0.1)))
        check_tamper("misplaced leg-2 suite on leg 3", mutate3=lambda d: d["ordinary_results"].__setitem__(0, dict(json.loads(p2_orig)["ordinary_results"][0], start_mono=d["pool_start_mono"], end_mono=d["pool_start_mono"] + 0.1, seconds=0.1)))
        check_tamper("unexpected special leg 2", mutate2=lambda d: d["special_results"].append({"kind": "split", "group": "sp_split", "name": "sp_split [part 1 of 2]", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1}))
        check_tamper("unexpected special leg 3", mutate3=lambda d: d["special_results"].append({"kind": "split", "group": "sp_split", "name": "sp_split [part 1 of 2]", "rc": 0, "ran": 1, "skipped": 0, "seconds": 0.1}))
        check_tamper("wrong shard id leg 2", mutate2=lambda d: d.__setitem__("shard", 1))
        check_tamper("stale sha leg 3", mutate3=lambda d: d.__setitem__("sha", "oldsha"))
        check_tamper("stale run_id leg 3", mutate3=lambda d: d.__setitem__("run_id", "98"))
        check_tamper("stale run_attempt leg 3", mutate3=lambda d: d.__setitem__("run_attempt", "2"))
        check_tamper("tampered suite cpu leg 3", mutate3=lambda d: d["ordinary_results"][0].__setitem__("cpu", -1.0))
        check_tamper("tampered suite start_mono leg 3", mutate3=lambda d: d["ordinary_results"][0].__setitem__("start_mono", d["pool_start_mono"] - 1.0))
        check_tamper("missing pool-shard-2", drop2=True)
        check_tamper("missing pool-shard-3", drop3=True)

    def test_invalid_shard_env_missing_leg_start_and_zero_ran_ordinary_fail_closed(self):
        rc, out = self._run_ci_par(["tests/t3-workflows", "ord1"], {"CI_WORKFLOW_SHARD": "3/2"})
        self.assertEqual(rc, 1, out)
        rc, out = self._run_ci_par(["tests/t3-workflows", "ord1"], {"CI_POOL_SHARD": "4/3", "CI_LEG_START_FILE": "x", "CI_POOL_EVIDENCE_FILE": "y"})
        self.assertEqual(rc, 1, out)
        rc, out = self._run_ci_par(["tests/t3-workflows", "ord1"], {"CI_POOL_SHARD": "1/3", "CI_WORKFLOW_SHARD": "2/2", "CI_LEG_START_FILE": "x", "CI_POOL_EVIDENCE_FILE": "y"})
        self.assertEqual(rc, 1, out)
        rc, out = self._run_ci_par(["tests/t3-workflows", "ord1"], {"CI_POOL_SHARD": "3/3", "CI_WORKFLOW_SHARD": "1/2", "CI_LEG_START_FILE": "x", "CI_POOL_EVIDENCE_FILE": "y"})
        self.assertEqual(rc, 1, out)
        leg_rcs, art_file, jobs_file = self._run_three_legs(omit_leg3_suite="tests/seat-models")
        self.assertEqual(leg_rcs[3][2], 1, leg_rcs[3][3])
        self.assertIn("missing from ordinary manifest", leg_rcs[3][3])

        leg_rcs, art_file, jobs_file = self._run_three_legs(omit_leg_start=2)
        self.assertEqual(leg_rcs[2][2], 1, leg_rcs[2][3])
        self.assertIn("CI_LEG_START_FILE", leg_rcs[2][3])
        rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file, tests_result="failure")
        self.assertEqual(rc, 1, out)

        self.marks.unlink(missing_ok=True)
        self._build_fixture_repo(ord_empty="ord2")
        leg_rcs, art_file, jobs_file = self._run_three_legs()
        self.assertEqual(leg_rcs[2][2], 1, leg_rcs[2][3])
        self.assertIn("ran 0 tests in ordinary suite", leg_rcs[2][3])

    def test_unsharded_path_runs_all_ordinary_and_special_without_pool_evidence(self):
        rc, out = self._run_ci_par(["--per-test", "sp_pt", "--split", "2", "sp_split", "--shards", "2", "sp_shards", "ord1", "ord2", "ord3", "ord4"], {"LEG_TAG": "unsharded"})
        self.assertEqual(rc, 0, out)
        marks = self.marks.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(marks), sorted([
            "unsharded:ord1", "unsharded:ord2", "unsharded:ord3", "unsharded:ord4",
            "unsharded:sp_pt_x", "unsharded:sp_pt_y",
            "unsharded:sp_split_1", "unsharded:sp_split_2",
            "unsharded:sp_shards_a", "unsharded:sp_shards_b", "unsharded:sp_shards_c",
        ]))
        self.assertFalse((self.ev_dir / "pool-shard-1.json").exists())
        self.assertFalse((self.ev_dir / "pool-shard-3.json").exists())

    def test_moved_release_skills_and_run_and_wake_run_once_on_leg2_with_canonical_leg3_order(self):
        self.marks.unlink(missing_ok=True)
        self._build_fixture_repo(extra_ordinary=("tests/release-skills", "tests/run-and-wake"))
        ordinary_specs = [
            "tests/agent-desktop",
            "tests/release-skills",
            "ord1",
            "tests/run-and-wake",
            "ord3",
            "ord2",
            "tests/seat-policy",
            "tests/seat-guard",
            "tests/seat-models",
            "tests/ci-par",
            "tests/shx",
            "tests/running-a-design-trial",
        ]
        leg_rcs, art_file, jobs_file = self._run_three_legs(ordinary_specs=ordinary_specs)
        for n in (1, 2):
            self.assertEqual(leg_rcs[n][0], 0, leg_rcs[n][1])
            self.assertEqual(leg_rcs[n][2], 0, leg_rcs[n][3])
        self.assertEqual(leg_rcs[3][2], 0, leg_rcs[3][3])

        marks = self.marks.read_text(encoding="utf-8").splitlines()
        for moved in ("tests/release-skills", "tests/run-and-wake"):
            self.assertEqual(marks.count(f"leg2:{moved}"), 1, marks)
            self.assertFalse(any(m.endswith(f":{moved}") and not m.startswith("leg2:") for m in marks), marks)
        self.assertEqual(sorted(m for m in marks if m.startswith("leg1:")), sorted([
            "leg1:ord1", "leg1:ord3", "leg1:sp_pt_x", "leg1:sp_pt_y",
            "leg1:sp_split_1", "leg1:sp_split_2", "leg1:sp_shards_a", "leg1:sp_shards_b", "leg1:sp_shards_c",
        ]))
        self.assertEqual(sorted(m for m in marks if m.startswith("leg2:")), [
            "leg2:ord2", "leg2:tests/release-skills", "leg2:tests/run-and-wake",
        ])

        expected_l3 = [
            "tests/agent-desktop",
            "tests/seat-policy",
            "tests/seat-guard",
            "tests/seat-models",
            "tests/ci-par",
            "tests/shx",
            "tests/running-a-design-trial",
        ]
        expected_l3_launch = [
            "tests/ci-par",
            "tests/running-a-design-trial",
            "tests/agent-desktop",
            "tests/seat-policy",
            "tests/seat-guard",
            "tests/seat-models",
            "tests/shx",
        ]
        self.assertEqual(sorted(m for m in marks if m.startswith("leg3:")), sorted(f"leg3:{s}" for s in expected_l3))

        ev2 = json.loads((self.ev_dir / "pool-shard-2.json").read_text(encoding="utf-8"))
        self.assertEqual(ev2["assigned_ordinary"], ["tests/release-skills", "tests/run-and-wake", "ord2"])
        self.assertEqual(ev2["launch_order"], ["tests/release-skills", "tests/run-and-wake", "ord2"])
        by_suite_leg2 = {}
        for rec in ev2["ordinary_results"]:
            by_suite_leg2.setdefault(rec["suite"], []).append(rec)
        for moved in ("tests/release-skills", "tests/run-and-wake"):
            self.assertEqual(len(by_suite_leg2.get(moved, [])), 1, ev2["ordinary_results"])
            rec = by_suite_leg2[moved][0]
            self.assertEqual(rec["rc"], 0)
            self.assertGreaterEqual(rec["ran"], 1)
            self.assertTrue(ev2["pool_start_mono"] <= rec["start_mono"] <= rec["end_mono"] <= ev2["pool_end_mono"])
            self.assertGreaterEqual(rec["cpu"], 0.0)

        ev3 = json.loads((self.ev_dir / "pool-shard-3.json").read_text(encoding="utf-8"))
        for moved in ("tests/release-skills", "tests/run-and-wake"):
            self.assertNotIn(moved, ev3["assigned_ordinary"])
            self.assertNotIn(moved, ev3["launch_order"])
            self.assertNotIn(moved, [r["suite"] for r in ev3["ordinary_results"]])
        self.assertEqual(ev3["assigned_ordinary"], expected_l3)
        self.assertEqual(ev3["launch_order"], expected_l3_launch)

        rc, out, _ = self._reconcile(art_file, jobs_file=jobs_file)
        self.assertEqual(rc, 0, out)
        self.assertIn("ci-time-budget: OK -", out)


def _ci_linux_setup_header():
    text = CI_LINUX.read_text(encoding="utf-8")
    if CI_LINUX_MAIN_MARKER not in text:
        raise AssertionError(f"missing {CI_LINUX_MAIN_MARKER!r} in {CI_LINUX}")
    return text.split(CI_LINUX_MAIN_MARKER, 1)[0]


def _host_platform():
    os_name = {"Linux": "linux", "Darwin": "darwin"}[platform.system()]
    cpu = {"x86_64": "amd64", "AMD64": "amd64", "arm64": "arm64", "aarch64": "arm64"}[platform.machine()]
    return f"{os_name}-{cpu}"


def _real_tool_tarball(program_bytes=None):
    real_bin = Path(shutil.which("true")).read_bytes() if program_bytes is None else program_bytes
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("pwsh")
        info.size = len(real_bin)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(real_bin))
        lib_bytes = b"ok\n"
        lib_info = tarfile.TarInfo("libpsl.txt")
        lib_info.size = len(lib_bytes)
        lib_info.mode = 0o644
        tf.addfile(lib_info, io.BytesIO(lib_bytes))
    return buf.getvalue()


class _ToolServer:
    def __init__(self, body, url_path):
        self.hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits += 1
                if self.path != url_path:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class CiLinuxSetupAndToolReadinessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.header = self.root / "ci_linux_header.sh"
        self.header.write_text(_ci_linux_setup_header(), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _restricted_bin(self, name="restricted-bin", exclude=()):
        bindir = self.root / name
        bindir.mkdir(parents=True, exist_ok=True)
        excluded = set(exclude)
        for cmd in (
            "sh", "dash", "env", "chezmoi", "node", "zsh", "lsof", "rsync",
            "mktemp", "chmod", "rm", "cat", "find", "readlink", "dirname", "sed",
            "sort", "head", "awk", "curl", "sha256sum", "shasum", "tar",
            "gzip", "gunzip", "ln", "mkdir", "cp", "mv", "uname", "date", "wc",
            "tr", "id", "sleep", "kill", "printf", "grep", "cut",
        ):
            if cmd in excluded:
                continue
            target = shutil.which(cmd)
            if target:
                (bindir / cmd).symlink_to(target)
        if "python3" not in excluded:
            (bindir / "python3").symlink_to(sys.executable)
        return bindir

    def _run_header_sh(self, body, cwd, env, timeout=60, header_path=None):
        script = self.root / f"run_{time.monotonic_ns()}.sh"
        hdr = header_path or self.header
        script.write_text(
            f". {hdr}\n"
            "bun_dir=\nsdk_dir=\npwsh_dir=\nkgate_script_dir=\nstdlib_pycache_dir=\nci_owned_source_dir=\nwarm_pid=\nwarm_started=\n"
            + body,
            encoding="utf-8",
        )
        return subprocess.run([SH, str(script)], cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)

    def _checkout_bytecode(self, checkout):
        found = []
        for cur, dirs, files in os.walk(checkout):
            for d in dirs:
                if d == "__pycache__":
                    found.append(os.path.join(cur, d))
            for f in files:
                if f.endswith(".pyc"):
                    found.append(os.path.join(cur, f))
        return found

    def test_unconditional_execution_ignores_ci_linux_lib_only_and_rejects_checkout_tmpdir_directly(self):
        ext_dir = self.root / "ext"
        ext_dir.mkdir()
        symlink_tmp = self.root / "link-into-repo"
        symlink_tmp.symlink_to(REPO / "tests")
        for bad_tmp in (REPO / "tests", symlink_tmp):
            with self.subTest(bad_tmp=str(bad_tmp)):
                env = {
                    k: v for k, v in os.environ.items()
                    if k not in ("CI_WORKFLOW_SHARD", "CI_WORKFLOW_SHARD_FILE", "CI_POOL_SHARD", "CI_LEG_START_FILE", "CI_MARKER_FILE", "CI_POOL_EVIDENCE_FILE")
                }
                env.update({
                    "CI_LINUX_LIB_ONLY": "1",
                    "GITHUB_ACTIONS": "true",
                    "CI_POOL_SHARD": "1/3",
                    "TMPDIR": str(bad_tmp),
                    "XDG_RUNTIME_DIR": str(ext_dir),
                })
                r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("must be outside checkout", r.stderr)
                self.assertEqual(self._checkout_bytecode(REPO / "tests" / "ci-par"), [])

    def test_non_hosted_cleanup_trap_preserves_exact_exit_codes_and_signal_status(self):
        for code in (0, 42):
            with self.subTest(exit_code=code):
                r = self._run_header_sh(
                    f"ci_linux_register_traps\nexit {code}\n",
                    cwd=self.root,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                )
                self.assertEqual(r.returncode, code, r.stdout + r.stderr)
        script = self.root / "sig_non_hosted.sh"
        script.write_text(
            f". {self.header}\n"
            "bun_dir=\nsdk_dir=\npwsh_dir=\nkgate_script_dir=\nstdlib_pycache_dir=\nci_owned_source_dir=\nwarm_pid=\nwarm_started=\n"
            "ci_linux_register_traps\n"
            "printf 'READY\\n'\n"
            "IFS= read -r unused\n",
            encoding="utf-8",
        )
        proc = subprocess.Popen(
            [SH, str(script)],
            cwd=self.root,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            preexec_fn=lambda: signal.signal(signal.SIGTERM, signal.SIG_DFL),
        )
        try:
            ready = proc.stdout.readline().strip()
            self.assertEqual(ready, "READY")
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=10)
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.stderr.close()
        self.assertEqual(rc, -signal.SIGTERM)

    def test_full_hosted_stdlib_pycache_prep_and_non_hosted_preservation(self):
        ext_tmp = self.root / "ext_tmp"
        ext_tmp.mkdir()
        caller_cache = self.root / "caller_cache"
        caller_cache.mkdir()
        (caller_cache / "keep.txt").write_text("caller", encoding="utf-8")

        for pool_shard in ("1/3", "2/3", "3/3"):
            with self.subTest(pool_shard=pool_shard):
                checkout = self.root / f"checkout_{pool_shard.replace('/', '_')}"
                checkout.mkdir()
                (checkout / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
                (checkout / "ignored_dir").mkdir()
                (checkout / "ignored_dir" / "__init__.py").write_text("", encoding="utf-8")
                (checkout / "ignored_dir" / "ignored_mod.py").write_text("X = 7\n", encoding="utf-8")
                (checkout / "calendar.py").write_text("raise RuntimeError('prep must not import checkout')\n", encoding="utf-8")
                (checkout / "proj_mod.py").write_text("VALUE = 'v1'\n", encoding="utf-8")
                body = textwrap.dedent(f"""\
                    ci_linux_register_traps
                    ci_linux_configure_pycache_env "{pool_shard}"
                    printf 'SCRATCH=%s\\n' "$stdlib_pycache_dir"
                    printf 'PREFIX=%s\\n' "$PYTHONPYCACHEPREFIX"
                    printf 'DONTWRITE=%s\\n' "${{PYTHONDONTWRITEBYTECODE:-__UNSET__}}"
                    python3 -v -c 'import json, unittest' >out_v.txt 2>&1
                    python3 -c 'import proj_mod, ignored_dir.ignored_mod; print(proj_mod.VALUE, ignored_dir.ignored_mod.X)'
                    printf "VALUE = 'v2'\\n" > proj_mod.py
                    python3 -c 'import proj_mod; print(proj_mod.VALUE)'
                """)
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "TMPDIR": str(ext_tmp),
                    "GITHUB_ACTIONS": "true",
                    "PYTHONPYCACHEPREFIX": str(caller_cache),
                    "PYTHONDONTWRITEBYTECODE": "0",
                }
                r = self._run_header_sh(body, cwd=checkout, env=env)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                lines = r.stdout.splitlines()
                scratch = next(line.split("=", 1)[1] for line in lines if line.startswith("SCRATCH="))
                prefix = next(line.split("=", 1)[1] for line in lines if line.startswith("PREFIX="))
                dontwrite = next(line.split("=", 1)[1] for line in lines if line.startswith("DONTWRITE="))
                self.assertEqual(prefix, scratch)
                self.assertNotEqual(scratch, str(caller_cache))
                self.assertEqual(dontwrite, "1")
                self.assertIn("v1 7", lines)
                self.assertIn("v2", lines)
                self.assertIn(f"# code object from '{scratch}/", (checkout / "out_v.txt").read_text(encoding="utf-8"))
                self.assertFalse(Path(scratch).exists(), "scratch must be cleaned on exit")
                self.assertEqual((caller_cache / "keep.txt").read_text(encoding="utf-8"), "caller")
                self.assertEqual(self._checkout_bytecode(checkout), [])

        non_hosted_checkout = self.root / "non_hosted"
        non_hosted_checkout.mkdir()
        for gha, pool_shard in ((None, ""), (None, "1/3"), ("true", ""), ("false", "1/3")):
            for caller_val in (None, "", "0", "1"):
                with self.subTest(gha=gha, pool_shard=pool_shard, caller_val=caller_val):
                    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(ext_tmp), "PYTHONPYCACHEPREFIX": str(caller_cache)}
                    if gha is not None:
                        env["GITHUB_ACTIONS"] = gha
                    if caller_val is not None:
                        env["PYTHONDONTWRITEBYTECODE"] = caller_val
                    body = textwrap.dedent(f"""\
                        ci_linux_register_traps
                        ci_linux_configure_pycache_env "{pool_shard}"
                        python3 -c 'import os; print("SET=" + str("PYTHONDONTWRITEBYTECODE" in os.environ) + " VAL=" + repr(os.environ.get("PYTHONDONTWRITEBYTECODE")) + " PREFIX=" + os.environ.get("PYTHONPYCACHEPREFIX", ""))'
                    """)
                    r = self._run_header_sh(body, cwd=non_hosted_checkout, env=env)
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertIn("stdlib pycache skipped", r.stdout)
                    if caller_val is None:
                        self.assertIn("SET=False VAL=None", r.stdout)
                    else:
                        self.assertIn(f"SET=True VAL={caller_val!r}", r.stdout)
                    self.assertIn(f"PREFIX={caller_cache}", r.stdout)
                    self.assertEqual((caller_cache / "keep.txt").read_text(encoding="utf-8"), "caller")

    def test_stdlib_pycache_prep_failures_and_cleanup_on_success_failure_and_signals(self):
        checkout = self.root / "prep_fail_checkout"
        (checkout / "sub").mkdir(parents=True)
        link_in = self.root / "tmp_link_in"
        link_in.symlink_to(checkout / "sub")
        missing_tmp = self.root / "does_not_exist"

        for bad_tmp in (checkout / "sub", link_in, missing_tmp):
            with self.subTest(bad_tmp=str(bad_tmp)):
                r = self._run_header_sh(
                    "ci_linux_register_traps\nci_linux_configure_pycache_env '1/3'\n",
                    cwd=checkout,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(bad_tmp), "GITHUB_ACTIONS": "true"},
                )
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(list((checkout / "sub").iterdir()), [])
                self.assertEqual(self._checkout_bytecode(checkout), [])

        ext_tmp = self.root / "ext_tmp_prep"
        ext_tmp.mkdir()
        bindir_no_py = self._restricted_bin(name="bin_no_py", exclude=("python3",))
        with self.subTest(label="missing python3"):
            r = self._run_header_sh(
                "ci_linux_register_traps\nci_linux_configure_pycache_env '1/3'\n",
                cwd=checkout,
                env={"PATH": str(bindir_no_py), "TMPDIR": str(ext_tmp), "GITHUB_ACTIONS": "true"},
            )
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("[ci-linux] ERROR: stdlib bytecode preparation failed", r.stderr)
            self.assertEqual(list(ext_tmp.iterdir()), [], "scratch must be cleaned when python3 is missing")

        bad_mod_header = self.root / "ci_linux_bad_mod_header.sh"
        bad_mod_header.write_text(
            _ci_linux_setup_header().replace(" zipfile\"", " nonexistent_stdlib_module_xyz\""),
            encoding="utf-8",
        )
        with self.subTest(label="real python3 bad stdlib import"):
            r = self._run_header_sh(
                "ci_linux_register_traps\nci_linux_configure_pycache_env '1/3'\n",
                cwd=checkout,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(ext_tmp), "GITHUB_ACTIONS": "true"},
                header_path=bad_mod_header,
            )
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("[ci-linux] ERROR: stdlib bytecode preparation failed", r.stderr)
            self.assertEqual(list(ext_tmp.iterdir()), [], "scratch must be cleaned on bad import")

        empty_scratch = self.root / "empty_scratch"
        empty_scratch.mkdir()
        with self.subTest(label="zero pyc count rejected by production validator"):
            r = self._run_header_sh(
                f"ci_linux_verify_stdlib_pycache {empty_scratch}\n",
                cwd=checkout,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("produced 0 .pyc files", r.stderr)

        for exit_code in (0, 1):
            with self.subTest(exit_code=exit_code):
                r = self._run_header_sh(
                    f"ci_linux_register_traps\nci_linux_configure_pycache_env '1/3'\nprintf 'SCRATCH=%s\\n' \"$stdlib_pycache_dir\"\nexit {exit_code}\n",
                    cwd=checkout,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(ext_tmp), "GITHUB_ACTIONS": "true"},
                )
                self.assertEqual(r.returncode, exit_code, r.stdout + r.stderr)
                scratch = next(line.split("=", 1)[1] for line in r.stdout.splitlines() if line.startswith("SCRATCH="))
                self.assertFalse(Path(scratch).exists())

        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                script = self.root / f"sig_{sig.name}.sh"
                script.write_text(
                    f". {self.header}\n"
                    "bun_dir=\nsdk_dir=\npwsh_dir=\nkgate_script_dir=\nstdlib_pycache_dir=\nci_owned_source_dir=\nwarm_pid=\nwarm_started=\n"
                    "ci_linux_register_traps\n"
                    "ci_linux_configure_pycache_env '1/3'\n"
                    "printf 'SCRATCH=%s\\n' \"$stdlib_pycache_dir\"\n"
                    "IFS= read -r unused\n",
                    encoding="utf-8",
                )
                proc = subprocess.Popen(
                    [SH, str(script)],
                    cwd=checkout,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(ext_tmp), "GITHUB_ACTIONS": "true"},
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    preexec_fn=lambda s=sig: signal.signal(s, signal.SIG_DFL),
                )
                try:
                    line = ""
                    for raw in proc.stdout:
                        if raw.startswith("SCRATCH="):
                            line = raw.strip()
                            break
                    self.assertTrue(line, "missing SCRATCH line")
                    scratch = line.split("=", 1)[1]
                    self.assertTrue(Path(scratch).is_dir())
                    proc.send_signal(sig)
                    rc = proc.wait(timeout=10)
                finally:
                    proc.stdin.close()
                    proc.stdout.close()
                    proc.stderr.close()
                self.assertEqual(rc, -sig)
                self.assertFalse(Path(scratch).exists(), f"{sig.name} trap must clean up {scratch}")

    def test_leg3_selector_pwsh_version_parser_and_real_helpers(self):
        for pool_shard, ci_shard, want_rc in (
            ("3/3", "", 0),
            ("", "", 0),
            ("1/3", "1/2", 1),
            ("2/3", "2/2", 1),
            ("1/3", "", 1),
            ("2/3", "", 1),
        ):
            with self.subTest(selector=(pool_shard, ci_shard)):
                r = self._run_header_sh(
                    f"ci_linux_needs_leg3_tools {pool_shard!r} {ci_shard!r}\n",
                    cwd=REPO,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                )
                self.assertEqual(r.returncode, want_rc, r.stdout + r.stderr)

        for raw_out, want_ok in (
            ("PowerShell 7.7.0", True),
            ("PowerShell 7.7.1", True),
            ("PowerShell 7.10.0", True),
            ("PowerShell 8.0.0", True),
            ("PowerShell 7.4.6", False),
            ("PowerShell 7.6.9", False),
            ("PowerShell 7.7.0-rc.1", False),
            ("PowerShell 7.7.0-preview.1", False),
            ("PowerShell 7.7.0.1", False),
            ("PowerShell 7.7", False),
            ("7.7.0", False),
            ("PowerShell invalid", False),
            ("PowerShell 7.7.0garbage", False),
            ("PowerShell 7.7.0 extra", False),
            ("", False),
        ):
            with self.subTest(raw_out=raw_out):
                r = self._run_header_sh(
                    f"_v=$(printf '%s\\n' {raw_out!r} | sed -n 's/^PowerShell //p' | head -n 1)\nci_linux_pwsh_version_ok \"$_v\"\n",
                    cwd=REPO,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                )
                self.assertEqual(r.returncode == 0, want_ok, r.stdout + r.stderr)

        def make_pwsh_server(tag, program_bytes=None):
            body = _real_tool_tarball(program_bytes)
            digest = hashlib.sha256(body).hexdigest()
            pin_file = self.root / f"pins_{tag}.txt"
            tar_name = f"pwsh-{tag}.tar.gz"
            url_path = f"/example/pwsh/releases/download/v7.7.0/{tar_name}"
            pin_file.write_text(f"pwsh v7.7.0 {_host_platform()} example/pwsh {tar_name} {digest} +pwsh\n", encoding="utf-8")
            srv = _ToolServer(body, url_path)
            self.addCleanup(srv.close)
            return pin_file, srv

        bad_pins, bad_server = make_pwsh_server("bad")
        rc_pins, rc_server = make_pwsh_server(
            "rc1",
            b"#!/bin/sh\nif [ \"${1:-}\" = --version ]; then echo 'PowerShell 7.7.0-rc.1'; fi\n",
        )
        valid_pins, valid_server = make_pwsh_server(
            "770",
            b"#!/bin/sh\nif [ \"${1:-}\" = --version ]; then echo 'PowerShell 7.7.0'; fi\n",
        )

        ext_tmp = self.root / "ext_tools_tmp"
        ext_tmp.mkdir()
        xdg = self.root / "xdg"
        xdg.mkdir()
        bindir = self._restricted_bin(name="bin_tools")

        cat_wrap_dir = self.root / "cat_wrap_bin"
        cat_wrap_dir.mkdir()
        cat_log = self.root / "cat.log"
        real_cat = shutil.which("cat")
        cat_wrapper = cat_wrap_dir / "cat"
        cat_wrapper.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$@" >> "$CAT_LOG"\nexec {shlex.quote(real_cat)} "$@"\n',
            encoding="utf-8",
        )
        cat_wrapper.chmod(0o755)

        chromium_dir = self.root / "chromium"
        chromium_dir.mkdir()
        chrome = chromium_dir / "chrome"
        shutil.copy2(shutil.which("true"), chrome)
        chrome.chmod(0o755)
        (chromium_dir / "resources.pak").write_bytes(b"pak")
        (chromium_dir / "icudtl.dat").write_bytes(b"dat")

        for pool_shard, ci_shard in (("1/3", "1/2"), ("2/3", "2/2")):
            for with_shx_env in (False, True):
                with self.subTest(skip_leg=(pool_shard, ci_shard), with_shx_env=with_shx_env):
                    cat_log.unlink(missing_ok=True)
                    before = valid_server.hits
                    env = {
                        "PATH": f"{cat_wrap_dir}:{bindir}",
                        "TMPDIR": str(ext_tmp),
                        "CI_TOOL_BASE_URL": valid_server.url,
                        "CI_TOOL_PINS": str(valid_pins),
                        "CI_TOOL_RETRY_DELAY": "0",
                        "CAT_LOG": str(cat_log),
                    }
                    if with_shx_env:
                        env["SHX_CHROMIUM"] = str(chrome)
                    r = self._run_header_sh(
                        "ci_linux_register_traps\n"
                        f"ci_linux_start_leg3_tools {pool_shard!r} {ci_shard!r}\n"
                        "printf 'WARM_PID=%s\\n' \"$warm_pid\"\n"
                        f"ci_linux_finish_leg3_tools {pool_shard!r} {ci_shard!r}\n",
                        cwd=REPO,
                        env=env,
                    )
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(valid_server.hits, before)
                    self.assertIn("WARM_PID=\n", r.stdout)
                    self.assertIn("pwsh and chromium warm skipped", r.stdout)
                    self.assertFalse(cat_log.exists(), "legs 1 and 2 must perform 0 warm-chromium reads")

        for pool_shard, ci_shard in (("3/3", ""), ("", "")):
            with self.subTest(owner_leg=(pool_shard, ci_shard), source="SHX_CHROMIUM"):
                cat_log.unlink(missing_ok=True)
                before = valid_server.hits
                r = self._run_header_sh(
                    "ci_linux_register_traps\n"
                    f"ci_linux_start_leg3_tools {pool_shard!r} {ci_shard!r}\n"
                    "printf 'PWSH_DIR=%s\\n' \"$pwsh_dir\"\n"
                    "printf 'WARM_PID=%s\\n' \"$warm_pid\"\n"
                    f"ci_linux_finish_leg3_tools {pool_shard!r} {ci_shard!r}\n",
                    cwd=REPO,
                    env={
                        "PATH": f"{cat_wrap_dir}:{bindir}",
                        "TMPDIR": str(ext_tmp),
                        "CI_TOOL_BASE_URL": valid_server.url,
                        "CI_TOOL_PINS": str(valid_pins),
                        "CI_TOOL_RETRY_DELAY": "0",
                        "SHX_CHROMIUM": str(chrome),
                        "CAT_LOG": str(cat_log),
                    },
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(valid_server.hits, before + 1)
                pwsh_dir_line = next(line for line in r.stdout.splitlines() if line.startswith("PWSH_DIR="))
                pwsh_dir_val = pwsh_dir_line.split("=", 1)[1]
                self.assertTrue(pwsh_dir_val)
                self.assertFalse(Path(pwsh_dir_val).exists(), "trap must clean up pwsh_dir")
                warm_pid_line = next(line for line in r.stdout.splitlines() if line.startswith("WARM_PID="))
                self.assertTrue(warm_pid_line.split("=", 1)[1], "warm-chromium.sh must launch in background")
                self.assertIn("[ci-linux] pwsh ready: 7.7.0", r.stdout)
                self.assertIn(f"[ci-linux] chromium ready: {chrome}", r.stdout)
                self.assertEqual(
                    sorted(cat_log.read_text(encoding="utf-8").splitlines()),
                    sorted([str(chrome), str(chromium_dir / "icudtl.dat"), str(chromium_dir / "resources.pak")]),
                )

        chrome_link_dir = self.root / "chrome_link_bin"
        chrome_link_dir.mkdir()
        (chrome_link_dir / "chromium").symlink_to(chrome)
        cat_log.unlink(missing_ok=True)
        before = valid_server.hits
        r_warm_path = self._run_header_sh(
            "ci_linux_register_traps\n"
            "ci_linux_start_leg3_tools '3/3' ''\n"
            "ci_linux_finish_leg3_tools '3/3' ''\n",
            cwd=REPO,
            env={
                "PATH": f"{chrome_link_dir}:{cat_wrap_dir}:{bindir}",
                "TMPDIR": str(ext_tmp),
                "CI_TOOL_BASE_URL": valid_server.url,
                "CI_TOOL_PINS": str(valid_pins),
                "CI_TOOL_RETRY_DELAY": "0",
                "CAT_LOG": str(cat_log),
            },
        )
        self.assertEqual(r_warm_path.returncode, 0, r_warm_path.stdout + r_warm_path.stderr)
        self.assertEqual(valid_server.hits, before + 1)
        self.assertIn(f"[ci-linux] chromium ready: {chrome}", r_warm_path.stdout)
        self.assertEqual(
            sorted(cat_log.read_text(encoding="utf-8").splitlines()),
            sorted([str(chrome), str(chromium_dir / "icudtl.dat"), str(chromium_dir / "resources.pak")]),
        )

        for label, pwsh_ver, want_hits in (("preinstalled-7.7.0", "7.7.0", 0), ("preinstalled-7.7.0-rc.1", "7.7.0-rc.1", 1)):
            with self.subTest(case=label):
                pre_dir = self.root / f"pre_{label}"
                pre_dir.mkdir()
                pre_pwsh = pre_dir / "pwsh"
                pre_pwsh.write_text(f"#!/bin/sh\nif [ \"${{1:-}}\" = --version ]; then echo 'PowerShell {pwsh_ver}'; fi\n", encoding="utf-8")
                pre_pwsh.chmod(0o755)
                before = valid_server.hits
                r = self._run_header_sh(
                    "ci_linux_register_traps\n"
                    "ci_linux_start_leg3_tools '3/3' ''\n"
                    "printf 'PWSH_DIR=%s\\n' \"$pwsh_dir\"\n"
                    "ci_linux_finish_leg3_tools '3/3' ''\n",
                    cwd=REPO,
                    env={
                        "PATH": f"{pre_dir}:{bindir}",
                        "TMPDIR": str(ext_tmp),
                        "CI_TOOL_BASE_URL": valid_server.url,
                        "CI_TOOL_PINS": str(valid_pins),
                        "CI_TOOL_RETRY_DELAY": "0",
                        "SHX_CHROMIUM": str(chrome),
                    },
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(valid_server.hits - before, want_hits)
                self.assertIn("[ci-linux] pwsh ready: 7.7.0", r.stdout)

        empty_pins = self.root / "empty_pins.txt"
        empty_pins.write_text("# empty\n", encoding="utf-8")
        for target_mode, pool_val, wf_val in (("helper-3/3", "3/3", ""), ("helper-unsharded", "", ""), ("direct-3/3", "3/3", ""), ("direct-unsharded", "", "")):
            with self.subTest(case="install-tool-fails", target=target_mode):
                env = {
                    "PATH": str(bindir),
                    "TMPDIR": str(ext_tmp),
                    "XDG_RUNTIME_DIR": str(xdg),
                    "CI_TOOL_PINS": str(empty_pins),
                }
                if target_mode.startswith("helper-"):
                    r = self._run_header_sh(
                        "ci_linux_register_traps\n"
                        f"ci_linux_start_leg3_tools {pool_val!r} {wf_val!r}\n"
                        f"ci_linux_finish_leg3_tools {pool_val!r} {wf_val!r}\n",
                        cwd=REPO,
                        env=env,
                    )
                else:
                    if pool_val:
                        env["CI_POOL_SHARD"] = pool_val
                    r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("[ci-linux] ERROR:", r.stderr)
                self.assertFalse(any(p.name.startswith("ci-linux-") for p in ext_tmp.iterdir()))

        for ver_label, pin_file, srv in (("true-binary", bad_pins, bad_server), ("rc1-binary", rc_pins, rc_server)):
            for target_mode, pool_val, wf_val in (("helper-3/3", "3/3", ""), ("helper-unsharded", "", ""), ("direct-3/3", "3/3", ""), ("direct-unsharded", "", "")):
                with self.subTest(case=f"installed-binary-not-pwsh-7.7-{ver_label}", target=target_mode):
                    before = srv.hits
                    env = {
                        "PATH": str(bindir),
                        "TMPDIR": str(ext_tmp),
                        "XDG_RUNTIME_DIR": str(xdg),
                        "CI_TOOL_BASE_URL": srv.url,
                        "CI_TOOL_PINS": str(pin_file),
                        "CI_TOOL_RETRY_DELAY": "0",
                    }
                    if target_mode.startswith("helper-"):
                        r = self._run_header_sh(
                            "ci_linux_register_traps\n"
                            f"ci_linux_start_leg3_tools {pool_val!r} {wf_val!r}\n"
                            f"ci_linux_finish_leg3_tools {pool_val!r} {wf_val!r}\n",
                            cwd=REPO,
                            env=env,
                        )
                    else:
                        if pool_val:
                            env["CI_POOL_SHARD"] = pool_val
                        r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertGreaterEqual(srv.hits - before, 1)
                    self.assertIn("[ci-linux] ERROR: pwsh", r.stderr)
                    self.assertFalse(any(p.name.startswith("ci-linux-") for p in ext_tmp.iterdir()))

        nonexec_chrome = self.root / "nonexec_chrome"
        nonexec_chrome.write_bytes(b"not-exec\n")
        nonexec_chrome.chmod(0o644)
        missing_chrome = self.root / "does_not_exist_chrome"
        for label, extra_env, want_err in (
            ("missing-chromium", {}, "[ci-linux] ERROR: no Chromium executable resolved"),
            ("nonexec-chromium", {"SHX_CHROMIUM": str(nonexec_chrome)}, "[ci-linux] ERROR: resolved Chromium executable is missing or not executable"),
            ("warm-chromium-fails", {"SHX_CHROMIUM": str(missing_chrome)}, "[ci-linux] ERROR: warm-chromium.sh failed"),
        ):
            for target_mode, pool_val, wf_val in (("helper-3/3", "3/3", ""), ("helper-unsharded", "", ""), ("direct-3/3", "3/3", "")):
                with self.subTest(case=label, target=target_mode):
                    env = {
                        "PATH": str(bindir),
                        "TMPDIR": str(ext_tmp),
                        "XDG_RUNTIME_DIR": str(xdg),
                        "CI_TOOL_BASE_URL": valid_server.url,
                        "CI_TOOL_PINS": str(valid_pins),
                        "CI_TOOL_RETRY_DELAY": "0",
                        **extra_env,
                    }
                    if target_mode.startswith("helper-"):
                        r = self._run_header_sh(
                            "ci_linux_register_traps\n"
                            f"ci_linux_start_leg3_tools {pool_val!r} {wf_val!r}\n"
                            f"ci_linux_finish_leg3_tools {pool_val!r} {wf_val!r}\n",
                            cwd=REPO,
                            env=env,
                        )
                    else:
                        env["CI_POOL_SHARD"] = pool_val
                        r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertIn(want_err, r.stderr)
                    self.assertFalse(any(p.name.startswith("ci-linux-") for p in ext_tmp.iterdir()))


if __name__ == "__main__":
    unittest.main()
