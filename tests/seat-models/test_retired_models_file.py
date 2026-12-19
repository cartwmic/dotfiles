"""The seat table's rendered copy (~/.local/share/agent-harness/seats/models.json) is removed on personal hosts and nowhere else.

Source deletion alone leaves the deployed copy, so .chezmoiremove lists it inside the personal block. The source test reads .chezmoiremove.
The apply tests run a real `chezmoi apply` into a scratch HOME, with a source dir that holds only a copy of .chezmoiremove: the removal itself.
The dry-run tests run against the full source, so its .chezmoiignore is in play: the work profile's ignore already excludes seats/**, so the
work Mac never had the file and its dry run removes nothing. The live seat-models.json is not listed and stays on every profile.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402  (the repo's source with its archive URLs pointed at local stand-ins: chezmoi downloads nothing)

STALE = ".local/share/agent-harness/seats/models.json"
PLANNER = ".local/share/agent-harness/seats/planner.md"
LIVE = ".config/agent-harness/seat-models.json"
WORK = "axon-work-computer"
PERSONAL_IF = '{{ if eq .profile "personal" -}}'
HAVE_CHEZMOI = shutil.which("chezmoi") is not None


class SourceTest(unittest.TestCase):
    def test_the_stale_copy_is_listed_in_chezmoiremove_inside_the_personal_block(self):
        lines = (ROOT / ".chezmoiremove").read_text(encoding="utf-8").splitlines()
        self.assertIn(STALE, lines)
        i = lines.index(STALE)
        self.assertEqual([l for l in lines[:i] if l.startswith("{{")][-1], PERSONAL_IF)   # the last tag before it opens the personal block
        self.assertEqual([l for l in lines[i + 1:] if l.startswith("{{")][0], "{{ end -}}")  # and the block closes after it

    def test_the_live_file_is_not_listed(self):
        lines = (ROOT / ".chezmoiremove").read_text(encoding="utf-8").splitlines()
        self.assertFalse([l for l in lines if l.startswith(".config/agent-harness/seat-models")])


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class RemovalTest(unittest.TestCase):
    """A real apply into a scratch HOME that holds the stale copy and the live file."""

    def apply(self, profile):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src, home = root / "src", root / "home"
        src.mkdir()
        shutil.copy(ROOT / ".chezmoiremove", src / ".chezmoiremove")
        for rel, text in ((STALE, "stale copy"), (LIVE, "live file"),
                          (".t3/codex-seats/lead/hooks.json", "managed"),
                          (".t3/codex-seats/lead/config.toml", "modified"),
                          (".t3/codex-seats/lead/sessions/keep", "state"),
                          (".pi/agent/extensions/seat-guard/index.ts", "managed"),
                          (".pi/agent/extensions/seat-guard/state.json", "state")):
            f = home / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text, encoding="utf-8")
        cfg = root / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile, encoding="utf-8")
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "--persistent-state", str(root / "state.boltdb"), "--no-tty", "apply"],
                           capture_output=True, text=True, env=dict(os.environ, HOME=str(home)), timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((home / ".t3/codex-seats/lead/config.toml").read_text(), "modified")
        self.assertEqual((home / ".t3/codex-seats/lead/sessions/keep").read_text(), "state")
        self.assertEqual((home / ".pi/agent/extensions/seat-guard/state.json").read_text(), "state")
        self.assertEqual((home / ".pi/agent/extensions/seat-guard/index.ts").exists(), profile != "personal")
        self.assertEqual((home / ".t3/codex-seats/lead/hooks.json").exists(), profile != "personal" or sys.platform != "linux")
        return home

    def test_personal_removes_the_stale_copy_and_keeps_the_live_file(self):
        home = self.apply("personal")
        self.assertFalse((home / STALE).exists())
        self.assertEqual((home / LIVE).read_text(encoding="utf-8"), "live file")

    def test_work_keeps_the_stale_copy(self):
        home = self.apply(WORK)
        self.assertEqual((home / STALE).read_text(encoding="utf-8"), "stale copy")


@unittest.skipUnless(HAVE_CHEZMOI, "chezmoi not installed")
class FullSourceTest(unittest.TestCase):
    """The removal dry-run against the full source (its .chezmoiignore too). Nothing is written."""

    def removed(self, profile):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        home = root / "home"
        for rel in (STALE, LIVE, PLANNER):
            f = home / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x", encoding="utf-8")
        cfg = root / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile, encoding="utf-8")
        env = source_tree.chezmoi_env(home)
        env.pop("OP_SERVICE_ACCOUNT_TOKEN", None)
        r = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "--persistent-state", str(root / "state.boltdb"), "--no-tty",
                            "apply", "--dry-run", "--verbose", "--include=remove"],
                           capture_output=True, text=True, env=env, timeout=180)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def test_personal_dry_run_removes_the_stale_copy_and_not_the_live_file(self):
        out = self.removed("personal")
        head = "diff --git a/%s b/%s" % (STALE, STALE)
        self.assertIn(head, out)
        self.assertIn("deleted file mode", out.split(head)[1].split("\n")[1])
        self.assertNotIn(LIVE, out)
        self.assertIn("diff --git a/%s b/%s" % (PLANNER, PLANNER), out)

    def test_the_work_profile_dry_run_removes_nothing_of_it(self):
        out = self.removed(WORK)
        self.assertNotIn(STALE, out)
        self.assertNotIn(PLANNER, out)


if __name__ == "__main__":
    unittest.main()
