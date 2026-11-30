"""Run script 64 removes the Rust `lean-change` skill, its links, the old kit wrapper and mise's shim where the kit is enabled, and nothing else; it records one JSON line when it removed something.

The real script runs in a throwaway HOME.

    python3 -m unittest discover -s tests/agent-kit-switch -v
"""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "run_once_after_64_retire_rust_lean_change_skill.sh"
SKILL = ".local/share/agent-harness/canonical/skills/using-lean-change-provider"
OTHER = ".local/share/agent-harness/canonical/skills/using-change"
WRAPPER = ".local/share/agent-kit/bin/lean-change"
SHIM = ".local/share/mise/shims/lean-change"
OTHER_BIN = ".local/share/agent-kit/bin/change"


class RetireSkill(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for rel in (SKILL + "/references", OTHER):
            (self.home / rel).mkdir(parents=True)
        (self.home / SKILL / "SKILL.md").write_text("old")
        (self.home / OTHER / "SKILL.md").write_text("new")

    def run_script(self):
        done = subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, env={"HOME": str(self.home), "PATH": os.environ["PATH"]}, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def link(self, root, target):
        (self.home / root).mkdir(parents=True, exist_ok=True)
        (self.home / root / "using-lean-change-provider").symlink_to(target)

    def test_removes_the_skill_and_its_links_and_keeps_using_change(self):
        for root in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".agents/skills"):
            self.link(root, self.home / SKILL)
        for rel in (WRAPPER, SHIM):
            (self.home / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.home / rel).write_text("old")
        (self.home / OTHER_BIN).parent.mkdir(parents=True, exist_ok=True)
        (self.home / OTHER_BIN).write_text("kept")
        out = self.run_script()
        for rel in (WRAPPER, SHIM):
            self.assertFalse((self.home / rel).exists(), rel)
        self.assertTrue((self.home / OTHER_BIN).is_file())
        record = json.loads((self.home / ".local/state/agent-harness/retire-rust-lean-change.jsonl").read_text().splitlines()[-1])
        self.assertEqual(record["event"], "rust-lean-change-retired")
        self.assertFalse((self.home / SKILL).exists())
        for root in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".agents/skills"):
            self.assertFalse((self.home / root / "using-lean-change-provider").is_symlink(), root)
        self.assertTrue((self.home / OTHER / "SKILL.md").is_file())
        self.assertIn("removed", out)

    def test_does_nothing_where_there_is_no_skill(self):
        self.run_script()
        record = self.home / ".local/state/agent-harness/retire-rust-lean-change.jsonl"
        before = record.read_text()
        self.assertEqual(self.run_script(), "")
        self.assertEqual(record.read_text(), before)

    def test_leaves_a_link_to_somewhere_else_and_a_real_directory_alone(self):
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        self.link(".claude/skills", elsewhere)
        (self.home / ".codex/skills/using-lean-change-provider").mkdir(parents=True)
        self.run_script()
        self.assertTrue((self.home / ".claude/skills/using-lean-change-provider").is_symlink())
        self.assertTrue((self.home / ".codex/skills/using-lean-change-provider").is_dir())


if __name__ == "__main__":
    unittest.main()
