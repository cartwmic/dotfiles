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
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RUNNER = REPO / "scripts" / "ci-par.py"
CI_LINUX = REPO / "scripts" / "ci-linux.sh"
STAND_INS = REPO / "scripts" / "ci-package-stand-ins.sh"
PACKAGE_COMMANDS = {"zsh", "lsof", "rsync", "sshd", "bwrap"}   # what the apt packages in ci.yml put on PATH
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

    def test_unlock_runs_after_the_pool_once_and_still_fails_the_check(self):
        unlock = "tests/omarchy-remote-unlock"
        (self.root / unlock).mkdir(parents=True)
        marker = self.root / "finished"
        (self.root / "good/test_good.py").write_text(
            f"from pathlib import Path\n{PASS}        Path({str(marker)!r}).touch()\n")
        (self.root / unlock / "test_unlock.py").write_text(
            f"from pathlib import Path\n{PASS}        self.assertTrue(Path({str(marker)!r}).exists())\n"
            "        self.fail('unlock ran after the pool')\n")
        rc, out = self.run_runner(unlock, "good", "many")
        self.assertEqual(rc, 1, out)
        self.assertIn("AssertionError: unlock ran after the pool", out)
        self.assertEqual(out.count(f"FAIL {unlock} ("), 1, out)
        self.assertIn("FAIL many (", out)
        self.assertIn(f"{unlock}: 1 ran, 0 skipped", out)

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

    def test_the_ids_run_are_the_planned_ones_not_those_of_an_echoed_child_run(self):
        mod = load_runner()
        echoed = ("test_a (test_x.T.test_a) ... test_inner (test_child.C.test_inner) ... ok\ntest_inner (test_child.C.test_inner) ... ok\n"
                  "test_a (test_x.T.test_a) ... ok\nok\ntest_b (test_x.T.test_b)\nIts docstring. ... ok\n")
        self.assertEqual(mod.ids_run(echoed, ["test_x.T.test_a", "test_x.T.test_b", "test_x.T.test_never_started"]), ["test_x.T.test_a", "test_x.T.test_b"])

    def test_every_kind_of_suite_prints_its_own_ids_and_not_those_of_a_child_run(self):
        (self.root / "nested").mkdir()
        (self.root / "nested" / "test_n.py").write_text(
            "import unittest\nclass N(unittest.TestCase):\n    def test_n(self):\n        print('\\ntest_inner (test_child.C.test_inner) ... ok')\n")
        for args in (["nested"], ["--per-test", "nested"], ["--split", "2", "nested"], ["--shards", "2", "nested"]):
            with self.subTest(args):
                rc, out = self.run_runner(*args)
                self.assertEqual(rc, 0, out)
                self.assertEqual([line.split(": ")[1] for line in out.splitlines() if line.startswith("ids run ")], ["test_n.N.test_n"], out)

    def test_a_second_shards_argument_is_refused(self):
        r = subprocess.run([sys.executable, str(RUNNER), "--shards", "2", "good", "--shards", "2", "many"], cwd=self.root, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("--shards takes one folder, not 2: good many", r.stderr)

    def test_a_folder_in_two_split_arguments_is_refused(self):
        r = subprocess.run([sys.executable, str(RUNNER), "--split", "2", "good", "--split", "3", "good:test_g*.py"], cwd=self.root, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertIn("--split names a folder twice", r.stderr)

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
        self.mod = load_runner()
        self.base = min(self.mod.os.cpu_count() or 1, len(os.sched_getaffinity(0)))

    def tearDown(self):
        self.tmp.cleanup()

    # The tests pass an empty environment, because kgate's fallback command sets CI_PAR_JOBS.
    def cpu_max(self, text):
        Path(self.cg, "cpu.max").write_text(text)

    def test_a_cgroup_v2_quota_below_the_cpu_count_caps_the_pool(self):
        self.cpu_max("100000 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg, {}), 1)

    def test_a_fractional_quota_rounds_up(self):
        self.cpu_max("150000 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg, {}), min(2, self.base))

    def test_a_quota_above_the_cpu_count_does_not_raise_it(self):
        self.cpu_max("%d 100000\n" % (self.base * 100000 * 4))
        self.assertEqual(self.mod.available_cpus(self.cg, {}), self.base)

    def test_max_means_no_cap(self):
        self.cpu_max("max 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg, {}), self.base)

    def test_cgroup_v1_quota(self):
        (Path(self.cg) / "cpu").mkdir()
        (Path(self.cg) / "cpu/cpu.cfs_quota_us").write_text("100000\n")
        (Path(self.cg) / "cpu/cpu.cfs_period_us").write_text("100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg, {}), 1)

    def test_no_cgroup_files_falls_back_to_the_cpu_count(self):
        self.assertEqual(self.mod.available_cpus(self.cg, {}), self.base)

    def test_ci_par_jobs_wins_over_the_computed_cap(self):
        self.cpu_max("100000 100000\n")
        self.assertEqual(self.mod.available_cpus(self.cg, {"CI_PAR_JOBS": "7"}), 7)

    def test_a_bad_ci_par_jobs_is_ignored(self):
        self.cpu_max("100000 100000\n")
        for bad in ("0", "-2", "x", ""):
            self.assertEqual(self.mod.available_cpus(self.cg, {"CI_PAR_JOBS": bad}), 1, bad)

    def test_the_pool_uses_it(self):
        self.assertEqual(self.mod.SUITE_PROCESSES, self.mod.available_cpus())

    def test_ci_par_jobs_in_the_real_environment_sets_the_pool_of_a_run(self):
        Path(self.cg, "suite").mkdir()
        Path(self.cg, "suite", "test_s.py").write_text("import unittest\nclass S(unittest.TestCase):\n    def test_s(self): pass\n")
        jobs = self.base + 1   # more than the computed number can be
        r = subprocess.run([sys.executable, str(RUNNER), "suite"], cwd=self.cg, env={**os.environ, "CI_PAR_JOBS": str(jobs)},
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(f"1 suites ({jobs} at a time)", r.stdout)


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


class LinuxPoolsTest(unittest.TestCase):
    def test_multi_page_browser_check_starts_alone_without_losing_other_ids(self):
        mod = load_runner()
        ids = ["a", "b", mod.PAGE_LOAD_TEST, "c", "d"]
        self.assertEqual(mod.fresh_parts(ids, 4), [[mod.PAGE_LOAD_TEST], ["a", "d"], ["b"], ["c"]])
        self.assertEqual(mod.fresh_parts(ids, 1), [ids])
        self.assertEqual(mod.fresh_parts(["a", "b", "c"], 2), [["a", "c"], ["b"]])

    def test_partition_pins_tool_suites_and_deals_the_remaining_work_once(self):
        mod = load_runner()
        pinned = [s for suites in mod.DEDICATED.values() for s in suites]
        names = [mod.SHARD_DIR, *pinned, "a", "b", "c", "d", "e"]
        pools = mod.linux_pools(names)
        self.assertCountEqual([s for group in pools.values() for s in group], names[1:])
        self.assertEqual(pools[1], [])
        self.assertEqual(pools[3], ["tests/shx"])
        self.assertIn("tests/agent-desktop", pools[7])
        self.assertIn("tests/t3-nightly", pools[mod.PACKAGE_LEG])
        self.assertIn("tests/ci-par", pools[6])
        self.assertIn("tests/running-a-design-trial", pools[8])
        self.assertEqual(pools[9], [*mod.DEDICATED[9], "a", "d"])
        many = [mod.SHARD_DIR, *pinned, *[f"s{i}" for i in range(10)]]
        many_pools = mod.linux_pools(many)
        self.assertCountEqual([s for group in many_pools.values() for s in group], many[1:])
        self.assertEqual(many_pools[6], [*mod.DEDICATED[6], "s9"])
        self.assertEqual(many_pools[9], [*mod.DEDICATED[9], "s0", "s3", "s6"])
        self.assertEqual(many_pools[10], ["s1", "s4", "s7"])
        self.assertEqual(many_pools[11], ["s2", "s8"])
        self.assertEqual(many_pools[4], [*mod.DEDICATED[4], "s5"])
        self.assertEqual(len(mod.WORKFLOW_LEGS), 4)
        self.assertCountEqual(mod.WORKFLOW_LEGS.values(), list(range(1, len(mod.WORKFLOW_LEGS) + 1)))
        self.assertEqual(set(mod.WORKFLOW_BASE_LOADS), set(mod.WORKFLOW_LEGS.values()))
        for bad in (names[1:], names + ["a"], names + [mod.SHARD_DIR], names[:1]):
            with self.assertRaises(ValueError):
                mod.linux_pools(bad)

    def test_a_suite_or_split_part_on_no_leg_or_on_two_is_refused(self):
        mod = load_runner()
        names = [mod.SHARD_DIR, *[s for suites in mod.DEDICATED.values() for s in suites], "a", "b"]
        mod.linux_pools(names)
        n, d, parts = mod.SHARDED[8]
        _, _, others = mod.SHARDED[3]
        tables = {"dedicated": mod.DEDICATED, "sharded": mod.SHARDED, "workflow": mod.WORKFLOW_LEGS, "pooled_shards": mod.POOLED_SHARDS}
        for name, table, rows in (
            ("browser part on group 12", "sharded", {3: (n, d, others[:-1]), 12: (n, d, others[-1:])}),
            ("browser part on group 1", "sharded", {3: (n, d, others[:-1]), 1: (n, d, others[-1:])}),
            ("the same part twice on one group", "sharded", {8: (n, d, (1, 1))}),
            ("suite on group 12", "dedicated", {2: (), 12: mod.DEDICATED[2]}),
            ("suite on group 1", "dedicated", {2: (), 1: mod.DEDICATED[2]}),
            ("workflow half on group 12", "workflow", {12: 1}),
            ("workflow shard duplicated", "workflow", {4: 1, 2: 2, 3: 2, 8: 4}),
            ("workflow shard missing", "workflow", {4: 1, 2: 2, 3: 3, 8: 5}),
            ("split suite that no group owns", "dedicated", {5: ("tests/run-and-wake",)}),
            ("part on no leg", "sharded", {3: (n, d, others[:-1])}),
            ("group with no part", "sharded", {8: (n, d, ()), 3: (n, d, (1, *others))}),
            ("split suite pinned to a group with no part of it", "dedicated", {5: ("tests/run-and-wake",), 11: ("tests/agent-check",)}),
            ("part on two legs", "sharded", {8: (n, d, (1, 2))}),
            ("legs disagree on the number of parts", "sharded", {8: (n + 1, d, parts)}),
            ("suite on two legs", "dedicated", {4: ("tests/release-skills", "tests/shx")}),
            ("suite that the list lacks", "dedicated", {4: ("tests/release-skills", "tests/gone")}),
            ("pooled shard on group 1", "pooled_shards", {mod.TEXT_GATE_DIR: (2, {1: (1,), 9: (2,)})}),
            ("pooled shard missing part", "pooled_shards", {mod.TEXT_GATE_DIR: (6, {9: (1, 4, 5), 10: (2, 3)})}),
            ("pooled shard duplicate part", "pooled_shards", {mod.TEXT_GATE_DIR: (6, {9: (1, 4, 5), 10: (1, 2, 3, 6)})}),
            ("pooled shard not dedicated", "dedicated", {9: ()}),
        ):
            with self.subTest(name), self.assertRaises(ValueError):
                mod.linux_pools(names, **{**tables, table: {**tables[table], **rows}})

    def test_a_suite_given_twice_is_refused_with_a_flag_or_without(self):
        mod = load_runner()
        names = [mod.SHARD_DIR, *[s for suites in mod.DEDICATED.values() for s in suites], "a", "b:test_1.py", "b:test_2.py"]
        mod.linux_pools(names, ["c", "d"])
        for flagged, extra in (["tests/rules"], []), (["c", "c"], []), (["b"], []), (["a:test_1.py"], []), ([], ["a"]), ([], ["b"]), ([], ["b:test_1.py"]):
            with self.subTest(flagged=flagged, extra=extra), self.assertRaisesRegex(ValueError, "given more than once"):
                mod.linux_pools([*names, *extra], flagged)

    def test_a_split_that_loses_or_repeats_a_test_is_refused(self):
        mod = load_runner()
        ids = ["a", "c", "d"]
        mod.check_parts(ids, mod.fresh_parts(ids, 2), 2)
        mod.check_parts(ids, mod.fresh_parts(ids, 5), 5)   # fewer tests than parts: the last parts are empty
        for name, parts in (("loses one", [["a"], ["c"]]), ("repeats one", [["a", "d"], ["c", "a"]]), ("another test in place of one", [["b", "d"], ["c"]]),
                            ("a part too many, which no leg runs", [["a"], ["c"], ["d"]]), ("a part too few", [["a", "c", "d"]])):
            with self.subTest(name), self.assertRaisesRegex(RuntimeError, "not 2 parts with each of the 3 tests"):
                mod.check_parts(ids, parts, 2)

    def test_every_place_that_writes_the_number_of_legs_agrees(self):
        mod = load_runner()
        spec = importlib.util.spec_from_file_location("ci_reuse", REPO / "scripts/ci-reuse.py")
        reuse = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reuse)
        self.assertEqual([j for j in reuse.REQUIRED_JOBS if j.startswith("linux-")], [f"linux-{n}" for n in range(1, mod.LINUX_LEGS + 1)])
        readme = (REPO / "README.md").read_text()
        self.assertIn(f" {mod.LINUX_LEGS} Linux runners and one macOS runner", readme)
        self.assertIn(f"all {mod.LINUX_LEGS + 1} runners passed", readme)
        for path in (CI_LINUX, REPO / ".github/workflows/ci.yml"):   # a leg written as N/M: `5/11)`
            code = "\n".join(line for line in path.read_text().splitlines() if not line.lstrip().startswith("#"))
            for leg, count in re.findall(r"(?<![\w/.])(\d+)/(\d+)(?![\w/.])", code):
                self.assertEqual(int(count), mod.LINUX_LEGS, f"{path.name}: {leg}/{count}")

    def test_the_package_leg_is_the_one_that_installs_and_checks_them(self):
        mod = load_runner()
        workflow = (REPO / ".github/workflows/ci.yml").read_text()
        steps = workflow.split("\n  tests:\n")[1].split("\n  mise-tests:\n")[0].split("\n      - ")
        where = lambda command: next(i for i, step in enumerate(steps) if f"\n        run: {command}\n" in f"{step}\n")
        put, tests, check = (where(command) for command in ("scripts/ci-package-stand-ins.sh install",
                             "mkdir -p /dev/shm/ci-tmp && TMPDIR=/dev/shm/ci-tmp scripts/ci-linux.sh", "scripts/ci-package-stand-ins.sh check"))
        self.assertTrue(put < tests < check, (put, tests, check))
        self.assertIn(f"        if: ${{{{ matrix.shard != {mod.PACKAGE_LEG} }}}}\n", steps[put])
        self.assertIn(f"        if: ${{{{ !cancelled() && matrix.shard != {mod.PACKAGE_LEG} }}}}\n", steps[check])   # after a failed test too
        installs = next(step for step in steps if "apt-get install" in step)
        self.assertEqual(workflow.count("apt-get install"), 1)
        self.assertIn(f"if: ${{{{ matrix.shard == {mod.PACKAGE_LEG} }}}}\n", installs)
        self.assertLessEqual({"zsh", "lsof", "rsync", "openssh-server", "bubblewrap"}, set(installs.split("apt-get install")[1].split()))
        needed = re.search(rf"^\s*{mod.PACKAGE_LEG}/\*\)\s*tools=(['\"])(.*?)\1", CI_LINUX.read_text(), re.M).group(2)
        self.assertLessEqual(PACKAGE_COMMANDS, set(needed.split()))

    def test_split_ordinary_specs_on_real_ci_linux_manifest(self):
        mod = load_runner()
        repo = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location("runlist", repo / "dot_local" / "share" / "test-ledger" / "runlist.py")
        runlist = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runlist)
        text = (repo / "scripts" / "ci-linux.sh").read_text(encoding="utf-8")
        block = re.search(r"python3 scripts/ci-par\.py(.*?)\|\| status=1", runlist.uncommented(text).replace("\\\n", " "), re.S).group(1)
        words = [w.strip("'\"") for w in block.split()]
        args = mod.arg_parser().parse_args(words)
        flagged, ordinary = mod.flagged_suites(args), [s for s in args.suites if s != mod.SHARD_DIR]
        self.assertEqual(len(args.shards), 1)
        specs = runlist.par_suites(words)
        self.assertCountEqual([*flagged, *args.suites], specs)
        spec = importlib.util.spec_from_file_location("check_ci_coverage", repo / "scripts" / "check-ci-coverage.py")
        coverage = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(coverage)

        def files_twice(specs):
            seen = Counter(f for d, _, pattern in (s.partition(":") for s in specs) for f in coverage.discover(repo, d, pattern or "test*.py"))
            return sorted(f for f, times in seen.items() if times > 1)

        self.assertEqual(files_twice(specs), [])
        self.assertEqual(files_twice([*specs, "dot_local/share/session-recap:test_timezone.py"]), ["dot_local/share/session-recap/test_timezone.py"])
        pools = mod.linux_pools(args.suites, flagged)
        self.assertCountEqual([s for group in pools.values() for s in group], ordinary)
        self.assertTrue(all(pools[n] for n in pools if n != 1))
        self.assertIn("tests/kgate-split", pools[4])
        self.assertIn("tests/harness-parity", pools[11])
        self.assertIn("tests/shx", pools[3])
        self.assertIn("tests/agent-desktop", pools[7])
        self.assertIn("tests/t3-nightly", pools[mod.PACKAGE_LEG])
        # A test that looks for mise skips without it, and only the leg of MISE_SUITES has it.
        # These three need more than mise itself: a gh or a Claude Code that mise installed.
        elsewhere = [s for n, group in pools.items() if n != mod.PACKAGE_LEG for s in group] + flagged
        looks = {f for s in elsewhere for d, _, pattern in [s.partition(":")] for f in coverage.discover(repo, d, pattern or "test*.py")
                 if re.search(r"""which\(["']mise["']\)""", (repo / f).read_text(encoding="utf-8"))}
        self.assertEqual(looks, {"tests/leak-guard/test_gh_path.py", "tests/shx/test_thread_header.py", "tests/t3-hub/test_fizzy_grove_binary.py"})
        self.assertLessEqual(set(mod.MISE_SUITES), set(pools[mod.PACKAGE_LEG]))
        self.assertLess(ordinary.index("dot_local/share/agent-alert/tests:test_core.py"),
                        ordinary.index("dot_local/share/agent-alert/tests:test_doorbell.py"))

    def test_every_pool_has_a_required_matrix_job_and_timing_is_advisory(self):
        mod = load_runner()
        workflow = (REPO / ".github/workflows/ci.yml").read_text()
        linux = workflow.split("\n  tests:\n")[1].split("\n  mise-tests:\n")[0]
        self.assertIn(f"shard: {list(range(1, mod.LINUX_LEGS + 1))}", linux)
        self.assertIn("CI_POOL_SHARD: ${{ matrix.shard }}/${{ strategy.job-total }}", linux)
        self.assertIn("fail-fast: false", linux)
        self.assertIn("openssh-server bubblewrap", linux)
        self.assertNotIn("CI_RECONCILE_SHARDS", workflow)
        self.assertNotIn("suite-time-budget", workflow)
        self.assertIn("GITHUB_STEP_SUMMARY", workflow)
        self.assertIn("continue-on-error: true", workflow.split("Report elapsed time")[1].split("Check required results")[0])


class ShardedPoolEndToEndTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mod = load_runner()
        self.marks = self.root / "marks.log"
        self.ev_dir = self.root / "ev"
        self.ev_dir.mkdir()
        self.pinned = [s for group in self.mod.DEDICATED.values() for s in group]
        self._build_fixture_repo()

    def tearDown(self):
        self.tmp.cleanup()

    def _write_suite(self, rel, filename, body):
        d = self.root / rel
        d.mkdir(parents=True, exist_ok=True)
        (d / filename).write_text(textwrap.dedent(body), encoding="utf-8")

    def _build_fixture_repo(self, crash_fails=False, ord_fail=None, ord_empty=None, split_fail=False):
        wf_body_crash = (
            "self.fail('crash-shard2-fail')" if crash_fails else "pass"
        )
        self._write_suite(
            "tests/t3-workflows",
            "test_t3_workflows_gate_and_watchdog.py",
            f"""\
            import unittest
            class T3WorkflowsTests(unittest.TestCase):
                def test_watchdog_is_crash_aware_and_logs_every_scan_first(self):
                    {wf_body_crash}
                def test_gate_other(self):
                    pass
            """,
        )
        self._write_suite("tests/t3-workflows", "test_vouch_workflow.py",
                          "import unittest\nclass VouchWorkflow(unittest.TestCase):\n    def test_vouch_ok(self): pass\n")
        self._write_suite("tests/t3-workflows", "test_bars.py", "import unittest\nclass B(unittest.TestCase):\n    def test_b(self): pass\n")
        land_methods = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(os.environ.get('LEG_TAG', '') + ':land_{i:02d}\\n')\n"
            for i in range(self.mod.LAND_GROUPS)
        )
        self._write_suite("tests/t3-workflows", self.mod.LAND_FILE, f"import os, unittest\nclass Land(unittest.TestCase):\n{land_methods}")
        for name in ("ord1", "ord2", "ord3", "ord4", *self.pinned):
            folder, _, one_file = name.partition(":")   # FOLDER:FILE runs only that file
            test_file = one_file or f"test_{Path(name).name.replace('-', '_')}.py"
            if name == ord_empty:
                self._write_suite(folder, test_file, "import unittest\n")
            else:
                fail_line = f"self.fail('marker-{name}-fail')" if name == ord_fail else "pass"
                self._write_suite(
                    folder,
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
        module, cls, method = self.mod.PAGE_LOAD_TEST.split(".")
        self._write_suite(
            self.mod.BROWSER_DIR,
            f"{module}.py",
            f"""\
            import os, unittest
            class {cls}(unittest.TestCase):
                def {method}(self):
                    with open(os.environ['MARKS'], 'a') as fh:
                        fh.write(os.environ.get('LEG_TAG', '') + ':page-load\\n')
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

    def _run_ci_par(self, args, extra_env, cwd=None):
        env = {k: v for k, v in os.environ.items() if k != "CI_POOL_SHARD"}
        env.update({"MARKS": str(self.marks), "GITHUB_RUN_ID": "99", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "deadbeef"})
        env.update(extra_env)
        scripts = self.root / "scripts"
        scripts.mkdir(exist_ok=True)
        for script in ("ci-par.py", "ci-par-suites.py", "ci-par-fork.py"):
            shutil.copyfile(RUNNER.with_name(script), scripts / script)
        cwd = cwd or self.root
        r = subprocess.run([sys.executable, os.path.relpath(scripts / RUNNER.name, cwd), *args],
                           cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout + r.stderr

    def test_native_launch_keeps_crash_first_and_runs_the_retained_suites_in_weight_order(self):
        (self.root / self.mod.SHARD_DIR / self.mod.LAND_FILE).unlink()
        self._assert_native_launch({
            1: ["test_decision.Order.test_card", "test_coordinator_clear.Order.test_clear", "test_bars.B.test_b"],
            2: [self.mod.CRASH_ID, "test_vouch_workflow.VouchWorkflow.test_vouch_ok",
                "test_t3_workflows_gate_and_watchdog.T3WorkflowsTests.test_gate_other"],
        })

    def _assert_native_launch(self, expected):
        modules = {}
        for tid in [*expected[1], *expected[2]]:
            module, cls, method = tid.split(".")
            modules.setdefault(module, {}).setdefault(cls, []).append(method)
        for module, classes in modules.items():
            lines = ["import os, unittest"]
            for cls, methods in classes.items():
                lines.append(f"class {cls}(unittest.TestCase):")
                for method in methods:
                    lines.extend([f"    def {method}(self):",
                                  "        with open(os.environ['MARKS'], 'a') as f:",
                                  "            print(self.id(), file=f)"])
            self._write_suite(self.mod.SHARD_DIR, module + ".py", "\n".join(lines) + "\n")

        for n, ids in expected.items():
            with self.subTest(worker=n):
                self.marks.write_text("")
                rc, output = self._run_ci_par(["--change-shard", f"{n}/2", self.mod.SHARD_DIR], {"CI_PAR_JOBS": "1"})
                self.assertEqual(rc, 0, output)
                report = json.loads(output.splitlines()[0].removeprefix("CI-SHARD "))
                self.assertEqual(report["assigned"], sorted(ids))
                self.assertEqual(report["excluded"], [])
                self.assertEqual(report["executed"], [[tid, "ok"] for tid in sorted(ids)])
                self.assertEqual(self.marks.read_text().splitlines(), ids)

    def leg(self, n, **env):
        args = ["--per-test", "sp_pt", "--split", "2", "sp_split", "--shards", "2", "sp_shards",
                self.mod.SHARD_DIR, "ord1", "ord2", "ord3", "ord4", *self.pinned]
        return self._run_ci_par(args, {"CI_POOL_SHARD": f"{n}/{self.mod.LINUX_LEGS}", "LEG_TAG": str(n), **env})

    def test_hosted_parity_runs_each_case_once_with_parallel_hooks(self):
        parity = "tests/harness-parity"
        self._write_suite(parity, "test_hooks.py", """\
            import os, unittest
            class Hooks(unittest.TestCase):
                def record(self):
                    self.assertEqual(os.environ["KGATE_PARITY_WORKERS"], "2")
                    with open(os.environ["MARKS"], "a") as marks:
                        print(self.id(), file=marks)
                def test_first(self): self.record()
                def test_second(self): self.record()
        """)
        args = [self.mod.SHARD_DIR, *self.pinned, "ord1", "ord2", parity]
        rc, output = self._run_ci_par(args, {"CI_POOL_SHARD": "11/11", "CI_PAR_JOBS": "2", "KGATE_WIDE_POOL": ""})
        self.assertEqual(rc, 0, output)
        self.assertIn("tests/harness-parity: 2 ran, 0 skipped", output)
        self.assertCountEqual(self.marks.read_text().splitlines(), ["test_hooks.Hooks.test_first", "test_hooks.Hooks.test_second"])

    def test_matrix_runs_all_test_groups_exactly_once_including_failed_only_reruns(self):
        for n in range(1, self.mod.LINUX_LEGS + 1):
            rc, out = self.leg(n)
            self.assertEqual(rc, 0, out)
            if n in self.mod.WORKFLOW_LEGS:
                self.assertIn(f"workflow shard {self.mod.WORKFLOW_LEGS[n]}/{len(self.mod.WORKFLOW_LEGS)}:", out)
                self.assertIn("ids verified", out)
        marks = self.marks.read_text().splitlines()
        self.assertCountEqual([row.split(":", 1)[1] for row in marks], [
            *self.pinned, "page-load", "ord1", "ord2", "ord3", "ord4",
            *(f"land_{i:02d}" for i in range(self.mod.LAND_GROUPS)),
            "sp_pt_x", "sp_pt_y", "sp_split_1", "sp_split_2", "sp_shards_a", "sp_shards_b", "sp_shards_c"])
        self.assertEqual({int(row.split(":", 1)[0]) for row in marks if ":land_" in row}, set(self.mod.WORKFLOW_LEGS))
        self.assertTrue(all(row.startswith("1:") for row in marks if ":sp_" in row))
        self.assertIn("7:tests/agent-desktop", marks)
        self.assertIn("3:tests/shx", marks)
        self.assertIn("8:page-load", marks)
        self.assertIn("3:" + self.mod.BROWSER_DIR, marks)
        self.assertFalse(list(self.ev_dir.iterdir()))

    def stand_ins(self, mode, github="true"):
        """scripts/ci-package-stand-ins.sh with a `sudo` that installs under self.root in place of /."""
        sudo = self.root / "fake" / "sudo"
        sudo.parent.mkdir(exist_ok=True)
        sudo.write_text(f'#!/bin/sh\n[ $# = 5 ] && exec "$1" -D "$2" "$3" "$4" "{self.root}$5"\n')
        sudo.chmod(0o755)
        r = subprocess.run([str(STAND_INS), mode], capture_output=True, text=True, timeout=60,
                           env={"PATH": f"{sudo.parent}:/usr/bin:/bin", "GITHUB_ACTIONS": github, "CI_PACKAGE_CALLS": str(self.root / "calls")})
        return r.returncode, r.stdout + r.stderr

    def test_a_call_to_a_system_package_is_recorded_whatever_the_callers_path_and_fails_the_check(self):
        """A test that would skip without the command, ignores the failure, has its own PATH, or names the command by its full path is still recorded, with its suite and without its arguments."""
        # The stand-in looks for the suite in the stdout of every process above it. Inside another ci-par run this process's stdout names the outer suite.
        sys.stdout.flush()
        stdout = os.dup(1)
        self.addCleanup(os.close, stdout)
        self.addCleanup(os.dup2, stdout, 1)
        with open(os.devnull, "w") as null:
            os.dup2(null.fileno(), 1)
        self.assertEqual(self.stand_ins("install", github="")[0], 2)
        self.assertFalse((self.root / "usr").exists())
        self.assertEqual(self.stand_ins("install"), (0, ""))
        installed = [p for p in (self.root / "usr").rglob("*") if p.is_file()]
        self.assertEqual({p.name for p in installed}, PACKAGE_COMMANDS)
        self.assertEqual(self.stand_ins("check"), (0, ""))
        zsh, calls = self.root / "usr/bin/zsh", self.root / "calls"
        body = f"""\
            import shutil, subprocess, unittest
            @unittest.skipUnless((shutil.which("zsh") or "").startswith("{self.root}"), "zsh is not installed")
            class Z(unittest.TestCase):
                def test_ignores_the_failure(self):
                    subprocess.run(["zsh", "-c", "secret"], capture_output=True)
                def test_own_path(self):
                    subprocess.run(["zsh", "-c", "secret"], capture_output=True, cwd="/", env={{"PATH": "{zsh.parent}", "CI_PACKAGE_CALLS": "{calls}"}})
                def test_full_path(self):
                    subprocess.run(["{zsh}", "-c", "secret"], capture_output=True, cwd="/", env={{"CI_PACKAGE_CALLS": "{calls}"}})
        """
        self._write_suite("ord1", "test_pkg.py", body)
        self._write_suite(self.mod.BROWSER_DIR, "test_pkg.py", body)
        for n, suite in ((9, "ord1"), (3, self.mod.BROWSER_DIR)):   # an ordinary suite and a split one
            rc, out = self.leg(n, PATH=f"{zsh.parent}:{os.environ['PATH']}", CI_PACKAGE_CALLS=str(calls))
            self.assertEqual(rc, 0, out)   # the tests ran and ignored the failure, so only the check below can fail the group
            self.assertIn(f"  {suite}: 4 ran, 0 skipped", out)
        subprocess.run([zsh, "-c", "secret"], cwd="/", env={"CI_PACKAGE_CALLS": str(calls)}, capture_output=True)   # outside ci-par, as a Node test is
        rc, out = self.stand_ins("check")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL system-packages", out)
        self.assertRegex(out, r"(?m)^ +3 zsh called by ord1$")
        self.assertRegex(out, rf"(?m)^ +3 zsh called by {self.mod.BROWSER_DIR}$")
        self.assertEqual(len(calls.read_text().splitlines()), 7)
        self.assertNotIn("secret", out)

    def test_a_page_load_test_that_is_gone_fails_both_legs_that_name_it(self):
        module = self.mod.PAGE_LOAD_TEST.split(".")[0]
        (self.root / self.mod.BROWSER_DIR / f"{module}.py").unlink()
        for n, (_, d, _) in self.mod.SHARDED.items():
            if d == self.mod.BROWSER_DIR:
                rc, out = self.leg(n)
                self.assertEqual(rc, 1, out)
                self.assertIn(f"is named {self.mod.PAGE_LOAD_TEST}", out)
                self.assertIn("update PAGE_LOAD_TEST", out)

    def test_each_leg_prints_the_ids_it_ran_split_parts_included(self):
        rc, out = self.leg(1)
        self.assertEqual(rc, 0, out)
        ids = [tid for line in out.splitlines() if line.startswith("ids run ") for tid in line.split(": ", 1)[1].split()]
        for tid in ("test_sp.S.test_1", "test_sp.S.test_2", "test_kg.K.test_a", "test_pt.P.test_x"):
            self.assertEqual(ids.count(tid), 1, out)

    def test_failures_and_empty_discovery_fail_the_owning_leg_without_artifacts(self):
        for n, fault, message in [
            (1, dict(split_fail=True), "marker-split-fail"),
            (2, dict(crash_fails=True), "crash-shard2-fail"),
            (3, dict(ord_fail="tests/shx"), "marker-tests/shx-fail"),
            (4, dict(ord_fail="tests/release-skills"), "marker-tests/release-skills-fail"),
            (9, dict(ord_empty="ord1"), "exit 5"),
        ]:
            with self.subTest(n=n):
                self._build_fixture_repo(**fault)
                rc, out = self.leg(n)
                self.assertNotEqual(rc, 0, out)
                self.assertIn(message, out)
                if n == 4:
                    self.assertIn("ids verified", out)
        self._build_fixture_repo()
        self.marks.write_text("")
        rc, out = self.leg(9)
        self.assertEqual(rc, 0, out)
        self.assertCountEqual(self.marks.read_text().splitlines(), ["9:ord1", "9:ord4"])
        self.assertNotEqual(self.leg(0)[0], 0)

    def test_text_gate_shards_cover_every_test_once_across_legs_5_9_and_10(self):
        methods = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(os.environ['LEG_TAG'] + ':' + self.id() + '\\n')\n"
            for i in range(12)
        )
        self._write_suite(self.mod.TEXT_GATE_DIR, "test_t3_text_gate.py", f"import os, unittest\nclass T(unittest.TestCase):\n{methods}")
        self.marks.write_text("")
        rc5, out5 = self.leg(5)
        rc9, out9 = self.leg(9)
        rc10, out10 = self.leg(10)
        self.assertEqual((rc5, rc9, rc10), (0, 0, 0), out5 + out9 + out10)
        gate_rows = [row for row in self.marks.read_text().splitlines() if "test_t3_text_gate.T.test_" in row]
        leg5_ids = [row.split(":", 1)[1] for row in gate_rows if row.startswith("5:")]
        leg9_ids = [row.split(":", 1)[1] for row in gate_rows if row.startswith("9:")]
        leg10_ids = [row.split(":", 1)[1] for row in gate_rows if row.startswith("10:")]
        self.assertEqual((len(leg5_ids), len(leg9_ids), len(leg10_ids)), (4, 4, 4), out5 + out9 + out10)
        self.assertCountEqual(leg5_ids + leg9_ids + leg10_ids, [f"test_t3_text_gate.T.test_{i:02d}" for i in range(12)])
        self.assertIn(f"  {self.mod.TEXT_GATE_DIR}: 4 ran, 0 skipped", out5)
        self.assertIn(f"  {self.mod.TEXT_GATE_DIR}: 4 ran, 0 skipped", out9)
        self.assertIn(f"  {self.mod.TEXT_GATE_DIR}: 4 ran, 0 skipped", out10)

    def test_plane_shared_shards_cover_every_test_once_across_legs_5_and_3(self):
        methods = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(os.environ['LEG_TAG'] + ':' + self.id() + '\\n')\n"
            for i in range(8)
        )
        self._write_suite(self.mod.PLANE_SHARED_DIR, "test_plane_shared.py", f"import os, unittest\nclass P(unittest.TestCase):\n{methods}")
        self.marks.write_text("")
        rc5, out5 = self.leg(5)
        rc3, out3 = self.leg(3)
        self.assertEqual((rc5, rc3), (0, 0), out5 + out3)
        rows = [row for row in self.marks.read_text().splitlines() if "test_plane_shared.P.test_" in row]
        leg5_ids = [row.split(":", 1)[1] for row in rows if row.startswith("5:")]
        leg3_ids = [row.split(":", 1)[1] for row in rows if row.startswith("3:")]
        self.assertEqual((len(leg5_ids), len(leg3_ids)), (4, 4), out5 + out3)
        self.assertCountEqual(leg5_ids + leg3_ids, [f"test_plane_shared.P.test_{i:02d}" for i in range(8)])
        self.assertIn(f"  {self.mod.PLANE_SHARED_DIR}: 4 ran, 0 skipped", out5)
        self.assertIn(f"  {self.mod.PLANE_SHARED_DIR}: 4 ran, 0 skipped", out3)

    def test_unsharded_text_gate_splits_round_robin_at_front_and_fails_closed(self):
        methods = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(self.id() + '\\n')\n"
            for i in range(12)
        )
        self._write_suite(self.mod.TEXT_GATE_DIR, "test_t3_text_gate.py", f"import os, unittest\nclass T(unittest.TestCase):\n{methods}")
        self.marks.write_text("")
        rc, out = self._run_ci_par(["ord1", self.mod.TEXT_GATE_DIR], {"LEG_TAG": "unsharded", "CI_PAR_JOBS": "1"})
        self.assertEqual(rc, 0, out)
        ran = self.marks.read_text().splitlines()
        self.assertEqual(ran[-1], "unsharded:ord1", "split text-gate parts run before trailing ordinary suites")
        self.assertCountEqual(ran[:-1], [f"test_t3_text_gate.T.test_{i:02d}" for i in range(12)])
        self.assertIn(f"  {self.mod.TEXT_GATE_DIR}: 12 ran, 0 skipped", out)
        for k in range(1, self.mod.TEXT_GATE_PARTS + 1):
            self.assertIn(f"  {self.mod.TEXT_GATE_DIR}:part-{k}-of-{self.mod.TEXT_GATE_PARTS}:", out)
        rc_dup, out_dup = self._run_ci_par([self.mod.TEXT_GATE_DIR, self.mod.TEXT_GATE_DIR], {})
        self.assertEqual(rc_dup, 1, out_dup)
        self.assertIn("named more than once", out_dup)
        self._write_suite(self.mod.TEXT_GATE_DIR, "test_t3_text_gate.py",
                          "import unittest\nclass T(unittest.TestCase):\n    def test_a_ok(self): pass\n    def test_b_boom(self): self.fail('marker-text-gate-fail')\n")
        rc_fail, out_fail = self._run_ci_par([self.mod.TEXT_GATE_DIR], {})
        self.assertEqual(rc_fail, 1, out_fail)
        self.assertIn(f"FAIL tests/t3-text-gate:part-2-of-{self.mod.TEXT_GATE_PARTS}", out_fail)
        self.assertIn("marker-text-gate-fail", out_fail)
        self._write_suite(self.mod.TEXT_GATE_DIR, "test_t3_text_gate.py", "import unittest\n")
        rc_empty, out_empty = self._run_ci_par([self.mod.TEXT_GATE_DIR], {})
        self.assertEqual(rc_empty, 1, out_empty)
        self.assertIn(f"FAIL {self.mod.TEXT_GATE_DIR}", out_empty)

    def test_text_gate_import_error_fails_every_owning_leg_and_subtest_failure_reports_once(self):
        self._write_suite(self.mod.TEXT_GATE_DIR, "test_t3_text_gate.py", "raise RuntimeError('text-gate-import-boom')\n")
        for leg in (5, 9, 10):
            rc, out = self.leg(leg)
            self.assertEqual(rc, 1, f"leg {leg} must fail on loader error:\n{out}")
            self.assertIn(f"FAIL {self.mod.TEXT_GATE_DIR}", out)
            self.assertIn("text-gate-import-boom", out)
        rc_unsharded, out_unsharded = self._run_ci_par([self.mod.TEXT_GATE_DIR], {})
        self.assertEqual(rc_unsharded, 1, out_unsharded)
        self.assertIn("text-gate-import-boom", out_unsharded)
        self._write_suite(
            self.mod.TEXT_GATE_DIR,
            "test_t3_text_gate.py",
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_a_sub(self):\n"
            "        with self.subTest(case='bad'):\n"
            "            self.fail('marker-subtest-fail')\n",
        )
        rc_sub, out_sub = self._run_ci_par([self.mod.TEXT_GATE_DIR], {})
        self.assertEqual(rc_sub, 1, out_sub)
        self.assertIn("marker-subtest-fail", out_sub)
        self.assertNotIn("incomplete events", out_sub)
        self.assertEqual(out_sub.count(f"FAIL {self.mod.TEXT_GATE_DIR}:part-1-of-{self.mod.TEXT_GATE_PARTS}"), 1, out_sub)

    def test_only_spare_workers_get_extra_parts_after_expansion(self):
        suites = ["tests/git-credential", "tests/distilling-requirements", "tests/words-check", "tests/pr-open"]
        for directory in [*suites, self.mod.TEXT_GATE_DIR]:
            self._write_suite(directory, "test_pair.py", """\
                import unittest
                class Pair(unittest.TestCase):
                    def test_one(self): pass
                    def test_two(self): pass
            """)
        for groups, workers, extra in [
            ([suites[2], self.mod.TEXT_GATE_DIR], 3, 0),
            ([suites[3], self.mod.SHARD_DIR], 4, 0),
            (["--split", "2", "sp_split", suites[0]], 3, 0),
            (suites, 5, 1),
            (suites, 8, 4),
        ]:
            with self.subTest(groups=groups, workers=workers):
                rc, out = self._run_ci_par(groups, {"CI_PAR_JOBS": str(workers), "LEG_TAG": "focus"})
                self.assertEqual(rc, 0, out)
                focused = [d for d in groups if d in suites]
                for d in focused:
                    self.assertIn(f"  {d}: 2 ran, 0 skipped", out)
                self.assertEqual(sum(f"ids run {d}:part-1-of-2:" in out for d in focused), extra, out)

    def test_folder_keeps_workflow_groups_and_refuses_an_empty_listing(self):
        self._write_suite(self.mod.SHARD_DIR, self.mod.LAND_FILE, textwrap.dedent("""
            import sys, unittest
            class Land(unittest.TestCase):
                def check_pool(self):
                    self.assertEqual(sys.argv[1], "8")
                    self.assertNotIn("--packed=tests/t3-workflows", sys.argv)
        """) + "".join(f"Land.test_{i} = Land.check_pool\n" for i in range(self.mod.LAND_GROUPS)))
        rc, out = self._run_ci_par(["--folder", self.mod.SHARD_DIR], {"CI_PAR_JOBS": "8"})
        self.assertEqual(rc, 0, out)
        for part in range(1, self.mod.LAND_GROUPS + 1):
            self.assertIn(f"test_land_workflow.py#Land/{part}:", out)
        (self.root / "empty").mkdir()
        rc, out = self._run_ci_par(["--folder", "empty"], {"CI_PAR_JOBS": "2"})
        self.assertNotEqual(rc, 0, out)
        self.assertIn("could not list tests", out)

    def test_folder_skips_a_shared_setup_once_without_losing_unrelated_tests(self):
        directory = "tests/fixtures"
        self._write_suite(directory, "test_class.py", """\
            import unittest
            class Missing(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("compiler missing")
                test_a = test_b = test_c = test_d = lambda self: self.fail()
            class Present(unittest.TestCase):
                def test_ok(self): pass
        """)
        self._write_suite(directory, "test_module.py", """\
            import unittest
            def setUpModule():
                raise unittest.SkipTest("module missing")
            class First(unittest.TestCase):
                def test_a(self): self.fail()
            class Second(unittest.TestCase):
                def test_b(self): self.fail()
        """)
        rc, out = self._run_ci_par(["--folder", directory], {"CI_PAR_JOBS": "4"})
        self.assertEqual(rc, 0, out)
        self.assertIn("1 ran, 2 skipped", out)
        self.assertEqual(out.count("skipped setUpClass ("), 1)
        self.assertEqual(out.count("skipped setUpModule ("), 1)
        ids = ["m.C.test_a", "m.D.test_b"]
        skip = ["setUpClass (m.C)", "skip"]
        self.assertEqual(self.mod.folder_outcomes(ids, [skip]), -1)
        self.assertEqual(self.mod.folder_outcomes(ids, [skip, skip, [ids[1], "ok"]]), -1)

    def test_folder_divides_an_unlisted_suite_between_available_workers(self):
        directory = "tests/ordinary"
        self._write_suite(directory, "test_calls.py", """\
            import os, unittest
            class Calls(unittest.TestCase):
                def record(self):
                    with open(os.environ["MARKS"], "a") as f:
                        print(self.id(), os.getpid(), file=f)
                test_a = test_b = test_c = test_d = record
        """)
        rc, out = self._run_ci_par(["--folder", directory], {"CI_PAR_JOBS": "3"})
        self.assertEqual(rc, 0, out)
        rows = [line.split() for line in self.marks.read_text().splitlines()]
        self.assertCountEqual([name for name, _ in rows], ["test_calls.Calls.test_" + c for c in "abcd"])
        self.assertEqual(len({pid for _, pid in rows}), 3)
        self.assertIn("4 ran, 0 skipped", out)

    def test_parallel_cases_import_private_state_in_each_worker(self):
        directory = "tests/distilling-requirements"
        self._write_suite(directory, "test_state.py", """\
            import os, unittest
            imported_by = os.getpid()
            class State(unittest.TestCase):
                def record(self):
                    self.assertEqual(imported_by, os.getpid())
                    with open(os.environ["MARKS"], "a") as f:
                        print(self.id(), imported_by, file=f)
                def test_first(self):
                    self.record()
                def test_second(self):
                    self.record()
        """)
        rc, out = self._run_ci_par([directory], {"CI_PAR_JOBS": "2"})
        self.assertEqual(rc, 0, out)
        rows = [line.split() for line in self.marks.read_text().splitlines()]
        self.assertCountEqual([name for name, _ in rows], ["test_state.State.test_first", "test_state.State.test_second"])
        self.assertEqual(len({pid for _, pid in rows}), 2)

        self.marks.unlink()
        rc, out = self._run_ci_par([directory], {"CI_PAR_JOBS": "1"})
        self.assertEqual(rc, 0, out)
        serial = [line.split() for line in self.marks.read_text().splitlines()]
        self.assertCountEqual([name for name, _ in serial], [name for name, _ in rows])
        self.assertEqual(len({pid for _, pid in serial}), 1)

    def test_unsharded_land_workflow_splits_into_sixteen_parts_without_dropping_any_id(self):
        methods = "".join(
            f"    def test_{i:02d}(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(self.id() + '\\n')\n"
            for i in range(32)
        )
        self._write_suite(
            self.mod.SHARD_DIR,
            self.mod.LAND_FILE,
            f"import os, unittest\n"
            f"class Land(unittest.TestCase):\n{methods}"
            f"class ReviewRecord(unittest.TestCase):\n"
            f"    def test_rec(self):\n"
            f"        with open(os.environ['MARKS'], 'a') as fh:\n"
            f"            fh.write(self.id() + '\\n')\n",
        )
        self.marks.write_text("")
        rc, out = self._run_ci_par([self.mod.SHARD_DIR], {"CI_PAR_JOBS": "2"})
        self.assertEqual(rc, 0, out)
        ran = self.marks.read_text().splitlines()
        want = [f"test_land_workflow.Land.test_{i:02d}" for i in range(32)] + ["test_land_workflow.ReviewRecord.test_rec"]
        self.assertCountEqual(ran, want)
        for k in range(1, self.mod.LAND_GROUPS + 1):
            self.assertIn(f"  {self.mod.SHARD_DIR}:{self.mod.LAND_FILE}#Land/{k}:", out)
        self.assertIn(f"  {self.mod.SHARD_DIR}:{self.mod.LAND_FILE}#ReviewRecord:", out)

    def test_duplicate_discovery_cannot_pass_even_when_split_between_jobs(self):
        self._write_suite("tests/aliases", "test_alias.py", """\
            import unittest
            class Case(unittest.TestCase):
                def test_once(self): pass
            Alias = Case
        """)
        for args in (["tests/aliases"], ["--shards", "2", "tests/aliases"], ["--per-test", "tests/aliases"]):
            rc, out = self._run_ci_par(args, {"CI_PAR_JOBS": "2", "KGATE_WIDE_POOL": "1"})
            self.assertNotEqual(rc, 0, out)
            self.assertIn("duplicate test id test_alias.Case.test_once", out)
        rc, out = self._run_ci_par(["tests/aliases"], {"CI_PAR_JOBS": "2", "KGATE_WIDE_POOL": ""})
        self.assertEqual(rc, 0, out)

    def test_workflow_comparisons_reject_aliases_at_every_requested_width(self):
        self._write_suite(self.mod.SHARD_DIR, self.mod.LAND_FILE, """
            import unittest
            class Land(unittest.TestCase):
                def test_once(self): pass
            Alias = Land
        """)
        folder = self.mod.SHARD_DIR
        for args in (["--folder", folder], [folder], [folder + "/"], ["--folder", "./" + folder + "/"],
                     [str(self.root / folder)], ["--folder=tests//t3-workflows/."]):
            for width in (4, 8, 16):
                with self.subTest(args=args, width=width):
                    rc, out = self._run_ci_par(args, {"CI_PAR_JOBS": str(width), "KGATE_WIDE_POOL": ""})
                    self.assertNotEqual(rc, 0, out)
                    self.assertIn("duplicate test id test_land_workflow.Land.test_once", out)
        for args in (["t3-workflows/"], ["--folder", "t3-workflows"]):
            rc, out = self._run_ci_par(args, {"CI_PAR_JOBS": "8", "KGATE_WIDE_POOL": ""}, self.root / "tests")
            self.assertNotEqual(rc, 0, out)
            self.assertIn("duplicate test id test_land_workflow.Land.test_once", out)
        # The ordinary multi-suite backup keeps its existing result rules.
        rc, out = self._run_ci_par(["tests/release-skills", self.mod.SHARD_DIR],
                                   {"CI_PAR_JOBS": "4", "KGATE_WIDE_POOL": ""})
        self.assertEqual(rc, 0, out)

    def test_wide_workflow_pool_with_other_suites_uses_all_workers(self):
        self._write_suite("tests/other", "test_other.py", "import unittest\nclass Other(unittest.TestCase):\n    def test_other(self): pass\n")
        for args, width, wide, cwd in ((["--folder", self.mod.SHARD_DIR], "8", "", self.root),
                                       ([self.mod.SHARD_DIR + "/"], "8", "", self.root),
                                       (["t3-workflows/"], "16", "", self.root / "tests"),
                                       (["tests/other", self.mod.SHARD_DIR], "8", "1", self.root)):
            sock_path, arrived, thread = self._barrier(5)
            self._write_suite(self.mod.SHARD_DIR, self.mod.LAND_FILE, f"""
                import os, socket, unittest
                class Land(unittest.TestCase):
                    def meet(self):
                        self.assertNotIn("KGATE_WIDE_POOL", os.environ)
                        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                            conn.settimeout(5)
                            conn.connect({sock_path!r})
                            self.assertEqual(conn.recv(2), b"ok")
                    test_a = test_b = test_c = test_d = test_e = meet
            """)
            rc, out = self._run_ci_par(args, {"CI_PAR_JOBS": width, "KGATE_WIDE_POOL": wide}, cwd)
            thread.join(timeout=5)
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(arrived), 5, out)

    def test_interrupted_wide_workflow_group_cannot_pass(self):
        self._write_suite(self.mod.SHARD_DIR, self.mod.LAND_FILE, """
            import os, unittest
            class Land(unittest.TestCase):
                def test_interrupted(self):
                    os._exit(0)
        """)
        for args in (["--folder", self.mod.SHARD_DIR], [self.mod.SHARD_DIR]):
            rc, out = self._run_ci_par(args, {"CI_PAR_JOBS": "8", "KGATE_WIDE_POOL": "1"})
            self.assertNotEqual(rc, 0, out)
            self.assertIn(self.mod.LAND_FILE, out)

    def test_wide_workflow_pool_keeps_all_methods_once(self):
        methods = "".join(f"    def test_{i:02d}(self): pass\n" for i in range(64))
        self._write_suite(self.mod.SHARD_DIR, self.mod.LAND_FILE,
                          "import unittest\nclass Land(unittest.TestCase):\n" + methods)
        for workers in (4, 8, 16, 48):
            rc, out = self._run_ci_par(["--folder", "./" + self.mod.SHARD_DIR + "/"], {"CI_PAR_JOBS": str(workers)})
            self.assertEqual(rc, 0, out)
            parts = [line for line in out.splitlines() if line.startswith("ids run tests/t3-workflows:test_land_workflow.py#Land/")]
            self.assertEqual(len(parts), 32 if workers == 48 else 16)
            self.assertCountEqual([tid for line in parts for tid in line.split()[3:]],
                                  [f"test_land_workflow.Land.test_{i:02d}" for i in range(64)])

    def test_empty_land_or_class_split_file_fails_closed_in_unsharded_workflow_run(self):
        for fname in (self.mod.LAND_FILE, "test_vouch_workflow.py"):
            with self.subTest(file=fname):
                self._write_suite(self.mod.SHARD_DIR, fname, "def helper_only():\n    return 1\n")
                for argv in ([self.mod.SHARD_DIR], ["--change-path", self.mod.SHARD_DIR]):
                    rc, out = self._run_ci_par(argv, {"CI_PAR_JOBS": "2"})
                    self.assertEqual(rc, 1, out)
                    self.assertIn(f"FAIL {self.mod.SHARD_DIR}:{fname}", out)
                if fname == self.mod.LAND_FILE:
                    (self.root / self.mod.SHARD_DIR / fname).unlink()

    def _barrier(self, count):
        import socket
        import threading

        sock_path = str(self.root / "barrier.sock")
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        Path(sock_path).unlink(missing_ok=True)
        server.bind(sock_path)
        server.listen(count)
        server.settimeout(5)
        arrived = []

        def barrier():
            conns = []
            try:
                for _ in range(count):
                    conn, _ = server.accept()
                    conns.append(conn)
                    arrived.append(True)
                for conn in conns:
                    conn.sendall(b"ok")
            except OSError:
                pass
            finally:
                for conn in conns:
                    conn.close()
                server.close()

        t = threading.Thread(target=barrier, daemon=True)
        t.start()
        return sock_path, arrived, t

    def test_workflow_shard_overlaps_dedicated_pool_in_real_leg_4(self):
        sock_path, arrived, t = self._barrier(2)
        body = f"""
            import socket, unittest
            class T(unittest.TestCase):
                def test_overlap(self):
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                        s.settimeout(5)
                        s.connect({sock_path!r})
                        self.assertEqual(s.recv(2), b"ok")
        """
        land_methods = "".join(
            (
                f"    def test_{i:02d}(self):\n"
                f"        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:\n"
                f"            s.settimeout(5)\n"
                f"            s.connect({sock_path!r})\n"
                f"            self.assertEqual(s.recv(2), b'ok')\n"
            )
            if i == self.mod.LAND_GROUPS - 1
            else f"    def test_{i:02d}(self): pass\n"
            for i in range(self.mod.LAND_GROUPS)
        )
        self._write_suite("tests/t3-workflows", self.mod.LAND_FILE, f"import socket, unittest\nclass Land(unittest.TestCase):\n{land_methods}")
        self._write_suite("tests/release-skills", "test_overlap.py", body)
        rc, out = self.leg(4)
        t.join(timeout=5)
        self.assertEqual(len(arrived), 2, out)
        self.assertEqual(rc, 0, out)
        self.assertIn("ids verified", out)

    def test_an_unexpected_workflow_skip_fails_its_leg(self):
        self._write_suite("tests/t3-workflows", "test_bars.py", """
            import unittest
            class B(unittest.TestCase):
                @unittest.skip("unexpected")
                def test_b(self): pass
        """)
        results = [self.leg(n) for n in self.mod.WORKFLOW_LEGS]
        self.assertCountEqual([rc for rc, _ in results], [0] * (len(self.mod.WORKFLOW_LEGS) - 1) + [1])
        self.assertIn("unexpected test outcomes", "".join(out for _, out in results))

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
            "sh", "dash", "env", "chezmoi", "node", "zsh", "lsof", "rsync", "sshd", "bwrap",
            "mktemp", "chmod", "rm", "cat", "find", "readlink", "dirname", "sed",
            "sort", "head", "awk", "curl", "sha256sum", "shasum", "tar",
            "gzip", "gunzip", "ln", "mkdir", "cp", "mv", "uname", "date", "wc",
            "tr", "id", "sleep", "kill", "printf", "grep", "cut",
        ):
            if cmd in excluded:
                continue
            target = shutil.which(cmd) or (shutil.which("true") if cmd in PACKAGE_COMMANDS else None)
            if target:
                (bindir / cmd).symlink_to(target)
        if "python3" not in excluded:
            (bindir / "python3").symlink_to(sys.executable)
        (bindir / "git").symlink_to(shutil.which("git", path="/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"))   # not the wrapper in scripts/ci-offline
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
        def bytecode():
            return {p: (os.stat(p).st_ino, os.stat(p).st_mtime_ns) for p in self._checkout_bytecode(REPO / "tests" / "ci-par")}

        before = bytecode()   # the full check prepared the helpers of this folder, and nothing else may be here
        helpers = {p.stem for p in (REPO / "tests/ci-par").glob("*.py") if not p.name.startswith("test_")}
        self.assertEqual([p for p in before if p.endswith(".pyc") and Path(p).name.split(".")[0] not in helpers], [])
        for bad_tmp in (REPO / "tests", symlink_tmp):
            with self.subTest(bad_tmp=str(bad_tmp)):
                env = {
                    k: v for k, v in os.environ.items()
                    if k != "CI_POOL_SHARD"
                }
                env.update({
                    "CI_LINUX_LIB_ONLY": "1",
                    "GITHUB_ACTIONS": "true",
                    "CI_POOL_SHARD": "1/11",
                    "TMPDIR": str(bad_tmp),
                    "XDG_RUNTIME_DIR": str(ext_dir),
                })
                r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertIn("must be outside checkout", r.stderr)
                self.assertEqual(bytecode(), before)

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

        for pool_shard in ("1/11", "2/11", "3/11", "10/11", "11/11"):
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
        for gha, pool_shard in ((None, ""), (None, "1/11"), ("true", ""), ("false", "1/11")):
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

    def test_a_program_started_with_a_small_environment_writes_no_bytecode_into_the_checkout(self):
        checkout = self.root / "checkout"
        skill = checkout / "dot_local/share/agent-harness/canonical/skills/one/scripts"
        skill.mkdir(parents=True)
        (checkout / "tests/one").mkdir(parents=True)
        (checkout / "shared_mod.py").write_text("X = 7\n", encoding="utf-8")
        (checkout / "tests/one/fake_mod.py").write_text("X = 7\n", encoding="utf-8")   # a helper a test's own fake program imports
        (skill / "skill_mod.py").write_text("X = 8\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)

        def bytecode():
            return {str(p.relative_to(checkout)): (p.stat().st_ino, p.stat().st_mtime_ns) for p in checkout.rglob("*.pyc")}

        def start_programs():
            code = "import sys; sys.path[:0] = ['.', 'tests/one']; import fake_mod, shared_mod; print(shared_mod.X)"
            for flags in ([], ["-I"]):
                done = subprocess.run([sys.executable, *flags, "-c", code], cwd=checkout, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
                self.assertEqual(done.stdout.strip(), "7", done.stderr)

        start_programs()
        self.assertEqual(len(bytecode()), 2, "without the preparation the program writes into the checkout")
        for cache in list(checkout.rglob("__pycache__")):
            shutil.rmtree(cache)

        env = {"PATH": "%s:%s" % (Path(sys.executable).parent, os.environ.get("PATH", "/usr/bin:/bin")), "TMPDIR": str(self.root), "PYTHONDONTWRITEBYTECODE": "1",
               "PYTHONPYCACHEPREFIX": str(self.root / "elsewhere")}
        done = self._run_header_sh("ci_linux_compile_checkout\n", cwd=checkout, env=env)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertIn("compiled 2 modules of the checkout", done.stdout)
        ready = bytecode()
        self.assertTrue(ready)
        self.assertFalse([name for name in ready if "skills" in name])
        start_programs()
        self.assertEqual(bytecode(), ready)

        (checkout / "broken_mod.py").write_text("X = (\n", encoding="utf-8")   # a module that cannot be compiled stops the check
        subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)
        done = self._run_header_sh("ci_linux_compile_checkout\necho went on\n", cwd=checkout, env=env)
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("went on", done.stdout)
        self.assertIn("could not compile", done.stderr)
        (checkout / ".git").rename(self.root / "no-git")   # and so does a checkout git cannot list
        done = self._run_header_sh("ci_linux_compile_checkout\necho went on\n", cwd=checkout, env={**env, "GIT_CEILING_DIRECTORIES": str(self.root)})
        self.assertNotEqual(done.returncode, 0)
        self.assertNotIn("went on", done.stdout)
        self.assertIn("could not list", done.stderr)

    def test_stdlib_pycache_prep_failures_and_cleanup_on_success_failure_and_signals(self):
        checkout = self.root / "prep_fail_checkout"
        (checkout / "sub").mkdir(parents=True)
        link_in = self.root / "tmp_link_in"
        link_in.symlink_to(checkout / "sub")
        missing_tmp = self.root / "does_not_exist"

        for bad_tmp in (checkout / "sub", link_in, missing_tmp):
            with self.subTest(bad_tmp=str(bad_tmp)):
                r = self._run_header_sh(
                    "ci_linux_register_traps\nci_linux_configure_pycache_env '1/11'\n",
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
                "ci_linux_register_traps\nci_linux_configure_pycache_env '1/11'\n",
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
                "ci_linux_register_traps\nci_linux_configure_pycache_env '1/11'\n",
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
                    f"ci_linux_register_traps\nci_linux_configure_pycache_env '1/11'\nprintf 'SCRATCH=%s\\n' \"$stdlib_pycache_dir\"\nexit {exit_code}\n",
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
                    "ci_linux_configure_pycache_env '1/11'\n"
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

    def test_mise_is_used_from_path_or_installed_and_a_run_without_it_stops(self):
        """The tests of MISE_SUITES skip without mise, so a set-up that cannot provide it must fail the run."""
        pins = self.root / "no_pins.txt"
        pins.write_text("# empty\n", encoding="utf-8")
        tools = self.root / "mise_tools"
        tools.mkdir()
        for name in ("sh", "dirname", "awk", "uname", "mktemp", "rm", "cat"):
            (tools / name).symlink_to(shutil.which(name))
        env = {"PATH": str(tools), "TMPDIR": str(self.root), "CI_TOOL_PINS": str(pins)}
        r = self._run_header_sh("ci_linux_register_traps\nmise_dir=\nci_linux_ensure_mise\necho WENT_ON\n", cwd=REPO, env=env)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("no pin for mise", r.stderr)
        self.assertNotIn("WENT_ON", r.stdout)
        self.assertEqual(list(self.root.glob("ci-linux-mise.*")), [])
        (tools / "mise").write_text("#!/bin/sh\necho 2026.11.8\n", encoding="utf-8")
        (tools / "mise").chmod(0o755)
        r = self._run_header_sh("ci_linux_register_traps\nmise_dir=\nci_linux_ensure_mise\n", cwd=REPO, env=env)
        self.assertEqual((r.returncode, r.stdout), (0, "[ci-linux] mise ready: 2026.11.8\n"), r.stderr)

    def test_tool_selection_pwsh_version_parser_and_real_helpers(self):
        for pool_shard, ci_shard, want_rc in (
            ("3/11", "", 0),
            ("7/11", "", 1),
            ("", "", 0),
            ("1/11", "1/2", 1),
            ("2/11", "2/2", 1),
            ("1/11", "", 1),
            ("2/11", "", 1),
        ):
            with self.subTest(selector=(pool_shard, ci_shard)):
                r = self._run_header_sh(
                    f"ci_linux_needs_chromium {pool_shard!r} {ci_shard!r}\n",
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

        for pool_shard, ci_shard in (("1/11", "1/2"), ("2/11", "2/2")):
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
                        f"ci_linux_start_tools {pool_shard!r} {ci_shard!r}\n"
                        "printf 'WARM_PID=%s\\n' \"$warm_pid\"\n"
                        f"ci_linux_finish_tools {pool_shard!r} {ci_shard!r}\n",
                        cwd=REPO,
                        env=env,
                    )
                    self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(valid_server.hits, before)
                    self.assertIn("WARM_PID=\n", r.stdout)
                    self.assertIn("chromium warm skipped", r.stdout)
                    self.assertFalse(cat_log.exists(), "legs 1 and 2 must perform 0 warm-chromium reads")

        for pool_shard, ci_shard in (("3/11", ""), ("7/11", ""), ("", "")):
            with self.subTest(owner_leg=(pool_shard, ci_shard), source="SHX_CHROMIUM"):
                cat_log.unlink(missing_ok=True)
                before = valid_server.hits
                r = self._run_header_sh(
                    "ci_linux_register_traps\n"
                    f"ci_linux_start_tools {pool_shard!r} {ci_shard!r}\n"
                    "printf 'PWSH_DIR=%s\\n' \"$pwsh_dir\"\n"
                    "printf 'WARM_PID=%s\\n' \"$warm_pid\"\n"
                    f"ci_linux_finish_tools {pool_shard!r} {ci_shard!r}\n",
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
                needs_pwsh = pool_shard != "3/11"
                self.assertEqual(valid_server.hits, before + int(needs_pwsh))
                pwsh_dir_line = next(line for line in r.stdout.splitlines() if line.startswith("PWSH_DIR="))
                pwsh_dir_val = pwsh_dir_line.split("=", 1)[1]
                self.assertEqual(bool(pwsh_dir_val), needs_pwsh)
                if needs_pwsh:
                    self.assertFalse(Path(pwsh_dir_val).exists(), "trap must clean up pwsh_dir")
                    self.assertIn("[ci-linux] pwsh ready: 7.7.0", r.stdout)
                warm_pid_line = next(line for line in r.stdout.splitlines() if line.startswith("WARM_PID="))
                if pool_shard == "7/11":
                    self.assertEqual(warm_pid_line, "WARM_PID=")
                    self.assertFalse(cat_log.exists())
                    continue
                self.assertTrue(warm_pid_line.split("=", 1)[1], "warm-chromium.sh must launch in background")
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
            "ci_linux_start_tools '3/11' ''\n"
            "ci_linux_finish_tools '3/11' ''\n",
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
        self.assertEqual(valid_server.hits, before)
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
                    "ci_linux_start_tools '7/11' ''\n"
                    "printf 'PWSH_DIR=%s\\n' \"$pwsh_dir\"\n"
                    "ci_linux_finish_tools '7/11' ''\n",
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
        for target_mode, pool_val, wf_val in (("helper-7/11", "7/11", ""), ("helper-unsharded", "", ""), ("direct-7/11", "7/11", ""), ("direct-unsharded", "", "")):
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
                        f"ci_linux_start_tools {pool_val!r} {wf_val!r}\n"
                        f"ci_linux_finish_tools {pool_val!r} {wf_val!r}\n",
                        cwd=REPO,
                        env=env,
                    )
                else:
                    if pool_val:
                        env["CI_POOL_SHARD"] = pool_val
                    r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(r.stdout.count("modules of the checkout"), int(target_mode.startswith("direct-")), "the real script prepares the modules once")
                self.assertIn("[ci-linux] ERROR:", r.stderr)
                self.assertFalse(any(p.name.startswith("ci-linux-") for p in ext_tmp.iterdir()))

        for ver_label, pin_file, srv in (("true-binary", bad_pins, bad_server), ("rc1-binary", rc_pins, rc_server)):
            for target_mode, pool_val, wf_val in (("helper-7/11", "7/11", ""), ("helper-unsharded", "", ""), ("direct-7/11", "7/11", ""), ("direct-unsharded", "", "")):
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
                            f"ci_linux_start_tools {pool_val!r} {wf_val!r}\n"
                            f"ci_linux_finish_tools {pool_val!r} {wf_val!r}\n",
                            cwd=REPO,
                            env=env,
                        )
                    else:
                        if pool_val:
                            env["CI_POOL_SHARD"] = pool_val
                        r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(r.stdout.count("modules of the checkout"), int(target_mode.startswith("direct-")), "the real script prepares the modules once")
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
            for target_mode, pool_val, wf_val in (("helper-3/11", "3/11", ""), ("helper-unsharded", "", ""), ("direct-3/11", "3/11", "")):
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
                            f"ci_linux_start_tools {pool_val!r} {wf_val!r}\n"
                            f"ci_linux_finish_tools {pool_val!r} {wf_val!r}\n",
                            cwd=REPO,
                            env=env,
                        )
                    else:
                        env["CI_POOL_SHARD"] = pool_val
                        r = subprocess.run([SH, str(CI_LINUX)], cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
                    self.assertEqual(r.stdout.count("modules of the checkout"), int(target_mode.startswith("direct-")), "the real script prepares the modules once")
                    self.assertIn(want_err, r.stderr)
                    self.assertFalse(any(p.name.startswith("ci-linux-") for p in ext_tmp.iterdir()))


if __name__ == "__main__":
    unittest.main()
