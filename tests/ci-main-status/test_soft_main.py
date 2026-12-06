"""`ci-main-status --merge-gate` for dotfiles and agent-kit (rows with "soft_main"): a red main no longer holds a pull request.

The promise under test: with automatic CI off, a red, untested or missing main run (hidden reds and the `Handles:` rule included) adds one
WARNING line and exits 0, and the same call with CI_MAIN_STATUS_STRICT=1 (the old gate, which test_ci_main_status.py and the files that
import it run) still refuses. A read that fails (ERROR), a deploy (--tip), a plain status, the fix PR's own pass line, a repo without
"soft_main" and agent-kit's kgate whole-suite receipt all stay as they were.
Same fake `gh` and real git as test_ci_main_status.py.
"""
import importlib.machinery
import importlib.util
import json
import os
import types
import unittest
from pathlib import Path

from test_ci_main_status import KIT_FILES, SCRIPT, Fixture, ci_jobs, commit, git, names, run, steps
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

DOTFILES = "cartwmic/dotfiles|ci.yml"
KIT = "cartwmic/agent-kit"
SUITE = "sh -c 'npm ci && npm run typecheck && npm test'"
WARNING = "merge-gate: WARNING"


class Soft(Fixture):
    def setUp(self):
        super().setUp()
        self.env.pop("CI_MAIN_STATUS_STRICT")   # the real default: soft on for the table rows that ask for it
        if os.environ.get("SOFT_MAIN_SCRIPT"):   # a red control: run these tests against another copy of the script (the one before this change); they must fail
            self.script_path = os.environ["SOFT_MAIN_SCRIPT"]

    def strict(self):
        self.env["CI_MAIN_STATUS_STRICT"] = "1"


