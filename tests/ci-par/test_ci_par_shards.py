"""scripts/ci-par.py CI_SHARD=K/N: the units (build_units), their dealing (deal), and a run of each share.

The CI `tests` job runs scripts/ci-linux.sh as 4 shards. Each shard does units[K-1::N] of the units, longest first by scripts/ci-shard-durations.json (kgate-split's
durations format). These tests keep the promise scripts/check-shards.py checks in CI: the shares together are every unit once, the list does not change when
CI_SHARD is unset, and a split suite's parts can run on different shards and still run every test id once.
"""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[2] / "scripts" / "ci-par.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("ci_par_shards_under_test", RUNNER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ns(**kw):
    base = dict(per_test=[], split=[], shards=None, suites=[])
    base.update(kw)
    return argparse.Namespace(**base)


def suite_text(n, prefix="t"):
    """A test module with n test methods that each pass."""
    body = "".join(f"    def test_{prefix}{i}(self):\n        self.assertTrue(True)\n" for i in range(n))
    return "import unittest\nclass T(unittest.TestCase):\n" + body


class BuildUnitsTest(unittest.TestCase):
    mod = load_runner()

    def test_the_unit_list_names_each_per_test_dir_each_part_each_kgate_part_and_each_plain_suite_in_run_order(self):
        units = self.mod.build_units(ns(per_test=["pt"], split=[["2", "tests/a"], ["3", "tests/b:test_x*.py"]], shards=["2", "tests/k"], suites=["tests/c", "tests/d:test_y.py"]))
        self.assertEqual([u["key"] for u in units], [
            "pt", "tests/a [part 1 of 2]", "tests/a [part 2 of 2]", "tests/b:test_x*.py [part 1 of 3]", "tests/b:test_x*.py [part 2 of 3]",
            "tests/b:test_x*.py [part 3 of 3]", "tests/k [part 1 of 2]", "tests/k [part 2 of 2]", "tests/c", "tests/d:test_y.py"])
        self.assertEqual([u["parent"] for u in units][:3], ["pt", "tests/a", "tests/a"])
        self.assertEqual({u["kind"] for u in units}, {"per-test", "split", "shards", "suite"})

    def test_a_plain_suite_list_is_the_same_list_it_always_was(self):
        self.assertEqual([u["key"] for u in self.mod.build_units(ns(suites=["x", "y", "z"]))], ["x", "y", "z"])

    def test_the_real_runner_script_lists_its_units_once_each(self):
        text = (RUNNER.parent / "ci-linux.sh").read_text()
        spec = importlib.util.spec_from_file_location("check_shards_for_units", RUNNER.parent / "check-shards.py")
        cs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cs)
        keys = [u["key"] for u in cs.expected_units(text, str(RUNNER.parents[1]))]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertIn("tests/agent-desktop [part 1 of 3]", keys)
        self.assertIn("tests/kgate [part 2 of 2]", keys)


