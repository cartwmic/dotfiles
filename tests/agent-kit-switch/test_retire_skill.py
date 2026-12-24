"""Run script 64 removes the Rust `lean-change` kit wrapper, mise's shim and the Loop Engine importer where the agent kit is enabled, and nothing else; it records one JSON line when it removed something.

The skill folder and its links are not script 64's job (.chezmoiremove and apply_harness_config.sh do them), so it must leave them alone.
The real script, as chezmoi renders it for a profile, runs in a throwaway HOME.

    python3 -m unittest discover -s tests/agent-kit-switch -v
"""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = (Path(__file__).resolve().parents[2] / "run_once_after_64_retire_rust_lean_change_skill.sh.tmpl").read_text()
SKILL = ".local/share/agent-harness/canonical/skills/using-lean-change-provider"
WRAPPER = ".local/share/agent-kit/bin/lean-change"
SHIM = ".local/share/mise/shims/lean-change"
IMPORTER = ".local/user_scripts/import_release_skills.py"
OTHER_BIN = ".local/share/agent-kit/bin/change"
OTHER_SKILL = ".local/share/agent-harness/canonical/skills/reviewing-prs"
RECORD = ".local/state/agent-harness/retire-rust-lean-change.jsonl"


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class RetireRustLeanChange(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for rel in (WRAPPER, SHIM, IMPORTER):
            (self.home / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.home / rel).write_text("old")
        (self.home / OTHER_BIN).write_text("kept")
        (self.home / OTHER_SKILL).mkdir(parents=True)
        (self.home / OTHER_SKILL / "SKILL.md").write_text("kept")

    def script(self, profile):
        return subprocess.run(["chezmoi", "execute-template", "--override-data", json.dumps({"profile": profile})], input=SCRIPT, capture_output=True, text=True, timeout=60, check=True).stdout

    def run_script(self, profile="personal"):
        done = subprocess.run(["sh", "-c", self.script(profile)], capture_output=True, text=True, env={"HOME": str(self.home), "PATH": os.environ["PATH"]}, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_removes_the_wrapper_the_shim_and_the_importer_and_keeps_the_change_command(self):
        out = self.run_script()
        for rel in (WRAPPER, SHIM, IMPORTER):
            self.assertFalse((self.home / rel).exists(), rel)
        self.assertEqual((self.home / OTHER_BIN).read_text(), "kept")
        self.assertEqual((self.home / OTHER_SKILL / "SKILL.md").read_text(), "kept")
        record = json.loads((self.home / RECORD).read_text().splitlines()[-1])
        self.assertEqual((record["event"], record["count"]), ("rust-lean-change-retired", 3))
        self.assertIn("removed", out)

    def test_a_work_computer_with_the_kit_on_keeps_the_importer(self):
        self.run_script("axon-work-computer")
        self.assertFalse((self.home / WRAPPER).exists())
        self.assertEqual((self.home / IMPORTER).read_text(), "old")

    def test_the_work_text_is_the_one_from_before_so_a_work_computer_does_not_run_it_again(self):
        # SHA-256 of the script at caba1b500, before the importer was added for personal machines.
        self.assertEqual(hashlib.sha256(self.script("axon-work-computer").encode()).hexdigest(), "7f3146928731b9cb0ef0183e87bac3b6584de5e4525c7834fdd8bf4d5c15decd")

    def test_a_rerun_with_all_three_already_gone_exits_0_and_changes_nothing(self):
        self.run_script()
        record = self.home / RECORD
        before = record.read_text()
        tree = sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*"))
        self.assertEqual(self.run_script(), "")
        self.assertEqual(record.read_text(), before)
        self.assertEqual(sorted(str(p.relative_to(self.home)) for p in self.home.rglob("*")), tree)

    def test_a_machine_that_never_had_any_does_nothing_and_writes_no_record(self):
        for rel in (WRAPPER, SHIM, IMPORTER):
            (self.home / rel).unlink()
        self.assertEqual(self.run_script(), "")
        self.assertFalse((self.home / RECORD).exists())

    def test_leaves_the_old_skill_folder_and_its_links_to_chezmoiremove_and_the_link_pruner(self):
        (self.home / SKILL).mkdir(parents=True)
        (self.home / SKILL / "SKILL.md").write_text("old")
        link = self.home / ".claude/skills/using-lean-change-provider"
        link.parent.mkdir(parents=True)
        link.symlink_to(self.home / SKILL)
        self.run_script()
        self.assertTrue((self.home / SKILL / "SKILL.md").is_file())
        self.assertTrue(link.is_symlink())


if __name__ == "__main__":
    unittest.main()
