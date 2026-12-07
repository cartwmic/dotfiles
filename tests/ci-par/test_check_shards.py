"""scripts/check-shards.py: the run fails when a CI shard split loses or doubles a unit, a report is missing, a shard failed, or the extras ran on 0 or 2 shards.

The real list is checked too: scripts/ci-linux.sh's own units, dealt 4 ways from scripts/ci-shard-durations.json, pass the check, so a suite added to ci-linux.sh
or a change of the dealing that loses one is caught here before CI.
"""
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check-shards.py"
CI_PAR = ROOT / "scripts" / "ci-par.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CS = load(SCRIPT, "check_shards_under_test")
PAR = load(CI_PAR, "ci_par_for_check_shards")
RECEIPTS = "node-and-bun-tests: ran, exit 0\nlint-timing-waits: ran, exit 0\nkgate-timing-tail: ran, exit 0\n"
UNITS = [{"key": k, "kind": "suite", "parent": k, "spec": k, "part": 0, "parts": 0} for k in ("tests/a", "tests/b", "tests/c", "tests/d")]


def shard(assigned, rc=0, extras=False, ran=None, log="ci-par: fine\n", receipts=None):
    report = {"shard": None, "assigned": assigned, "ran": assigned if ran is None else ran, "secs": {}, "suites": len(assigned), "wall": 5.0, "failed": 0, "extras": extras}
    text = (RECEIPTS if receipts is None else receipts) if extras else "extras: not on this shard\n"
    return report, rc, log + ("TIMING-WAITS 3\n" if extras else ""), text


def good():
    return {1: shard(["tests/a"]), 2: shard(["tests/b"]), 3: shard(["tests/c"]), 4: shard(["tests/d"], extras=True)}