class DealTest(unittest.TestCase):
    mod = load_runner()

    def units(self, n):
        return self.mod.build_units(ns(suites=[f"s{i}" for i in range(n)]))

    def test_every_unit_goes_to_exactly_one_of_the_shards(self):
        units = self.units(23)
        durations = {f"s{i}": (i * 7) % 13 + 0.5 for i in range(0, 23, 2)}
        for n in (1, 2, 3, 4, 7, 30):
            with self.subTest(shards=n):
                dealt = [u["key"] for k in range(1, n + 1) for u in self.mod.deal(units, durations, k, n)]
                self.assertEqual(sorted(dealt), sorted(u["key"] for u in units))

    def test_the_longest_unit_goes_first_and_the_shares_are_every_nth_of_the_longest_first_order(self):
        units = self.units(6)
        durations = {"s0": 1, "s1": 60, "s2": 5, "s3": 40, "s4": 30, "s5": 20}
        order = ["s1", "s3", "s4", "s5", "s2", "s0"]
        self.assertEqual([u["key"] for u in self.mod.deal(units, durations, 1, 3)], order[0::3])
        self.assertEqual([u["key"] for u in self.mod.deal(units, durations, 2, 3)], order[1::3])
        self.assertEqual([u["key"] for u in self.mod.deal(units, durations, 3, 3)], order[2::3])

    def test_a_unit_the_durations_do_not_name_counts_as_the_median(self):
        units = self.units(5)
        durations = {"s0": 10, "s1": 20, "s2": 30}   # median 20: s3 and s4 tie with s1, and the ties keep list order
        self.assertEqual([u["key"] for u in self.mod.deal(units, durations, 1, 1)], ["s2", "s1", "s3", "s4", "s0"])

    def test_no_durations_at_all_deals_in_list_order(self):
        self.assertEqual([u["key"] for u in self.mod.deal(self.units(4), {}, 2, 2)], ["s1", "s3"])

    def test_the_same_inputs_give_the_same_shares(self):
        units, durations = self.units(9), {"s3": 4, "s5": 9}
        self.assertEqual(self.mod.deal(units, durations, 2, 4), self.mod.deal(list(units), dict(durations), 2, 4))

    def test_shard_text_must_be_k_of_n(self):
        self.assertEqual(self.mod.parse_shard("2/4"), (2, 4))
        for bad in ("0/4", "5/4", "2", "a/b", "2/", "/4", "-1/4"):
            with self.subTest(text=bad):
                with self.assertRaises(ValueError):
                    self.mod.parse_shard(bad)

    def test_a_durations_file_is_one_object_of_keys_to_non_negative_seconds_and_a_missing_one_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            good, bad, worse = (Path(tmp) / n for n in ("good.json", "bad.json", "worse.json"))
            good.write_text('{"a": 1.5, "b": 0}')
            bad.write_text('["a"]')
            worse.write_text('{"a": -1}')
            self.assertEqual(self.mod.load_durations(str(good)), {"a": 1.5, "b": 0})
            self.assertEqual(self.mod.load_durations(str(Path(tmp) / "none.json")), {})
            for path in (bad, worse):
                with self.assertRaises(ValueError):
                    self.mod.load_durations(str(path))


