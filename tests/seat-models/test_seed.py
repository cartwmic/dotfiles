"""The seat model file is created once by chezmoi, when it is missing, and never overwritten after that.

Runs chezmoi against a scratch HOME (tests/support/source_tree.py ScratchChezmoi), never the real one. Only the one target is applied, so no run script
runs. The personal profile gets the file; the work profile does not (the seat models are a personal-only decision, see .chezmoiignore).
"""
import os
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_tree  # noqa: E402

TARGET = ".config/agent-harness/seat-models.json"


class SeedTest(unittest.TestCase):
    def apply_to(self, scratch, rel):
        target = scratch.home / rel
        # A one-path apply does not create the parent folder (chezmoi stats it first). A real home has these folders already, so make them here.
        target.parent.mkdir(parents=True, exist_ok=True)
        return scratch.run("apply", "--exclude=scripts,externals", str(target), text=True)

    def apply(self, scratch):
        return self.apply_to(scratch, TARGET)

    def test_the_first_apply_creates_the_file_and_a_second_apply_leaves_an_edit_alone(self):
        scratch = source_tree.ScratchChezmoi("personal")
        target = scratch.home / TARGET
        first = self.apply(scratch)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(target.read_bytes(), (REPO / "tests/seat-models/fixtures/seat-models.json").read_bytes(), "the seed is the live file as of today")
        edited = target.read_text(encoding="utf-8").replace('"model": "claude-opus-5-5"', '"model": "claude-sonnet-5-5"', 1)
        self.assertNotEqual(edited, target.read_text(encoding="utf-8"))
        target.write_text(edited, encoding="utf-8")
        second = self.apply(scratch)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(target.read_text(encoding="utf-8"), edited, "the second apply never overwrites the file")

    def test_the_work_profile_does_not_get_the_seed(self):
        scratch = source_tree.ScratchChezmoi("axon-work-computer")
        for rel in (TARGET, ".local/bin/seat-models", ".local/share/agent-harness/seats/load-seat-models.ts"):
            with self.subTest(path=rel):
                result = self.apply_to(scratch, rel)
                # The work profile ignores these paths, so chezmoi says "not managed" and writes nothing.
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("not managed", result.stderr)
                self.assertFalse((scratch.home / rel).exists())

    def test_the_personal_profile_gets_the_command(self):
        scratch = source_tree.ScratchChezmoi("personal")
        result = self.apply_to(scratch, ".local/bin/seat-models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((scratch.home / ".local/bin/seat-models").is_file())
        self.assertTrue(os.access(scratch.home / ".local/bin/seat-models", os.X_OK))


if __name__ == "__main__":
    unittest.main()