class CheckTest(unittest.TestCase):
    def problems(self, data, units=UNITS, n=4):
        return CS.check(units, data, n)[0]

    def test_a_clean_run_has_no_problem(self):
        self.assertEqual(self.problems(good()), [])

    def test_a_lost_unit_fails_the_check_and_is_named(self):
        data = good()
        data[2] = shard([])
        problems = self.problems(data)
        self.assertTrue(any("lost: 'tests/b'" in p for p in problems), problems)

    def test_a_doubled_unit_fails_the_check_and_is_named(self):
        data = good()
        data[2] = shard(["tests/b", "tests/a"])
        problems = self.problems(data)
        self.assertTrue(any("doubled: 'tests/a'" in p and "[1, 2]" in p for p in problems), problems)

    def test_a_unit_that_is_not_in_the_list_fails_the_check(self):
        data = good()
        data[3] = shard(["tests/c", "tests/zzz"])
        self.assertTrue(any("unexpected: 'tests/zzz'" in p for p in self.problems(data)))

    def test_a_missing_report_fails_the_check_and_the_unit_it_held_is_lost_too(self):
        data = good()
        del data[3]
        problems = self.problems(data)
        self.assertTrue(any("shard 3: no report" in p for p in problems), problems)
        self.assertTrue(any("lost: 'tests/c'" in p for p in problems), problems)

    def test_a_unit_dealt_but_not_run_fails_the_check(self):
        data = good()
        data[1] = shard(["tests/a"], ran=[])
        self.assertTrue(any("shard 1: dealt 'tests/a' but it did not run there" in p for p in self.problems(data)))

    def test_a_failed_shard_fails_the_check_and_its_log_is_replayed_with_its_fail_lines(self):
        data = good()
        data[2] = shard(["tests/b"], rc=1, log="FAIL tests/b (exit 1, 3.0s)\nFAILED (failures=1)\n")
        problems, lines = CS.check(UNITS, data, 4)
        self.assertTrue(any("shard 2: scripts/ci-linux.sh exited 1" in p for p in problems), problems)
        replay = "\n".join(lines)
        self.assertIn("FAIL tests/b (exit 1, 3.0s)", replay)
        self.assertEqual(replay.count("FAILED ("), 1)
        self.assertNotIn("FAIL shard-2", replay)   # a FAIL line already names the suite: no second one

    def test_a_failed_shard_with_no_fail_line_gets_one_the_merge_gate_cannot_read_as_a_suite(self):
        data = good()
        data[1] = shard(["tests/a"], rc=2, log="the runner died\n")
        _, lines = CS.check(UNITS, data, 4)
        self.assertIn("FAIL shard-1 (exit 2, 0.0s)", lines)

    def test_a_passing_shard_log_is_not_replayed(self):
        data = good()
        data[1] = shard(["tests/a"], log="FAIL in a passing test's echo\n")
        self.assertNotIn("passing test's echo", "\n".join(CS.check(UNITS, data, 4)[1]))

    def test_no_shard_with_the_extras_fails_the_check(self):
        data = good()
        data[4] = shard(["tests/d"])
        self.assertTrue(any("exactly one shard; 0 did" in p for p in self.problems(data)))

    def test_two_shards_with_the_extras_fail_the_check(self):
        data = good()
        data[1] = shard(["tests/a"], extras=True)
        self.assertTrue(any("exactly one shard; 2 did" in p for p in self.problems(data)))

    def test_the_extras_shard_must_hold_a_receipt_for_each_piece_and_the_lint_line(self):
        for gone in ("node-and-bun-tests", "lint-timing-waits", "kgate-timing-tail"):
            with self.subTest(piece=gone):
                data = good()
                data[4] = shard(["tests/d"], extras=True, receipts="".join(l + "\n" for l in RECEIPTS.splitlines() if not l.startswith(gone)))
                self.assertTrue(any(f"no receipt for {gone}" in p for p in self.problems(data)))
        data = good()
        report, rc, log, extras = shard(["tests/d"], extras=True)
        data[4] = (report, rc, log.replace("TIMING-WAITS 3\n", ""), extras)
        self.assertTrue(any("no TIMING-WAITS line" in p for p in self.problems(data)))

    def test_a_receipt_on_a_shard_that_does_not_hold_the_extras_fails_the_check(self):
        data = good()
        report, rc, log, _ = shard(["tests/a"])
        data[1] = (report, rc, log, "node-and-bun-tests: ran, exit 0\n")
        self.assertTrue(any("shard 1 has a receipt for work that belongs to shard 4" in p for p in self.problems(data)))

    def test_a_shard_without_a_recorded_exit_code_fails_the_check(self):
        data = good()
        report, _, log, extras = data[1]
        data[1] = (report, None, log, extras)
        self.assertTrue(any("shard 1: no exit code" in p for p in self.problems(data)))

    def test_the_summary_counts_suites_by_parent_so_a_split_suite_counts_once(self):
        units = [{"key": f"tests/s [part {k} of 2]", "kind": "split", "parent": "tests/s", "spec": "tests/s", "part": k, "parts": 2} for k in (1, 2)] + UNITS[:2]
        data = {1: shard(["tests/s [part 1 of 2]", "tests/a"]), 2: shard(["tests/s [part 2 of 2]", "tests/b"], extras=True)}
        problems, lines = CS.check(units, data, 2)
        self.assertEqual(problems, [])
        self.assertTrue(any(l.startswith("units: 4 expected, 4 dealt exactly once; suites by parent: 3 (2 plain, 1 split") for l in lines), lines)


