"""coordinator-state-dir: the one command that says which folder holds this computer's coordinator state, or refuses.
Run: python3 -m unittest discover -s tests/coordinator-host
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from computer import ComputerCase  # noqa: E402


class Resolver(ComputerCase):
    def test_a_computer_that_does_not_run_the_coordinator_refuses_in_plain_words_and_counts_it(self):
        c = self.computer("remote")
        r = c.run(["coordinator-state-dir"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("does not run the coordinator", r.stderr)
        self.assertIn("COORDINATOR_STATE_DIR", r.stderr)
        self.assertIn("instances.coordinator.enabled", r.stderr)
        records = c.guard_records()
        self.assertEqual([(x["tool"], x["rule"], x["exit"]) for x in records], [("coordinator-state-dir", "not-coordinator-host", 2)])

    def test_for_names_the_asking_tool_in_the_message_and_the_record(self):
        c = self.computer("remote")
        r = c.run(["coordinator-state-dir", "--for", "pr-body-check"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertTrue(r.stderr.startswith("pr-body-check: this computer does not run the coordinator"), r.stderr)
        self.assertEqual([(x["tool"], x["rule"]) for x in c.guard_records()], [("pr-body-check", "not-coordinator-host")])
        c2 = self.computer(None)
        c2.run(["coordinator-state-dir", "--for", "kgate"])
        self.assertEqual([(x["tool"], x["rule"]) for x in c2.guard_records()], [("kgate", "host-unknown")])

    def test_for_changes_nothing_on_a_host(self):
        c = self.computer("host")
        plain = c.run(["coordinator-state-dir"])
        named = c.run(["coordinator-state-dir", "--for", "kgate"])
        self.assertEqual((plain.returncode, plain.stdout), (named.returncode, named.stdout))
        self.assertEqual(c.guard_records(), [])

    def test_the_old_state_folder_on_a_remote_computer_is_never_opened(self):
        c = self.computer("remote")
        c.run(["coordinator-state-dir"])
        self.assertEqual(c.ledger_calls(), [])

    def test_a_host_prints_its_folder(self):
        c = self.computer("host")
        r = c.run(["coordinator-state-dir"])
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(c.state)), r.stderr)
        self.assertEqual(c.guard_records(), [])

    def test_a_work_host_prints_the_folder_on_its_second_line_when_it_has_a_ledger(self):
        c = self.computer("host")
        work = c.home / ".local" / "share" / "coordinator-work"
        (work / "pane-bin").mkdir(parents=True)
        (work / "pane-bin" / "ledger").write_text("#!/bin/sh\n")
        marker = c.home / ".local" / "share" / "agent-harness" / "coordinator-instance"
        marker.write_text("%s/git/coordinator\n%s\nhost\n" % (c.home, work))
        r = c.run(["coordinator-state-dir"])
        self.assertEqual((r.returncode, r.stdout.strip()), (0, str(work)), r.stderr)

    def test_an_explicit_folder_wins_on_every_computer(self):
        for role in ("remote", "host", None):
            with self.subTest(role):
                c = self.computer(role)
                r = c.run(["coordinator-state-dir"], COORDINATOR_STATE_DIR="/some/where")
                self.assertEqual((r.returncode, r.stdout.strip()), (0, "/some/where"), r.stderr)

    def test_an_empty_explicit_folder_is_no_choice(self):
        c = self.computer("remote")
        r = c.run(["coordinator-state-dir"], COORDINATOR_STATE_DIR="")
        self.assertEqual(r.returncode, 2, r.stderr)

    def test_no_marker_at_all_refuses_and_says_to_apply_the_dotfiles(self):
        c = self.computer(None)
        r = c.run(["coordinator-state-dir"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("dotfiles-apply", r.stderr)
        self.assertEqual([x["rule"] for x in c.guard_records()], ["host-unknown"])

    def test_a_marker_with_an_unknown_word_refuses_like_no_marker(self):
        c = self.computer("maybe")
        r = c.run(["coordinator-state-dir"])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertEqual([x["rule"] for x in c.guard_records()], ["host-unknown"])


if __name__ == "__main__":
    unittest.main()
