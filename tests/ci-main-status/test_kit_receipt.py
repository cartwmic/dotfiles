"""`ci-main-status --merge-gate cartwmic/agent-kit --pr N`: the kgate whole-suite run on the pull request's head is the receipt.

Runs the real script against the fake gh of test_ci_main_status and a kgate log fixture.
"""
import json
import unittest
from pathlib import Path

from test_ci_main_status import Fixture, git, run
from test_kit_suite_forms import ACCEPTED, REFUSED
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

KIT = "cartwmic/agent-kit"
SUITE = "sh -c 'npm ci && npm run typecheck && npm test'"
PR = "7"


class KitReceipt(Fixture):
    def setUp(self):
        super().setUp()
        self.head = self.s1
        self.tree = git(self.src, "rev-parse", self.head + "^{tree}")
        self.runs = {KIT + "|unit.yml": [run(1, self.c3, "success")]}
        self.prs = {PR: {"headRefOid": self.head, "state": "OPEN"}}
        self.unit(("completed", "success"))
        self.kgate_log = self.tmp_path / "kgate.jsonl"
        self.env["CI_MAIN_STATUS_KGATE_LOG"] = str(self.kgate_log)

    @property
    def tmp_path(self):
        return self.src.parent

    def unit(self, state):
        status, conclusion = state
        self.check_runs = {KIT: {self.head: [{"id": 1, "name": "unit", "status": status, "conclusion": conclusion}]}}

    def kgate(self, *records):
        self.kgate_log.write_text("".join(json.dumps(r) + "\n" for r in records))

    def record(self, job="kgate-1", **fields):
        return {"id": job, "repo": "agent-kit", "head": self.head, "tree": self.tree, "cmd": SUITE, "ran": True, "exit": 0, **fields}

    def gate(self, *args):
        return self.status("--merge-gate", KIT, *args)

    def test_refuses_without_a_whole_suite_run_that_passed_on_the_head(self):
        other = "f" * 40
        cases = {
            "no record": [],
            "a run that failed": [self.record(exit=1)],
            "a cancelled run": [self.record(cancelled=True)],
            "a run that did not run": [self.record(ran=False)],
            "a run on another commit": [self.record(head=other)],
            "a run on the head with another tree": [self.record(tree=other)],
            "a filtered test run": [self.record(cmd="sh -c 'npm ci && npm run typecheck && npm test -- src/workflows'")],
            "a failure after a pass": [self.record("kgate-1"), self.record("kgate-2", exit=1)],
        }
        for name, records in cases.items():
            with self.subTest(name):
                self.kgate(*records)
                rc, out = self.gate("--pr", PR)
                self.assertEqual(rc, 1, out)
                self.assertIn(SUITE, out)

    def test_refuses_a_call_with_no_pr(self):
        self.kgate(self.record())
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn("--pr N", out)

    def test_passes_when_the_newest_matching_run_exited_0_on_the_head_and_its_tree(self):
        suites = {
            "the plain command": SUITE,
            "npm ci with flags": "sh -c 'npm ci --no-audit --no-fund && npm run typecheck && npm test'",
            "with build and smoke after": "sh -c 'npm ci && npm run typecheck && npm test && npm run build && npm run smoke'",
        }
        for name, cmd in suites.items():
            with self.subTest(name):
                self.kgate(self.record(cmd=cmd, job="kgate-pass"))
                rc, out = self.gate("--pr", PR)
                self.assertEqual(rc, 0, out)
                self.assertIn("kgate-pass", out)
        with self.subTest("a pass after a failure"):
            self.kgate(self.record("kgate-1", exit=1), self.record("kgate-2"))
            rc, out = self.gate("--pr", PR)
            self.assertEqual(rc, 0, out)

    def test_passes_only_when_the_unit_check_on_the_head_is_green(self):
        self.kgate(self.record())
        for name, state in {"pending": ("in_progress", None), "failed": ("completed", "failure")}.items():
            with self.subTest(name):
                self.unit(state)
                rc, out = self.gate("--pr", PR)
                self.assertEqual(rc, 1, out)
                self.assertIn("unit", out)
        with self.subTest("not reported"):
            self.check_runs = {KIT: {self.head: []}}
            rc, out = self.gate("--pr", PR)
            self.assertEqual(rc, 1, out)

    def last_row(self):
        return json.loads(Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()[-1])

    def test_every_call_leaves_a_row_saying_what_the_receipt_decided(self):
        cases = [
            ("a pass", [self.record("kgate-pass")], ("completed", "success"), ["--pr", PR], 0,
             {"result": "pass", "verdict": "GREEN", "kgate_job": "kgate-pass", "check": "pass", "head": self.head, "tree": self.tree}),
            ("no run", [], ("completed", "success"), ["--pr", PR], 1,
             {"result": "no-kgate-run", "verdict": "RED", "kgate_job": None, "head": self.head, "tree": self.tree}),
            ("a failed run", [self.record("kgate-bad", exit=1)], ("completed", "success"), ["--pr", PR], 1,
             {"result": "kgate-failed", "verdict": "RED", "kgate_job": "kgate-bad"}),
            ("unit not green", [self.record()], ("completed", "failure"), ["--pr", PR], 1,
             {"result": "check-not-green", "verdict": "RED", "check": "fail", "head": self.head, "tree": None}),
            ("no pr", [self.record()], ("completed", "success"), [], 1,
             {"result": "no-pr", "verdict": "RED", "pr": None, "head": None}),
        ]
        for name, records, unit, args, want_exit, want in cases:
            with self.subTest(name):
                self.kgate(*records)
                self.unit(unit)
                rc, out = self.gate(*args)
                self.assertEqual(rc, want_exit, out)
                row = self.last_row()
                self.assertEqual(row["exit"], want_exit)
                self.assertEqual(row["action"], "merge-gate")
                self.assertEqual(row["verdict"], want["verdict"], row)
                for key, value in want.items():
                    self.assertEqual(row["receipt"][key], value, (key, row))

    def test_a_widened_form_passes_the_gate(self):
        self.kgate(self.record("kgate-wide", cmd=ACCEPTED["build before typecheck"]))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 0, out)
        self.assertIn("kgate-wide", out)

    def test_a_refused_form_is_refused_by_the_gate_with_the_fix_and_the_other_forms(self):
        self.kgate(self.record("kgate-pipe", cmd=REFUSED["a pipe that hides the exit of npm test"]))
        rc, out = self.gate("--pr", PR)
        self.assertEqual(rc, 1, out)
        self.assertIn("no kgate run of the whole suite", out)
        self.assertIn("no `| tail`", out)
        self.assertEqual(self.last_row()["receipt"]["result"], "no-kgate-run")


if __name__ == "__main__":
    unittest.main()