class FolderTest(unittest.TestCase):
    """The folders the CI job downloads: DIR/shard-K/{report.json, rc, log.txt, extras.txt}, through the command line."""

    def write(self, root, k, data):
        report, rc, log, extras = data
        folder = Path(root) / f"shard-{k}"
        folder.mkdir()
        if report is not None:
            (folder / "report.json").write_text(json.dumps(report))
        if rc is not None:
            (folder / "rc").write_text(f"{rc}\n")
        (folder / "log.txt").write_text(log)
        (folder / "extras.txt").write_text(extras)

    def run_check(self, data, n=4):
        linux = "#!/bin/sh\npython3 scripts/ci-par.py \\\n  tests/a \\\n  tests/b \\\n  tests/c \\\n  tests/d || status=1\n"
        with tempfile.TemporaryDirectory() as tmp:
            for k, d in data.items():
                self.write(tmp, k, d)
            (Path(tmp) / "linux.sh").write_text(linux)
            r = subprocess.run([sys.executable, str(SCRIPT), "--linux", str(Path(tmp) / "linux.sh"), "--shards", str(n), tmp], capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout

    def test_a_clean_set_of_folders_passes_and_says_so(self):
        rc, out = self.run_check(good())
        self.assertEqual(rc, 0, out)
        self.assertIn("every one of 4 units ran exactly once across 4 shards", out)

    def test_a_lost_unit_a_missing_folder_and_a_failed_shard_each_exit_one(self):
        data = good()
        data[2] = shard([])
        self.assertEqual(self.run_check(data)[0], 1)
        data = good()
        del data[3]
        self.assertEqual(self.run_check(data)[0], 1)
        data = good()
        data[1] = shard(["tests/a"], rc=1, log="FAIL tests/a (exit 1, 1.0s)\n")
        rc, out = self.run_check(data)
        self.assertEqual(rc, 1)
        self.assertIn("FAIL tests/a (exit 1, 1.0s)", out)

    def test_the_ci_par_call_is_read_from_the_runner_script_text(self):
        text = "echo hi\n# python3 scripts/ci-par.py nope\npython3 scripts/ci-par.py \\\n  --split 3 tests/a \\\n  'x/y:test_*.py' || status=1\n"
        self.assertEqual(CS.ci_par_args(text), ["--split", "3", "tests/a", "x/y:test_*.py"])
        with self.assertRaises(ValueError):
            CS.ci_par_args("echo nothing\n")


class RealListTest(unittest.TestCase):
    """The units of this checkout's scripts/ci-linux.sh, dealt as CI deals them, pass the check; and the list covers the suites main ran."""

    @classmethod
    def setUpClass(cls):
        cls.text = (ROOT / "scripts" / "ci-linux.sh").read_text()
        cls.units = CS.expected_units(cls.text, str(ROOT))

    def test_the_real_units_dealt_four_ways_are_dealt_exactly_once_each_with_the_durations_file_committed(self):
        durations = PAR.load_durations(str(ROOT / "scripts" / "ci-shard-durations.json"))
        data = {k: shard([u["key"] for u in PAR.deal(self.units, durations, k, 4)], extras=(k == 4)) for k in range(1, 5)}
        self.assertEqual(CS.check(self.units, data, 4)[0], [])

    def test_every_suite_argument_of_the_runner_script_is_in_the_unit_list_under_its_parent(self):
        args = CS.ci_par_args(self.text)
        want = {a for a in args if a.startswith(("tests/", "dot_local/", "termux/")) or ":" in a}
        have = {u["parent"] for u in self.units}
        self.assertEqual(want - have, set())
        self.assertGreater(len(have), 130)

    def test_the_long_suites_are_split_so_their_parts_can_go_to_different_shards(self):
        for name, n in {"agent-desktop": 3, "agent-browser": 3, "run-and-wake": 3, "t3-workflows": 5, "ci-par": 3, "review-intent": 3, "kgate-split": 3, "running-a-design-trial": 2}.items():
            with self.subTest(suite=name):
                self.assertRegex(self.text, rf"--split {n} tests/{name} \\")
                self.assertEqual([u["key"] for u in self.units if u["parent"] == f"tests/{name}"], [f"tests/{name} [part {k} of {n}]" for k in range(1, n + 1)])

    def test_the_weights_file_is_a_json_object_of_unit_keys_that_ci_linux_still_has(self):
        weights = PAR.load_durations(str(ROOT / "scripts" / "ci-shard-durations.json"))
        keys = {u["key"] for u in self.units}
        self.assertTrue(weights, "the committed file is empty: refresh it with scripts/ci-shard-durations.py")
        self.assertEqual(set(weights) - keys, set(), "a unit in the file that ci-linux.sh no longer has")


if __name__ == "__main__":
    unittest.main()
