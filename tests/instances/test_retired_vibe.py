"""The retired Mistral Vibe hooks file: .chezmoiremove takes ~/.vibe/hooks.toml off personal hosts, even when it holds a hook of the owner's.

dot_vibe/modify_hooks.toml.tmpl kept foreign hooks, but Vibe is retired (decision #5239) and has no runtime here, so the whole file goes. ~/.vibe/config.toml
is not retired: it holds live-only keys. The work profile never had either file, so its apply leaves both alone.

A real apply into a scratch HOME, with a source dir that holds only a copy of .chezmoiremove (the full source pulls a GitHub archive on any apply),
and scratch XDG dirs so nothing of this machine leaks in. Run: python3 tests/instances/test_retired_vibe.py
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import source_tree  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
WORK = "axon-work-computer"
FOREIGN = '# my hooks\n[[hooks]]\nname = "mine"\ntype = "pre_tool"\ncommand = "true"\n\n[[hooks]]\nname = "agent-harness-comment-sync-gate"\ncommand = "x --harness vibe"\n'


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi not installed")
class RetiredVibeTest(unittest.TestCase):
    def apply(self, profile):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        src, home = root / "src", root / "home"
        src.mkdir()
        shutil.copy(ROOT / ".chezmoiremove", src / ".chezmoiremove")
        (home / ".vibe").mkdir(parents=True)
        (home / ".vibe" / "hooks.toml").write_text(FOREIGN)
        (home / ".vibe" / "config.toml").write_text("live = true\n")
        (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n" % profile)
        env = source_tree.chezmoi_env(home, XDG_CONFIG_HOME=str(root / "xdg-config"), XDG_CACHE_HOME=str(root / "xdg-cache"),
                                      XDG_STATE_HOME=str(root / "xdg-state"), XDG_DATA_HOME=str(root / "xdg-data"))
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                            "--persistent-state", str(root / "state.boltdb"), "--no-tty", "apply", "--exclude=scripts"],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        return home / ".vibe"

    def test_personal_removes_hooks_toml_even_with_a_foreign_hook(self):
        d = self.apply("personal")
        self.assertFalse((d / "hooks.toml").exists())
        self.assertTrue((d / "config.toml").exists())

    def test_work_keeps_both_files(self):
        d = self.apply(WORK)
        self.assertTrue((d / "hooks.toml").exists())
        self.assertTrue((d / "config.toml").exists())


if __name__ == "__main__":
    unittest.main()
