"""ci-main-status for dotfiles: a main commit that is the merge of a pull request whose head tree it holds is tested by that pull request's run.

Runs the real script against the fake gh of test_ci_main_status and a real git repo.
"""
import json
from pathlib import Path

from test_ci_main_status import Fixture, git, commit, run

PR = 9


class TreePass(Fixture):
    def setUp(self):
        super().setUp()
        git(self.src, "switch", "-q", "-c", "pr", self.c3)
        self.head = self.edit("pr", "same")
        git(self.src, "switch", "-q", "main")
        self.below = self.edit("main", "below")
        self.squash = self.edit("main", "same")
        self.pull = {"number": PR, "merge_commit_sha": self.squash, "merged_at": "2026-11-11T10:00:00Z", "head": {"sha": self.head}}
        self.commit_pulls = {self.squash: [self.pull]}
        self.main_runs = [run(1, self.c3, "success", age=1)]
        self.pr_runs = [run(10, self.head, "success", event="pull_request", branch="pr")]

    def edit(self, branch, text):
        git(self.src, "switch", "-q", branch)
        (self.src / "file.txt").write_text(text)
        git(self.src, "add", "file.txt")
        return commit(self.src, "edit " + text)

    def runs_are(self):
        self.dotfiles_runs(self.main_runs + self.pr_runs)

    def tip(self):
        self.runs_are()
        return self.status("--tip", "dotfiles")

    def contains(self):
        self.runs_are()
        return self.status("--tip", "dotfiles", "--contains", self.squash)

    def log_rows(self):
        return [json.loads(line) for line in Path(self.env["CI_MAIN_STATUS_HIDDEN_LOG"]).read_text().splitlines()]

    def test_a_merge_whose_tree_a_passed_pull_request_run_checked_is_tested(self):
        rc, out = self.tip()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"pull request #{PR} head {self.head[:7]} (same tree)", out)
        rc, out = self.contains()
        self.assertEqual(rc, 0, out)
        self.assertIn(f"commit {self.squash}", out)

    def another_tree(self):
        other = self.edit("pr", "different")
        self.pull["head"]["sha"] = other
        self.pr_runs[0] = run(10, other, "success", event="pull_request", branch="pr")

    def test_a_merge_no_passed_pull_request_run_checked_is_not_tested(self):
        cases = {
            "the newest run of the head failed": lambda: self.pr_runs.append(run(11, self.head, "failure", event="pull_request", branch="pr", age=2)),
            "the only run of the head failed": lambda: self.pr_runs.__setitem__(0, run(10, self.head, "failure", event="pull_request", branch="pr")),
            "no run of the head": lambda: self.pr_runs.clear(),
            "the head has another tree": self.another_tree,
            "the pull request merged another commit": lambda: self.pull.update(merge_commit_sha=self.c3),
            "the pull request is not merged": lambda: self.pull.update(merged_at=None),
        }
        for name, change in cases.items():
            with self.subTest(name):
                self.tearDown()
                self.setUp()
                change()
                rc, out = self.tip()
                self.assertEqual(rc, 2, out)
                self.assertIn("UNTESTED", out)
                rc, out = self.contains()
                self.assertEqual(rc, 1, out)

    def test_a_red_run_of_main_on_the_merge_beats_the_pull_request_pass(self):
        self.main_runs.insert(0, run(2, self.squash, "failure", age=3))
        rc, out = self.tip()
        self.assertEqual(rc, 1, out)
        self.assertIn("RED", out)
        rc, out = self.contains()
        self.assertEqual(rc, 1, out)

    def test_a_merge_above_a_red_main_run_is_not_tested_by_a_pull_request_that_ran_fewer_suites(self):
        self.main_runs.insert(0, run(2, self.below, "failure", age=3))
        rc, out = self.tip()
        self.assertEqual(rc, 1, out)
        self.assertIn(self.below[:7], out)
        rc, out = self.contains()
        self.assertEqual(rc, 1, out)

    def test_a_red_main_run_on_a_tree_a_pull_request_passed_is_logged_and_said(self):
        self.main_runs.insert(0, run(2, self.squash, "failure", age=3))
        rc, out = self.tip()
        self.assertEqual(rc, 1, out)
        self.assertIn(f"red on a scoped-green tree: main's run failed on {self.squash[:7]}, which pull request #{PR} had passed", out)

    def test_a_red_main_run_on_a_scoped_green_tree_that_a_later_green_run_covers_is_still_logged(self):
        self.env["CI_MAIN_STATUS_SINCE"] = self.c3
        newer = self.edit("main", "newer")
        self.main_runs = [run(3, newer, "success", age=1), run(2, self.squash, "failure", age=2), run(1, self.c3, "success", age=3)]
        rc, out = self.tip()
        self.assertEqual(rc, 1, out)
        red = [r for r in self.log_rows() if r.get("red_on_scoped_green")][-1]["red_on_scoped_green"][0]
        self.assertEqual((red["sha"], red["pr"], red["head"]), (self.squash, PR, self.head))

    def test_the_log_carries_the_minutes_and_a_red_main_on_a_scoped_green_tree(self):
        self.contains()
        row = self.log_rows()[-1]["tree_pass"][0]
        self.assertEqual((row["pr"], row["head"], row["run"], row["check_minutes"]), (PR, self.head, 10, 15000.5))
        self.assertGreater(row["merge_to_answer_minutes"], 0)
        self.tip()
        self.assertEqual(self.log_rows()[-1]["tree_pass"][0]["run"], 10)
        self.main_runs.insert(0, run(2, self.squash, "failure", age=3))
        self.tip()
        red = [r for r in self.log_rows() if r.get("red_on_scoped_green")][-1]["red_on_scoped_green"][0]
        self.assertEqual((red["sha"], red["pr"], red["head"]), (self.squash, PR, self.head))
        self.assertEqual(self.log_rows()[-1]["red_on_scoped_green"], [red])
        self.contains()
        self.assertEqual(self.log_rows()[-1]["red_on_scoped_green"], [red])
