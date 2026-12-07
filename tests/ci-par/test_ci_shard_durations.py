"""scripts/ci-shard-durations.py: the refresh of scripts/ci-shard-durations.json from the shard reports of full runs.

It averages a unit's seconds over the runs that have it, writes longest first, leaves out a unit scripts/ci-linux.sh no longer has, and refuses a folder with no report.
The committed file is also checked against the real unit list, so a suite added or split without a refresh shows here.
"""
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SD = load("ci_shard_durations_under_test", ROOT / "scripts" / "ci-shard-durations.py")
CS = load("check_shards_for_durations", ROOT / "scripts" / "check-shards.py")


def run_folder(root, name, shards):
    """DIR/<name>/shard-K/report.json for each {unit: seconds} dict in `shards`."""
    for k, secs in enumerate(shards, 1):
        d = Path(root) / name / f"shard-{k}"
        d.mkdir(parents=True)
        (d / "report.json").write_text(json.dumps({"secs": secs}))
    return str(Path(root) / name)


class Merge(unittest.TestCase):
    def test_the_mean_over_the_runs_that_have_a_unit_longest_first(self):
        with tempfile.TemporaryDirectory() as t:
            a = run_folder(t, "a", [{"tests/x": 10.0, "tests/y": 40.0}, {"tests/z": 20.0}])
            b = run_folder(t, "b", [{"tests/x": 30.0}])
            out = SD.merge([a, b])
        self.assertEqual(out, {"tests/y": 40.0, "tests/x": 20.0, "tests/z": 20.0})
        self.assertEqual(list(out), ["tests/y", "tests/x", "tests/z"], "longest first, ties by name")

    def test_a_unit_on_two_shards_of_one_run_counts_once_at_its_larger_time(self):
        with tempfile.TemporaryDirectory() as t:
            a = run_folder(t, "a", [{"tests/x": 10.0}, {"tests/x": 30.0}])
            self.assertEqual(SD.merge([a]), {"tests/x": 30.0})

    def test_a_folder_with_no_report_is_an_error(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(ValueError):
                SD.merge([t])


class Main(unittest.TestCase):
    def refresh(self, argv, keep):
        SD.current_units = lambda: keep
        old = sys.argv
        sys.argv = ["ci-shard-durations.py", *argv]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                rc = SD.main()
        finally:
            sys.argv = old
        return rc, out.getvalue()

    def test_a_unit_ci_linux_no_longer_has_is_left_out_and_said(self):
        with tempfile.TemporaryDirectory() as t:
            a = run_folder(t, "a", [{"tests/x": 12.34, "tests/gone": 99.0}])
            target = Path(t) / "out.json"
            rc, said = self.refresh(["--out", str(target), "--from", a], {"tests/x"})
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(target.read_text()), {"tests/x": 12.3})
            self.assertIn("tests/gone", said)

    def test_it_needs_runs_or_folders_but_not_both(self):
        for argv in ([], ["--run", "1", "--from", "x"]):
            with self.assertRaises(SystemExit):
                self.refresh(argv, set())


class Committed(unittest.TestCase):
    def test_the_committed_file_names_every_unit_ci_linux_deals_and_no_other(self):
        keys = {u["key"] for u in CS.expected_units((ROOT / "scripts" / "ci-linux.sh").read_text(), str(ROOT))}
        have = set(json.loads((ROOT / "scripts" / "ci-shard-durations.json").read_text()))
        self.assertEqual(sorted(keys - have), [], "units with no time (refresh: scripts/ci-shard-durations.py --run ID)")
        self.assertEqual(sorted(have - keys), [], "times for units ci-linux.sh no longer has")


if __name__ == "__main__":
    unittest.main()