class DotfilesRedMain(Soft):
    def setUp(self):
        super().setUp()
        self.dotfiles_runs([run(2, self.c3, "failure", age=5), run(1, self.c2, "success", age=1)])
        self.prs = {"7": {"files": [{"path": "docs/notes.md"}], "changedFiles": 1, "headRefOid": self.c2, "headRefName": "other",
                          "commits": [{"messageHeadline": "docs", "messageBody": ""}], "body": "a description", "state": "OPEN"}}   # PR 7 names no red

    def test_a_red_main_warns_in_one_line_and_exits_0_for_a_pull_request_that_does_not_name_it(self):
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn("dotfiles: RED", out)   # the verdict is still printed
        self.assertEqual(len([l for l in out.splitlines() if WARNING in l]), 1, out)
        self.assertNotIn("is not a fix for this red:", out)   # the old refusal sentence; the stderr line now says "note:"

    def hidden_rows(self):
        return [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()]

    def test_a_waved_through_red_is_one_countable_line_with_soft_pass_and_a_refused_call_is_not(self):
        self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(self.hidden_rows()[-1]["soft_pass"], {"main_red": True, "unit_check": None})
        self.strict()
        self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertIsNone(self.hidden_rows()[-1]["soft_pass"])   # exit 1: nothing was let through
        count = [r for r in self.hidden_rows() if r["soft_pass"] is not None]   # the usage text's jq query counts exactly these
        self.assertEqual(len(count), 1)

    def test_a_pull_request_that_is_not_open_is_not_let_through_a_red_main(self):
        self.prs["7"]["state"] = "MERGED"
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("PR #7 is not open", out)
        self.assertNotIn(WARNING, out)

    def test_the_soft_note_names_no_route_to_pass_and_no_handles_advice(self):
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn("note: --pr 7 is no fix for this red", out)
        self.assertNotIn("Merged-over", out)
        self.assertNotIn("Handles:", out)

    def test_the_same_call_with_the_strict_gate_still_refuses(self):   # the RED control: what the code did before
        self.strict()
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertNotIn(WARNING, out)

    def test_a_red_main_with_no_pr_warns_and_exits_0(self):
        rc, out = self.status("--merge-gate", "dotfiles")
        self.assertEqual(rc, 0, out)
        self.assertIn(WARNING, out)

    def test_a_deploy_and_a_plain_status_still_stop_at_red(self):
        for args in (("--tip", "dotfiles"), ("dotfiles",)):
            with self.subTest(args):
                rc, out = self.status(*args)
                self.assertEqual(rc, 1, out)
                self.assertNotIn(WARNING, out)

    def test_a_main_that_cannot_be_read_still_refuses(self):
        self.failing = ["cartwmic/dotfiles"]
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("cannot read state", out)
        self.assertNotIn(WARNING, out)

    def test_the_pin_fix_pull_request_still_passes_by_its_own_line_and_gets_no_warning(self):
        git(self.src, "switch", "-q", "-c", "fix", self.c3)
        (self.src / "pins.txt").write_text("pins\n")
        git(self.src, "add", "pins.txt")
        head = commit(self.src, "the pin fix")
        git(self.src, "switch", "-q", "main")
        own = run(3, head, "success", event="pull_request", age=7, branch="fix")
        self.dotfiles_runs([run(2, self.c3, "failure", age=5), run(1, self.c2, "success", age=1), own])
        self.jobs = {"2": [*ci_jobs(steps(pins="failure", linux="skipped")), {"name": "mise-tests", "conclusion": "success", "steps": []}],
                     "3": [*ci_jobs(steps()), {"name": "mise-tests", "conclusion": "skipped", "steps": []}]}
        self.prs = {"7": {"files": [{"path": f} for f in KIT_FILES], "changedFiles": len(KIT_FILES), "headRefOid": head, "headRefName": "fix", "state": "OPEN", **names(self.c3)}}
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn("merge-gate: PR #7 is the pin fix for this red", out)
        self.assertNotIn(WARNING, out)
        self.assertIsNone(self.hidden_rows()[-1]["soft_pass"])   # a real fix is not a let-through red

    def test_a_repo_without_soft_main_still_refuses_a_red_main(self):
        self.runs = {"cartwmic/loop-engine|ci.yml": [run(2, self.c3, "failure", age=5), run(1, self.c2, "success", age=1)]}
        rc, out = self.status("--merge-gate", "loop-engine")
        self.assertEqual(rc, 1, out)
        self.assertNotIn(WARNING, out)

    def test_an_untested_main_still_exits_0(self):   # already true before this change; kept so the soft gate cannot make it worse
        self.dotfiles_runs([run(1, self.c2, "success")])
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn("UNTESTED", out)

    def test_a_hidden_red_warns_too(self):
        self.env["CI_MAIN_STATUS_SINCE"] = self.c1   # grandfather nothing: the red below the newest green is read as hidden
        self.dotfiles_runs([run(3, self.c3, "success", age=3), run(2, self.c2, "failure", age=2), run(1, self.c1, "success", age=1)])
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn(WARNING, out)
        self.strict()
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 1, out)

    def test_a_hidden_red_that_is_not_the_newest_run_prints_no_handles_or_issue_advice_and_one_note(self):
        self.env["CI_MAIN_STATUS_SINCE"] = self.c1
        self.dotfiles_runs([run(3, self.c3, "success", age=3), run(2, self.c2, "failure", age=2), run(1, self.c1, "success", age=1)])
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 unhandled red(s) on main", out)   # the red is still named
        for advice in ("Handles:", "gh issue create", "to clear it", "short sha", "Quicker", "rerun:", "Merged-over"):
            self.assertNotIn(advice, out)
        self.assertEqual(out.count("note: --pr 7"), 1, out)   # one line for the call, not one per rule tried

    def test_the_strict_gate_still_prints_the_handles_advice_for_that_hidden_red(self):   # the RED control for the case above
        self.env["CI_MAIN_STATUS_SINCE"] = self.c1
        self.dotfiles_runs([run(3, self.c3, "success", age=3), run(2, self.c2, "failure", age=2), run(1, self.c1, "success", age=1)])
        self.strict()
        rc, out = self.status("--merge-gate", "dotfiles", "--pr", "7")
        self.assertEqual(rc, 1, out)
        self.assertIn("Handles:", out)


