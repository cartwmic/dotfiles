"""Black-box test for dot_local/bin/executable_decisions-scan with a scripted judge (DECISIONS_SCAN_JUDGE), so no model runs.

What these tests hold: when the scan asks the judge, what it sends, which answers count (a choice counts only when its quote is found in the change), how a bad answer or a broken
setup ends (exit 2, never a pass), and the log line. Whether the real judge finds the right choices is shown by running it on real records (the PR's Proven section), not here.

    python3 -m unittest discover -s tests/decisions-scan -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402
SCRIPT = ROOT / "dot_local/bin/executable_decisions-scan"
BRIEF = ROOT / "dot_local/share/agent-harness/reviewer-brief.md.tmpl"

# A judge stand-in: keeps the prompt it was given and prints JUDGE_DIR/answer (exit JUDGE_DIR/code, 0 without the file).
JUDGE = """#!/bin/sh
cat > "$JUDGE_DIR/prompt"
cat "$JUDGE_DIR/answer"
exit "$(cat "$JUDGE_DIR/code" 2>/dev/null || echo 0)"
"""

DIFF = "diff --git a/x.sh b/x.sh\n+++ b/x.sh\n+skip_when_receipt_exists()\n+echo 'the suite is skipped on main when a receipt exists'\n"
BODY = "## What this does\n\nThe job skips npm test on main when a receipt exists.\n"
ISSUE = "The release gate should accept the receipt.\n"


class DecisionsScan(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="decisions-scan-test-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "judge").write_text(JUDGE, encoding="utf-8")
        (self.dir / "judge").chmod(0o755)
        for name, text in (("diff", DIFF), ("body", BODY), ("issue", ISSUE)):
            (self.dir / name).write_text(text, encoding="utf-8")

    def record(self, line="Decisions: none material", extra=""):
        (self.dir / "record").write_text("# Agent record\n\nPromises: none, x\n\n%s\n%s" % (extra, line + "\n" if line else ""), encoding="utf-8")

    def answer(self, choices, code=0):
        (self.dir / "answer").write_text(choices if isinstance(choices, str) else json.dumps({"choices": choices}), encoding="utf-8")
        (self.dir / "code").write_text(str(code), encoding="utf-8")

    def run_scan(self, *extra, brief=BRIEF, profile="axon-work-computer"):
        env = dict(os.environ, AGENT_HARNESS_PROFILE=profile, DECISIONS_SCAN_JUDGE=str(self.dir / "judge"), JUDGE_DIR=str(self.dir), DECISIONS_SCAN_BRIEF=str(brief), XDG_STATE_HOME=str(self.dir / "state"))
        return inproc.run(SCRIPT, "--record", str(self.dir / "record"), "--diff", str(self.dir / "diff"), "--body", str(self.dir / "body"), "--issue", str(self.dir / "issue"), *extra, timeout=60, env=env)

    def log_rows(self):
        path = self.dir / "state/decisions-scan/log.jsonl"
        return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    GOOD = {"choice": "the suite is skipped on main", "quote": "the suite is skipped on main when a receipt exists", "why_material": "main's green no longer means the suite ran"}

    def test_a_choice_with_a_quote_from_the_diff_is_reported_with_exit_1(self):
        self.record()
        self.answer([self.GOOD])
        r = self.run_scan()
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("finds 1 material choice", r.stdout)
        self.assertIn("quote: the suite is skipped on main when a receipt exists", r.stdout)
        self.assertIn("Not material, not logged:", r.stdout)  # the way to clear it is in the output
        (row,) = self.log_rows()
        self.assertEqual((row["outcome"], row["flagged"], row["asked"]), ("flagged", 1, 1))

    def test_the_fix_hint_names_the_ledger_on_work_and_not_on_personal(self):
        self.record()
        self.answer([self.GOOD])
        work = self.run_scan()
        self.assertEqual(work.returncode, 1, work.stderr)
        self.assertIn("ledger decide", work.stdout)
        personal = self.run_scan(profile="personal")
        self.assertEqual(personal.returncode, 1, personal.stderr)
        self.assertNotIn("ledger", personal.stdout)
        self.assertIn("Not material, not logged:", personal.stdout)

    def test_help_on_personal_names_no_ledger_and_still_says_how_to_record_a_choice(self):
        r = self.run_scan("--help", profile="personal")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("ledger", (r.stdout + r.stderr).lower())
        self.assertIn("Not material, not logged", r.stdout)

    def test_the_profile_file_chezmoi_renders_decides_when_the_environment_names_none(self):
        """With no AGENT_HARNESS_PROFILE the hint follows ~/.local/share/agent-harness/hooks/profile, and no file is the work behaviour."""
        self.record()
        self.answer([self.GOOD])
        home = self.dir / "home"
        (home / ".local/share/agent-harness/hooks").mkdir(parents=True)
        for text, ledger in (("personal\n", False), ("axon-work-computer\n", True), (None, True)):
            profile_file = home / ".local/share/agent-harness/hooks/profile"
            profile_file.unlink(missing_ok=True)
            if text:
                profile_file.write_text(text)
            env = {k: v for k, v in os.environ.items() if k != "AGENT_HARNESS_PROFILE"}
            env.update(HOME=str(home), DECISIONS_SCAN_JUDGE=str(self.dir / "judge"), JUDGE_DIR=str(self.dir), DECISIONS_SCAN_BRIEF=str(BRIEF), XDG_STATE_HOME=str(self.dir / "state"))
            argv = ["python3", str(SCRIPT), "--record", str(self.dir / "record"), "--diff", str(self.dir / "diff"), "--body", str(self.dir / "body"), "--issue", str(self.dir / "issue")]
            r = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env)
            with self.subTest(profile_file=text):
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertEqual("ledger decide" in r.stdout, ledger, r.stdout)

    def test_the_quote_may_come_from_the_description_or_the_issue_and_white_space_does_not_matter(self):
        self.record()
        self.answer([dict(self.GOOD, quote="The job   skips npm test\non main")])
        self.assertEqual(self.run_scan().returncode, 1)
        self.answer([dict(self.GOOD, quote="should accept the receipt")])
        self.assertEqual(self.run_scan().returncode, 1)

    def test_a_choice_whose_quote_is_not_in_the_change_does_not_count(self):
        self.record()
        self.answer([dict(self.GOOD, quote="a line the model made up")])
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("none with a quote found", r.stdout)
        self.assertEqual(self.log_rows()[-1]["outcome"], "clear")

    def test_a_very_short_quote_proves_nothing(self):
        self.record()
        self.answer([dict(self.GOOD, quote="the")])
        self.assertEqual(self.run_scan().returncode, 0)

    def test_no_choices_is_a_pass(self):
        self.record()
        self.answer([])
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("no material choice found beyond the record", r.stdout)

    def test_a_record_that_cites_decisions_is_not_scanned(self):
        self.record("Decisions: #12 #13")
        r = self.run_scan()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not run: the record's Decisions line cites decisions", r.stdout)
        self.assertFalse((self.dir / "prompt").exists())  # no model run
        self.assertEqual(self.log_rows()[-1]["outcome"], "skipped")

    def test_plain_none_is_scanned_like_none_material(self):
        self.record("Decisions: none")
        self.answer([self.GOOD])
        self.assertEqual(self.run_scan().returncode, 1)

    def test_a_record_with_no_decisions_line_is_left_to_pr_body_check(self):
        self.record(line="")
        r = self.run_scan()
        self.assertEqual(r.returncode, 0)
        self.assertIn("no Decisions line", r.stdout)
        self.assertFalse((self.dir / "prompt").exists())

    def test_the_prompt_carries_the_definition_from_the_brief_the_change_and_the_declared_items(self):
        self.record(extra="Decisions in words\n\n- Not material, not logged: the retry count, a detail\n- A real choice\n\n")
        self.answer([])
        self.run_scan()
        prompt = (self.dir / "prompt").read_text(encoding="utf-8")
        material = next(l.strip() for l in BRIEF.read_text(encoding="utf-8").splitlines() if l.lstrip().startswith("- Material means"))
        self.assertIn(material, prompt)  # read from the brief, not copied into the script
        self.assertIn(DIFF, prompt)
        self.assertIn(BODY, prompt)
        self.assertIn(ISSUE, prompt)
        self.assertIn("- Not material, not logged: the retry count, a detail", prompt.split("already declared")[1].split("=== AGENT RECORD")[0])
        self.assertNotIn("- A real choice", prompt.split("already declared")[1].split("=== AGENT RECORD")[0])

    def test_a_brief_without_the_definition_is_an_error_not_a_pass(self):
        self.record()
        empty = self.dir / "brief.md"
        empty.write_text("# nothing here\n", encoding="utf-8")
        r = self.run_scan(brief=empty)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Material means", r.stderr)

    def test_an_answer_that_is_not_the_json_asked_for_is_an_error(self):
        self.record()
        self.answer("I think there is no problem here.")
        r = self.run_scan()
        self.assertEqual(r.returncode, 2)
        self.assertIn("not the JSON object asked for", r.stderr)
        self.assertEqual(self.log_rows()[-1]["outcome"], "failed")

    def test_a_judge_that_fails_is_an_error(self):
        self.record()
        self.answer("", code=3)
        r = self.run_scan()
        self.assertEqual(r.returncode, 2)
        self.assertIn("exited 3", r.stderr)

    def test_a_crash_is_exit_2_and_a_failed_row_never_exit_1(self):
        # exit 1 is the flag; the log's flag count decides the switch to refuse, so an unexpected error (here a brief that does not exist) must not look like one
        self.record()
        self.answer([self.GOOD])
        r = self.run_scan(brief=self.dir / "no-such-brief.md")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("unexpected error: FileNotFoundError", r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        (row,) = self.log_rows()
        self.assertEqual((row["outcome"], row["flagged"]), ("failed", 0))

    def test_a_missing_judge_is_an_error(self):
        self.record()
        env = dict(os.environ, DECISIONS_SCAN_JUDGE=str(self.dir / "nope"), DECISIONS_SCAN_BRIEF=str(BRIEF), XDG_STATE_HOME=str(self.dir / "state"))
        r = subprocess.run(["python3", str(SCRIPT), "--record", str(self.dir / "record"), "--diff", str(self.dir / "diff")], capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(r.returncode, 2)
        self.assertIn("could not run", r.stderr)

    def test_a_missing_file_and_a_bad_option_are_errors(self):
        self.record()
        self.assertEqual(self.run_scan("--issue", str(self.dir / "absent")).returncode, 2)
        r = subprocess.run(["python3", str(SCRIPT), "--nope", "x"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
