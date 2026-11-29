"""review-intent reads the ledger of the coordinator's computer. On a computer that does not run the coordinator it refuses before it reads anything: the ledger in that
computer's home folder is an old copy, and a brief built from it would quote the wrong words. An explicit folder (--state-dir or COORDINATOR_STATE_DIR) is a choice and wins.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from computer import ComputerCase  # noqa: E402

ARGS = ["review-intent", "--ask", "1"]


class ReviewIntent(ComputerCase):
    def test_a_remote_computer_refuses_in_plain_words_and_reads_nothing(self):
        c = self.computer("remote")
        r = c.run(ARGS)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("does not run the coordinator", r.stderr)
        self.assertEqual(c.ledger_calls(), [], "the old ledger was run")
        self.assertEqual([(x["tool"], x["rule"]) for x in c.guard_records()], [("review-intent", "not-coordinator-host")], "the record names the tool that was refused")
        self.assertNotIn("review-intent: review-intent:", r.stderr, "the tool name is said once")

    def test_it_refuses_before_it_reads_the_pull_request(self):
        c = self.computer("remote")
        r = c.run(["review-intent", "--pr", "cartwmic/dotfiles#1"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("does not run the coordinator", r.stderr)
        self.assertNotIn("gh", r.stderr.split("does not run")[0], "it got as far as gh")

    def test_the_host_reads_its_own_ledger_as_before(self):
        c = self.computer("host")
        c.run(ARGS)
        self.assertTrue(c.ledger_calls(), "the host's ledger was not asked")
        self.assertEqual(c.guard_records(), [])

    def test_an_explicit_folder_wins_on_a_remote_computer(self):
        c = self.computer("remote", stale=False)
        chosen = c.tmp / "chosen"
        (chosen / "pane-bin").mkdir(parents=True)
        ledger = chosen / "pane-bin" / "ledger"
        ledger.write_text("#!/bin/sh\necho \"$@\" >> \"$0.calls\"\nexit 1\n")
        ledger.chmod(0o755)
        for extra, argv in (({"COORDINATOR_STATE_DIR": str(chosen)}, ARGS), ({}, [*ARGS, "--state-dir", str(chosen)])):
            with self.subTest(extra or "--state-dir"):
                r = c.run(argv, **extra)
                self.assertNotIn("does not run the coordinator", r.stderr)
        self.assertEqual(c.guard_records(), [])
        self.assertTrue((chosen / "pane-bin" / "ledger.calls").exists())


if __name__ == "__main__":
    unittest.main()
