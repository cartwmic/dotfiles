"""ci-main-status on a computer that does not run the coordinator: it refuses where it would read this computer's old coordinator state, and nowhere else.
Two things read that state: the coordinator's journal (`ci-main-status coordinator`) and the ledger (`--owner-approved`, tested in tests/ci-main-status). The modes that read
GitHub alone keep working. The real command, run as a person runs it; a stand-in `gh` is first on PATH, so a run that gets as far as GitHub says so.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from computer import ComputerCase  # noqa: E402

NO_GH = "stand-in gh: GitHub is not reachable"   # what a run that got as far as GitHub prints (computer.py puts a stand-in gh first on PATH)


class CiMainStatus(ComputerCase):
    def test_the_coordinators_journal_is_refused_on_a_remote_computer(self):
        c = self.computer("remote")
        r = c.run(["ci-main-status", "coordinator"])
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("coordinator: ERROR  cannot read state", r.stdout)
        self.assertIn("does not run the coordinator", r.stdout)
        self.assertNotIn(NO_GH, r.stdout, "it refused before it looked at GitHub")
        self.assertEqual([(x["tool"], x["rule"]) for x in c.guard_records()], [("ci-main-status", "not-coordinator-host")], "the record names the tool that was refused")
        self.assertNotIn("ci-main-status: ci-main-status:", r.stdout, "the tool name is said once")

    def test_a_computer_with_no_marker_refuses_the_journal_too(self):
        c = self.computer(None)
        r = c.run(["ci-main-status", "coordinator"])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("cannot tell whether this computer runs the coordinator", r.stdout)

    def test_every_way_of_asking_for_the_coordinators_journal_is_refused_on_a_remote_computer(self):
        c = self.computer("remote")
        for argv in (["--tip", "coordinator"], ["--merge-gate", "coordinator", "--pr", "7"]):
            with self.subTest(argv):
                r = c.run(["ci-main-status", *argv])
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("coordinator: ERROR  cannot read state", r.stdout)
                self.assertIn("does not run the coordinator", r.stdout)

    def test_all_refuses_the_coordinator_alone_and_exits_one(self):
        c = self.computer("remote")
        r = c.run(["ci-main-status", "--all"])
        self.assertEqual(r.returncode, 1, r.stdout)
        lines = r.stdout.splitlines()
        self.assertEqual(len([x for x in lines if x.startswith("coordinator: ERROR  cannot read state") and "does not run the coordinator" in x]), 1)
        self.assertGreater(len([x for x in lines if x.startswith("dotfiles:")]), 0, "the other repos are still reported")

    def test_the_host_goes_on_to_read_its_journal(self):
        c = self.computer("host")
        r = c.run(["ci-main-status", "coordinator"])
        self.assertIn(NO_GH, r.stdout, "the host got past the state folder to GitHub")
        self.assertEqual(c.guard_records(), [])

    def test_an_explicit_journal_is_read_on_a_remote_computer(self):
        c = self.computer("remote")
        r = c.run(["ci-main-status", "coordinator"], CI_MAIN_STATUS_JOURNAL=str(c.tmp / "journal.jsonl"))
        self.assertIn(NO_GH, r.stdout)
        self.assertEqual(c.guard_records(), [])

    def test_the_modes_that_read_github_alone_still_run_on_a_remote_computer(self):
        c = self.computer("remote")
        for argv in (["--tip", "dotfiles"], ["--threads", "dotfiles", "5"], ["dotfiles"]):
            with self.subTest(argv):
                r = c.run(["ci-main-status", *argv])
                self.assertIn(NO_GH, r.stdout + r.stderr)
                self.assertNotIn("does not run the coordinator", r.stdout + r.stderr)
        self.assertEqual(c.guard_records(), [])

    def test_nothing_of_the_old_ledger_is_called_on_a_remote_computer(self):
        c = self.computer("remote")
        c.run(["ci-main-status", "coordinator"])
        c.run(["ci-main-status", "--merge-gate", "someone/repo", "--pr", "7", "--owner-approved", "12"])
        self.assertEqual(c.ledger_calls(), [])


if __name__ == "__main__":
    unittest.main()
