#!/usr/bin/env python3
"""Pure tests for the proof runner's rules, the receipt checks and the receipt row. No I/O, no mocks, no stand-ins.

    python3 tests/suite-receipt/test_proof_run_pure.py
"""
import hashlib
import importlib.machinery
import importlib.util
import json
import math
import sys
import unittest
from pathlib import Path

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[2]
KERNEL = REPO / "dot_local/share/agent-harness/obligation_kernel"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


run = load("proof_run_pure", KERNEL / "proof_run.py")
receipt = load("proof_receipt_pure", KERNEL / "proof_receipt.py")
helper = load("suite_receipt_pure", REPO / "dot_local/bin/executable_suite-receipt")
sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731


class DeadlineRules(unittest.TestCase):
    def test_the_guards_off_mean_no_deadline(self):
        self.assertIsNone(run.deadline_for(True, None))
        self.assertIsNone(run.deadline_for(True, 2))

    def test_the_default_is_300_seconds(self):
        self.assertEqual(run.deadline_for(False, None), 300)

    def test_an_asked_deadline_can_only_lower_the_cap(self):
        self.assertEqual(run.deadline_for(False, 2), 2)
        self.assertEqual(run.deadline_for(False, 900), 300)

    def test_a_bad_asked_deadline_is_refused(self):
        for bad in (0, -1, float("nan"), float("inf"), True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                run.deadline_for(False, bad)


class CpuRules(unittest.TestCase):
    def test_cpu_util_is_the_share_of_all_cpus_to_three_places(self):
        self.assertEqual(run.cpu_util(40, 10, 8), 0.5)
        self.assertEqual(run.cpu_util(1, 3, 1), round(1 / 3, 3))

    def test_cpu_util_is_unknown_for_missing_or_unusable_input(self):
        self.assertIsNone(run.cpu_util(40, 0, 8))
        self.assertIsNone(run.cpu_util(None, 10, 8))
        self.assertIsNone(run.cpu_util(1, 10, None))
        self.assertIsNone(run.cpu_util(1, 10, 0))

    def test_the_idle_guard_fails_a_long_idle_run_on_more_than_one_slot(self):
        self.assertEqual(run.idle_reason(False, 40, 8, 0.05), "idle-cpu")
        self.assertEqual(run.idle_reason(False, 30, 8, 0.149), "idle-cpu")

    def test_the_idle_guard_passes_what_it_must_pass(self):
        self.assertIsNone(run.idle_reason(False, 5, 8, 0.05))        # a fast wiring proof
        self.assertIsNone(run.idle_reason(False, 40, 4, 0.05))       # one slot
        self.assertIsNone(run.idle_reason(False, 40, 8, 0.20))       # busy enough
        self.assertIsNone(run.idle_reason(False, 29.9, 8, 0.149))    # under 30 s
        self.assertIsNone(run.idle_reason(False, 40, 8, None))       # not measured
        self.assertIsNone(run.idle_reason(True, 40, 8, 0.05))        # switched off

    def test_cpus_come_from_cgroup_cpu_max(self):
        self.assertEqual(run.cpus_of("200000 100000", 16), 2)
        self.assertEqual(run.cpus_of("150000 100000", 16), 2)        # rounds up
        self.assertEqual(run.cpus_of("max 100000", 16), 16)
        self.assertIsNone(run.cpus_of(None, 16))
        self.assertIsNone(run.cpus_of("junk", 16))

    def test_cpu_seconds_come_from_usage_usec(self):
        self.assertEqual(run.cpu_usage_s("usage_usec 2500000\nuser_usec 1\n"), 2.5)
        self.assertIsNone(run.cpu_usage_s("user_usec 1\n"))
        self.assertIsNone(run.cpu_usage_s(None))


class ReceiptRow(unittest.TestCase):
    def test_every_row_has_the_four_fields_after_a_round_trip(self):
        rec = json.loads(json.dumps(helper.receipt_line("run", "pass", 0, {"seconds": 1.5})))
        for key in ("lane", "wall_s", "starts", "cpu_util"):
            self.assertIn(key, rec)
        self.assertEqual((rec["lane"], rec["wall_s"], rec["starts"]), ("suite", 1.5, 0))
        self.assertIsNone(rec["cpu_util"])

    def test_a_row_the_caller_fills_keeps_its_values(self):
        rec = helper.receipt_line("run", "pass", 0, {"seconds": 2, "starts": 1, "wall_s": 3.0, "cpu_util": 0.25})
        self.assertEqual((rec["starts"], rec["wall_s"], rec["cpu_util"]), (1, 3.0, 0.25))


class Settle(unittest.TestCase):
    RESULT = {"ok": True, "outcome": "pass", "exit": 0, "reasons": [], "suite": "pr2b-proof", "tree": "t", "key": "k"}

    def test_a_written_row_changes_nothing(self):
        self.assertEqual(helper.settle(self.RESULT, True, True), (self.RESULT, False, None))

    def test_an_unwritten_fresh_pass_fails_and_is_forgotten(self):
        out, unlink, note = helper.settle(self.RESULT, False, True)
        self.assertEqual((out["ok"], out["exit"], out["outcome"], out["reasons"]), (False, 3, "execution-failure", ["log-write-failed"]))
        self.assertEqual(out["prior"], {"outcome": "pass", "exit": 0, "reasons": []})
        self.assertEqual((out["suite"], out["tree"], out["key"]), ("pr2b-proof", "t", "k"))
        self.assertTrue(unlink)
        self.assertIn("cannot write suite-receipts.jsonl (run was pass", note or "")

    def test_an_unwritten_cache_hit_fails_but_keeps_its_receipt(self):
        hit = dict(self.RESULT, outcome="hit")
        out, unlink, _ = helper.settle(hit, False, False)
        self.assertEqual(out["exit"], 3)
        self.assertFalse(unlink)


def good_receipt(off=False):
    """A runner receipt that passes check_receipt for the want() below."""
    cgroup = "0::/pod"
    return {"ok": True, "reasons": [], "nonce": "n", "runner_sha256": None, "cmd": ["sh", "-c", "x"], "exit": 0,
            "skip_parser": "declared", "skips": 0, "home_removed": True, "output_bytes": 2, "output_sha256": sha(b"ok"),
            "env_names": [], "env_sha256": sha(b"{}"), "watched_before": {}, "watched_after": {}, "hostname": "kgate-1-2",
            "cgroup": cgroup, "cgroup_sha256": sha(cgroup.encode()), "deadline_off": off, "deadline_s": None if off else 300,
            "wall_s": 5.0, "cpu_util": 0.5}


def want(off=False):
    return {"nonce": "n", "runner_sha": "a" * 64, "parser": "declared", "cmd": ["sh", "-c", "x"], "env": {}, "watch": {},
            "pod": "kgate-1-2", "deadline_off": off}


class ReceiptChecks(unittest.TestCase):
    def check(self, rec, off=False):
        return receipt.check_receipt(rec, b"ok", want(off))

    def test_a_good_receipt_passes_on_and_off(self):
        self.assertEqual(self.check(good_receipt()), [])
        self.assertEqual(self.check(good_receipt(True), True), [])

    def test_a_guard_setting_that_differs_is_refused(self):
        self.assertIn("deadline-mismatch", self.check(good_receipt(True), False))

    def test_wall_s_must_be_a_finite_non_negative_number(self):
        for bad in (True, float("nan"), -1, "5"):
            with self.subTest(bad=bad):
                self.assertIn("wall-s-invalid", self.check(dict(good_receipt(), wall_s=bad)))

    def test_deadline_s_must_be_in_range_when_on(self):
        for bad in (0, 9999, None):
            with self.subTest(bad=bad):
                self.assertIn("deadline-s-invalid", self.check(dict(good_receipt(), deadline_s=bad)))

    def test_deadline_s_must_be_null_when_off(self):
        self.assertIn("deadline-s-invalid", self.check(dict(good_receipt(True), deadline_s=300), True))

    def test_runner_reasons_reach_the_host_reasons(self):
        self.assertEqual(self.check(dict(good_receipt(), ok=False, reasons=["deadline"])), ["runner-not-ok", "deadline"])


class ArgvAndKey(unittest.TestCase):
    ARGV = ["kgate", "--cpu", "4", "--", "x"]
    BINDING = {"watches": [], "env": {}}

    def test_the_off_flag_sits_right_after_the_nonce(self):
        out = receipt.obl_argv(self.ARGV, b"print(1)", "declared", self.BINDING, "N", True)
        self.assertEqual(out[out.index("--nonce") + 2], "--deadline-off")

    def test_without_the_off_flag_the_argv_is_unchanged(self):
        out = receipt.obl_argv(self.ARGV, b"print(1)", "declared", self.BINDING, "N")
        self.assertNotIn("--deadline-off", out)


if __name__ == "__main__":
    unittest.main()