class KitReceipt(Soft):
    def setUp(self):
        super().setUp()
        self.head = self.s1
        self.tree = git(self.src, "rev-parse", self.head + "^{tree}")
        self.prs = {"7": {"headRefOid": self.head, "state": "OPEN"}}
        self.kgate_log = Path(self.tmp.name) / "kgate.jsonl"
        self.env["CI_MAIN_STATUS_KGATE_LOG"] = str(self.kgate_log)
        self.runs = {KIT + "|unit.yml": [run(2, self.c3, "failure", age=5), run(1, self.c2, "success", age=1)]}
        self.unit(None)

    def unit(self, conclusion):
        """The `unit` check on the PR head: None is no check at all (nothing runs while automatic CI is off)."""
        self.check_runs = {KIT: {self.head: [] if conclusion is None else [{"id": 1, "name": "unit", "status": "completed", "conclusion": conclusion}]}}

    def kgate(self, *records):
        self.kgate_log.write_text("".join(json.dumps(r) + "\n" for r in records))

    def record(self, **fields):
        return {"id": "kgate-1", "repo": "agent-kit", "head": self.head, "tree": self.tree, "cmd": SUITE, "ran": True, "exit": 0, **fields}

    def gate(self):
        return self.status("--merge-gate", "agent-kit", "--pr", "7")

    def test_a_red_main_and_no_unit_check_on_the_head_warn_and_the_kgate_receipt_still_decides(self):
        self.kgate(self.record())
        rc, out = self.gate()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len([l for l in out.splitlines() if WARNING in l]), 2, out)   # the red main, and the missing check on the head
        self.assertIn("kgate-1", out)
        row = [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()][-1]
        self.assertEqual(row["soft_pass"], {"main_red": True, "unit_check": "pending"})   # no check on the head reads as pending   # the receipt's verdict in the row is GREEN; this field is what counts

    def pass_rows(self):
        """Every soft path, by construction: the row's soft_pass is set exactly when the strict gate's exit differs from the final one."""
        rows = [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()]
        return rows[-1]

    def both_exits(self):
        rc, out = self.gate()
        soft = self.pass_rows()
        self.strict()
        strict_rc, strict_out = self.gate()
        return rc, out, soft, strict_rc, strict_out

    def test_an_untested_main_and_no_unit_check_is_a_counted_soft_pass(self):   # r2.F1: check() returns 2 here and the merge gate turns it into 0 after the row
        self.runs = {KIT + "|unit.yml": [run(1, self.c2, "success")]}   # the tip has no run
        self.kgate(self.record())
        rc, out, row, strict_rc, strict_out = self.both_exits()
        self.assertEqual((rc, strict_rc), (0, 1), out + strict_out)
        self.assertEqual(row["exit"], 0)   # the row says what the call exited with
        self.assertEqual(row["soft_pass"], {"main_red": False, "unit_check": "pending"})

    def test_a_green_main_and_no_unit_check_is_a_counted_soft_pass(self):
        self.runs = {KIT + "|unit.yml": [run(1, self.c3, "success")]}
        self.kgate(self.record())
        rc, out, row, strict_rc, strict_out = self.both_exits()
        self.assertEqual((rc, strict_rc), (0, 1), out + strict_out)
        self.assertEqual(row["soft_pass"], {"main_red": False, "unit_check": "pending"})

    def test_an_untested_main_with_a_green_unit_check_passes_in_both_gates_and_is_not_counted(self):
        self.runs = {KIT + "|unit.yml": [run(1, self.c2, "success")]}
        self.unit("success")
        self.kgate(self.record())
        rc, out, row, strict_rc, strict_out = self.both_exits()
        self.assertEqual((rc, strict_rc), (0, 0), out + strict_out)
        self.assertIsNone(row["soft_pass"])   # the strict gate exits 0 too: nothing was let through

    def test_a_red_unit_check_on_the_head_warns_instead_of_refusing(self):
        self.kgate(self.record())
        self.unit("failure")
        rc, out = self.gate()
        self.assertEqual(rc, 0, out)

    def test_the_old_gate_refuses_a_missing_unit_check(self):   # the RED control
        self.strict()
        self.runs = {KIT + "|unit.yml": [run(1, self.c3, "success")]}   # main green, so only the head's check can refuse
        self.kgate(self.record())
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn("unit", out)

    def test_with_no_kgate_run_at_all_on_the_head_the_gate_still_refuses(self):
        self.kgate()
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn("no kgate run on this head and tree", out)

    CURATED = "npx vitest run src/a.test.ts src/b.test.ts"

    def row(self):
        return [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()][-1]

    def test_a_curated_set_that_passed_on_kgate_is_enough_and_the_line_names_its_commands(self):   # n6: the owner's "curated tests sets per pr"
        self.kgate(self.record(id="kgate-7", cmd=self.CURATED), self.record(id="kgate-8", cmd="npm run typecheck"))
        rc, out = self.gate()
        self.assertEqual(rc, 0, out)
        for text in (self.CURATED, "kgate-7", "npm run typecheck", "kgate-8"):
            self.assertIn(text, out)
        self.assertNotIn("posted kgate/whole-suite", out)   # a curated set never tells a release that the whole suite passed
        self.assertEqual(self.row()["soft_pass"]["curated"], True)
        self.assertEqual([c["cmd"] for c in self.row()["receipt"]["curated"]], [self.CURATED, "npm run typecheck"])

    def test_the_strict_gate_still_wants_the_whole_suite(self):   # the RED control for the curated rule
        self.strict()
        self.runs = {KIT + "|unit.yml": [run(1, self.c3, "success")]}
        self.unit("success")
        self.kgate(self.record(cmd=self.CURATED))
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)

    def test_a_curated_command_that_failed_refuses_until_its_rerun_passes(self):
        self.kgate(self.record(id="kgate-1", cmd=self.CURATED, exit=1), self.record(id="kgate-2", cmd="npm run typecheck"))
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)
        self.assertIn(self.CURATED, out)
        self.assertIsNone(self.row()["soft_pass"])
        self.kgate(self.record(id="kgate-1", cmd=self.CURATED, exit=1), self.record(id="kgate-3", cmd=self.CURATED), self.record(id="kgate-2", cmd="npm run typecheck"))
        rc, out = self.gate()
        self.assertEqual(rc, 0, out)

    def test_a_curated_run_on_another_head_or_tree_or_that_did_not_run_does_not_count(self):
        self.kgate(self.record(cmd=self.CURATED, head="b" * 40), self.record(cmd=self.CURATED, tree="c" * 40), self.record(cmd=self.CURATED, ran=False))
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)

    def test_a_whole_suite_pass_is_not_marked_curated(self):
        self.kgate(self.record())
        self.assertEqual(self.gate()[0], 0)
        self.assertNotIn("curated", self.row()["soft_pass"])

    def test_a_failed_kgate_run_still_refuses(self):
        self.kgate(self.record(exit=1))
        rc, out = self.gate()
        self.assertEqual(rc, 1, out)
        row = [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()][-1]
        self.assertIsNone(row["soft_pass"])   # refused: nothing was let through


class DefaultIsStrict(unittest.TestCase):
    """Soft mode is switched on by check() for one call. Code that runs without it (a caller that loads the script and calls a function directly) gets the strict gate."""

    def test_a_function_called_without_check_gives_the_handles_advice_and_does_not_fail_on_a_missing_flag(self):
        path = os.environ.get("SOFT_MAIN_SCRIPT") or str(SCRIPT)   # a red control: the copy of the script with the module-level default deleted
        loader = importlib.machinery.SourceFileLoader("ci_main_status_default_strict", path)
        script = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(script)
        sha = "a" * 40
        red = types.SimpleNamespace(label="unit", run_id=7)
        lines = script.hidden_block("dotfiles", script.REPOS["dotfiles"], [(sha, red, "a change")])
        self.assertIn(f"      Handles: {sha}", lines)   # the strict block: the advice soft mode drops
        self.assertFalse(script.SOFT_MAIN)


if __name__ == "__main__":
    unittest.main()