class ShardRunTest(unittest.TestCase):
    """Runs the real ci-par.py on small suites: with CI_SHARD unset, and as shard 1/2 and 2/2."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for name, n in (("alpha", 2), ("beta", 3), ("spl", 4), ("kg", 6)):
            (self.root / name).mkdir()
            (self.root / name / f"test_{name}.py").write_text(suite_text(n, name))
        (self.root / "dur.json").write_text("{}")

    def tearDown(self):
        self.tmp.cleanup()

    def run_runner(self, *args, shard=None, extras=False, out="report.json"):
        env = dict(os.environ, CI_SHARD_REPORT=str(self.root / out), CI_SHARD_DURATIONS=str(self.root / "dur.json"))
        env.pop("CI_SHARD", None)
        if shard:
            env["CI_SHARD"] = shard
        if extras:
            env["CI_SHARD_EXTRAS"] = "1"
        r = subprocess.run([sys.executable, str(RUNNER), *args], cwd=self.root, capture_output=True, text=True, timeout=120, env=env)
        report = json.loads((self.root / out).read_text()) if (self.root / out).exists() else None
        return r.returncode, r.stdout + r.stderr, report

    ARGS = ["--split", "2", "spl", "--shards", "2", "kg", "alpha", "beta"]

    def test_with_ci_shard_unset_every_unit_runs_and_the_report_lists_them_in_the_units_order(self):
        rc, out, report = self.run_runner(*self.ARGS)
        self.assertEqual(rc, 0, out)
        want = ["spl [part 1 of 2]", "spl [part 2 of 2]", "kg [part 1 of 2]", "kg [part 2 of 2]", "alpha", "beta"]
        self.assertEqual(report["assigned"], want)
        self.assertEqual(sorted(report["ran"]), sorted(want))
        self.assertIsNone(report["shard"])
        self.assertFalse(report["extras"])
        self.assertEqual(set(report["secs"]), set(want))
        self.assertIn("4 ran", out.split("spl:")[1] if "spl:" in out else out)   # the split suite's four ids

    def test_two_shards_together_run_every_unit_once_and_every_test_id_once(self):
        rc0, out0, whole = self.run_runner(*self.ARGS)
        self.assertEqual(rc0, 0, out0)
        rc1, out1, one = self.run_runner(*self.ARGS, shard="1/2", out="r1.json")
        rc2, out2, two = self.run_runner(*self.ARGS, shard="2/2", out="r2.json", extras=True)
        self.assertEqual((rc1, rc2), (0, 0), out1 + out2)
        self.assertEqual(sorted(one["assigned"] + two["assigned"]), sorted(whole["assigned"]))
        self.assertFalse(set(one["assigned"]) & set(two["assigned"]))
        self.assertEqual(sorted(one["ran"] + two["ran"]), sorted(whole["ran"]))
        self.assertEqual((one["shard"], two["shard"]), ("1/2", "2/2"))
        self.assertEqual((one["extras"], two["extras"]), (False, True))
        self.assertIn("ci-par: shard 1/2:", out1)

        def ran_counts(out):
            return {k.strip(): int(v.split()[0]) for k, v in (line.split(":", 1) for line in out.splitlines() if " ran, " in line)}
        whole_counts, merged = ran_counts(out0), {}
        for part in (ran_counts(out1), ran_counts(out2)):
            for k, v in part.items():
                merged[k] = merged.get(k, 0) + v
        self.assertEqual(merged, whole_counts)
        self.assertEqual(sum(whole_counts.values()), 4 + 6 + 2 + 3)

    def test_the_parts_of_a_split_suite_can_land_on_different_shards_and_keep_their_names(self):
        (self.root / "dur.json").write_text(json.dumps({"spl [part 1 of 2]": 90, "spl [part 2 of 2]": 80, "alpha": 1, "beta": 1, "kg [part 1 of 2]": 1, "kg [part 2 of 2]": 1}))
        _, _, one = self.run_runner("--split", "2", "spl", "alpha", shard="1/2", out="r1.json")
        _, _, two = self.run_runner("--split", "2", "spl", "alpha", shard="2/2", out="r2.json")
        self.assertEqual(one["assigned"][0], "spl [part 1 of 2]")
        self.assertEqual(two["assigned"][0], "spl [part 2 of 2]")
        self.assertEqual(one["ran"], sorted(one["assigned"]))
        self.assertEqual(two["ran"], sorted(two["assigned"]))

    def test_a_shard_with_nothing_dealt_to_it_still_reports_and_passes(self):
        rc, out, report = self.run_runner("alpha", shard="2/2")
        self.assertEqual(rc, 0, out)
        self.assertEqual(report["assigned"], [])

    def test_units_lists_without_opening_the_hold_file_and_a_run_with_a_missing_hold_file_is_refused(self):
        r = subprocess.run([sys.executable, str(RUNNER), "--units", "--shards", "2", "kg", "--hold-file", str(self.root / "missing.txt"), "alpha"],
                           cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([u["key"] for u in json.loads(r.stdout)["units"]], ["kg [part 1 of 2]", "kg [part 2 of 2]", "alpha"])
        rc, out, _ = self.run_runner("--shards", "2", "kg", "--hold-file", str(self.root / "missing.txt"))
        self.assertEqual(rc, 2, out)
        self.assertIn("--hold-file", out)

    def test_the_suites_a_shard_runs_do_not_inherit_the_shard_settings(self):
        """A test that runs ci-par (tests/ci-par does) must not deal by this run's shard, nor write this run's report."""
        (self.root / "env").mkdir()
        (self.root / "env" / "test_env.py").write_text(textwrap.dedent("""\
            import os, unittest
            class T(unittest.TestCase):
                def test_no_shard_settings(self):
                    left = [k for k in os.environ if k.startswith("CI_SHARD")]
                    self.assertEqual(left, [])
            """))
        rc, out, report = self.run_runner("env", shard="1/1", extras=True)
        self.assertEqual(rc, 0, out)
        self.assertTrue(report["extras"])   # the report still says what the run was told

    def test_a_bad_ci_shard_is_refused(self):
        for bad in ("3/2", "x", "0/2"):
            with self.subTest(text=bad):
                rc, out, _ = self.run_runner("alpha", shard=bad)
                self.assertEqual(rc, 2, out)
                self.assertIn("CI_SHARD", out)

    def test_a_failing_suite_on_a_shard_makes_that_shard_exit_one_and_names_it(self):
        (self.root / "bad").mkdir()
        (self.root / "bad" / "test_bad.py").write_text(textwrap.dedent("""\
            import unittest
            class T(unittest.TestCase):
                def test_no(self):
                    self.fail("marker-from-bad")
            """))
        rc, out, report = self.run_runner("bad", shard="1/1")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL bad (exit 1", out)
        self.assertEqual(report["failed"], 1)


if __name__ == "__main__":
    unittest.main()
