"""`ci-main-status --tip dotfiles --contains SHA --curated`: main's head may be deployed for SHA on kgate receipts when no green run contains SHA.

The promise under test: with main's newest green commit below SHA, the answer is yes only when every pull request merged since that green commit has a green kgate
receipt for the head it merged at; a missing receipt, a red one and a receipt for an older head each refuse and name the pull request; a green run that contains SHA
still answers the plain question (--curated is asked only after that says no). Same fake `gh` and real git as test_ci_main_status.py.
"""
import json
import os
import unittest
from pathlib import Path

from test_ci_main_status import Fixture, git, run
import sys as _sys
from pathlib import Path as _Path
_sys.path.append(str(_Path(__file__).resolve().parents[1] / "support"))
from old_suite import pruned  # noqa: E402

CMD = "python3 tests/main-batch-run/test_main_batch_run.py"


class Curated(Fixture):
    def setUp(self):
        super().setUp()
        self.env.pop("CI_MAIN_STATUS_STRICT")
        if os.environ.get("CURATED_SCRIPT"):   # a red control: run these tests against another copy of the script (today's); they must fail
            self.script_path = os.environ["CURATED_SCRIPT"]
        self.kgate_log = Path(self.tmp.name) / "kgate.jsonl"
        self.env["CI_MAIN_STATUS_KGATE_LOG"] = str(self.kgate_log)
        self.dotfiles_runs([run(2, self.c3, "failure", age=5), run(1, self.c2, "success", age=1)])   # the newest green commit is c2; main's head c3 is red
        self.heads = {self.m: self.s1, self.c3: self.c1}   # the head each merge commit's pull request merged at (any commits that exist will do)
        self.numbers = {self.m: 11, self.c3: 12}
        self.records = []
        self.give_pulls()

    def give_pulls(self, **drop):
        self.commit_pulls = {c: [{"number": self.numbers[c], "merged_at": "2026-11-11T10:00:00Z", "merge_commit_sha": c, "head": {"sha": self.heads[c]}}]
                             for c in self.heads if c not in drop}
        self.pull_commits = {}

    def receipt(self, head, cmd=CMD, exit=0, **fields):
        self.records.append({"id": f"kgate-{len(self.records) + 1}", "repo": "dotfiles", "head": head, "tree": git(self.src, "rev-parse", head + "^{tree}"),
                             "cmd": cmd, "ran": True, "exit": exit, **fields})
        self.kgate_log.write_text("".join(json.dumps(r) + "\n" for r in self.records))

    def curated(self, sha=None):
        return self.status("--tip", "dotfiles", "--contains", sha or self.m, "--curated")

    def rows(self):
        return [json.loads(l) for l in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()]

    def test_every_pull_request_covered_answers_with_main_s_head_and_the_receipts(self):
        self.receipt(self.s1)
        self.receipt(self.c1, cmd="npm run lint")
        rc, out = self.curated()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"dotfiles: CURATED  main {self.c3[:7]}", out)
        self.assertTrue(out.splitlines()[0].endswith(f"commit {self.c3}"), out)
        for text in ("#11 head", "#12 head", "kgate-1", "kgate-2", CMD, "npm run lint"):
            self.assertIn(text, out)
        data = json.loads(next(l for l in out.splitlines() if l.startswith("curated-receipts: ")).split(": ", 1)[1])
        self.assertEqual([p["pr"] for p in data["prs"]], [11, 12])   # oldest merge first
        self.assertEqual(data["prs"][0]["receipts"], [{"cmd": CMD, "job": "kgate-1"}])
        self.assertEqual(data["green"], self.c2)
        self.assertEqual(self.rows()[-1]["verdict"], "CURATED")

    def test_a_pull_request_with_no_receipt_refuses_and_names_it(self):
        self.receipt(self.s1)   # PR 11 is covered; PR 12 ran nothing
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)
        self.assertIn("NO  curated: PR #12", out)
        self.assertIn("kgate ran nothing on that head", out)
        self.assertNotIn("CURATED  main", out)

    def test_a_red_receipt_refuses_and_names_the_command(self):
        self.receipt(self.s1)
        self.receipt(self.c1, exit=1)
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)
        self.assertIn("PR #12", out)
        self.assertIn("newest run", out)
        self.assertIn("failed", out)
        self.assertIn(CMD, out)

    def test_a_rerun_that_passes_clears_a_red_receipt(self):
        self.receipt(self.s1)
        self.receipt(self.c1, exit=1)
        self.receipt(self.c1)
        rc, out = self.curated()
        self.assertEqual(rc, 0, out)

    def test_a_receipt_for_an_older_head_refuses_and_says_so(self):
        self.receipt(self.s1)
        self.receipt(self.c2)   # PR 12 was checked at c2 and pushed to afterwards: it merged at c1
        self.pull_commits = {"12": [self.c2, self.c1]}
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)
        self.assertIn("PR #12", out)
        self.assertIn(f"kgate ran green only on an older head {self.c2[:7]}", out)

    def test_a_merge_commit_that_is_no_pull_request_refuses(self):
        self.receipt(self.s1)
        self.receipt(self.c1)
        self.give_pulls(**{self.c3: True})   # c3 has no merged pull request: a direct push
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"main commit {self.c3[:7]}", out)
        self.assertIn("no merged pull request", out)

    def test_a_pull_request_that_was_closed_unmerged_is_not_one(self):
        self.receipt(self.s1)
        self.receipt(self.c1)
        self.commit_pulls[self.c3][0]["merged_at"] = None
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)

    def test_no_green_commit_to_count_from_refuses(self):
        self.dotfiles_runs([run(1, self.c3, "failure", age=5)])
        rc, out = self.curated()
        self.assertEqual(rc, 1, out)
        self.assertIn("no main commit has a finished green run", out)

    def test_a_sha_that_main_does_not_contain_refuses(self):
        self.receipt(self.s1)
        self.receipt(self.c1)
        rc, out = self.curated(self.c3)   # c3 is main's head: contained. A commit main does not hold:
        self.assertEqual(rc, 0, out)
        git(self.src, "switch", "-q", "-c", "off-main", self.c1)
        git(self.src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-q", "-m", "off main")
        off = git(self.src, "rev-parse", "HEAD")
        git(self.src, "switch", "-q", "main")
        rc, out = self.curated(off)
        self.assertEqual(rc, 1, out)
        self.assertIn("does not contain", out)

    def test_the_plain_question_is_unchanged_and_still_says_no_without_the_flag(self):
        self.receipt(self.s1)
        self.receipt(self.c1)
        rc, out = self.status("--tip", "dotfiles", "--contains", self.m)
        self.assertEqual(rc, 1, out)
        self.assertIn("dotfiles: NO  main's newest green commit", out)

    def test_a_green_run_that_contains_sha_answers_the_plain_question_whatever_the_receipts(self):
        self.dotfiles_runs([run(3, self.c3, "success", age=7), run(1, self.c2, "success", age=1)])
        rc, out = self.status("--tip", "dotfiles", "--contains", self.m)   # no receipt exists at all
        self.assertEqual(rc, 0, out)
        self.assertIn("GREEN", out)

    def test_curated_without_contains_is_wrong_usage(self):
        rc, out = self.status("--tip", "dotfiles", "--curated")
        self.assertEqual(rc, 1, out)   # the plain usage refusal of a call with no --contains
        self.assertIn("usage:", out)


if __name__ == "__main__":
    unittest.main()
