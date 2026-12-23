"""`claims` and `intent-review-check` are not on a personal machine, and an apply takes them from one that has them. The work computer keeps both.

The two are templates that render empty on the personal profile, and chezmoi removes a target that renders empty. The real chezmoi applies this repository's
two sources, with its `.chezmoiremove` and `.chezmoiignore`, to a throwaway home. No script runs.

    python3 tests/profiles/test_retired_commands.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402

COMMANDS = ("claims", "intent-review-check")


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class RetiredCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.bin = self.home / ".local/bin"
        self.bin.mkdir(parents=True)
        self.config = Path(tmp.name) / "chezmoi.yaml"
        self.state = Path(tmp.name) / "state.boltdb"

    def apply(self, profile):
        self.config.write_text("data:\n  profile: %s\n" % profile)
        run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(self.config), "--destination", str(self.home),
                              "--persistent-state", str(self.state), "--no-tty", "apply", "--force", *(str(self.bin / name) for name in COMMANDS)],
                             capture_output=True, text=True, env=source_tree.chezmoi_env(self.home), timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr)

    def typed(self, name):
        """What a shell says to the command, with this home's bin folder first on PATH."""
        return subprocess.run(["sh", "-c", name], capture_output=True, text=True, env={"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % self.bin}, timeout=60)

    def assert_gone(self):
        for name in COMMANDS:
            self.assertFalse(os.path.lexists(self.bin / name), name)
            done = self.typed(name)
            self.assertEqual(done.returncode, 127, name)
            self.assertIn("not found", done.stderr)

    def test_a_fresh_personal_home_gets_neither(self):
        self.apply("personal")
        self.assert_gone()

    def test_a_personal_home_that_has_both_loses_them_and_nothing_beside_them(self):
        self.apply("axon-work-computer")  # the files as an earlier apply left them: the work computer still gets the same bytes
        for name in COMMANDS:
            self.assertTrue(os.access(self.bin / name, os.X_OK), name)
        (self.bin / "mine").write_text("x")
        self.apply("personal")
        self.assert_gone()
        self.assertEqual([p.name for p in self.bin.iterdir()], ["mine"])
        self.apply("personal")  # and a second apply has nothing left to do
        self.assert_gone()

    def test_the_work_computer_keeps_both(self):
        self.apply("axon-work-computer")
        for name in COMMANDS:
            text = (self.bin / name).read_text()
            self.assertTrue(text.startswith("#!/bin/sh\n# %s " % name), name)
            self.assertNotIn("{{ ", text)
            self.assertTrue(os.access(self.bin / name, os.X_OK), name)


if __name__ == "__main__":
    unittest.main()
