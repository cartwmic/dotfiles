"""The kit's wrappers win on PATH where they are installed, in the shells agents use, and the Rust `lean-change` stays where they are not.

Fresh zsh processes (empty environment) in a throwaway HOME: the source's own dot_zshenv, dot_zprofile and mise config rendered by the real chezmoi, the
mise block of the zshrc template (the lines from its activation to its end, as the template has them) and the real mise. A mise-managed lean-change stands in for "the Rust pin that mise puts first". Skipped
where zsh, mise, chezmoi or a mise-managed lean-change is missing.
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
import source_tree  # noqa: E402

ACTIVATE = 'eval "$(mise activate zsh)"'
MISE = shutil.which("mise")
ZSH = shutil.which("zsh")
CHEZMOI = shutil.which("chezmoi")


def mise_block():
    """The mise part of the real zshrc template: from the activation comment to the line before "General PATH updates"."""
    text = (ROOT / "private_dot_zshrc.tmpl").read_text()
    start = text.index("# Activate mise AFTER antidote")
    block = text[start:text.index("# General PATH updates")]
    assert "{{" not in block
    return block


def mise_lean_change():
    if not MISE:
        return None
    done = subprocess.run([MISE, "which", "lean-change"], capture_output=True, text=True, timeout=30)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


@unittest.skipUnless(ZSH and MISE and CHEZMOI and mise_lean_change(), "needs zsh, mise, chezmoi and a mise-managed lean-change")
class KitPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rust = mise_lean_change()

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kp-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.bin = self.home / ".local/share/agent-kit/bin"
        self.assertIn(ACTIVATE, (ROOT / "private_dot_zshrc.tmpl").read_text())     # the line this test stands in for
        (self.tmp / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
        targets = [self.home / ".zshenv", self.home / ".zprofile", self.home / ".config/mise/config.toml"]
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
        done = subprocess.run([CHEZMOI, "--source", str(source_tree.source()), "--config", str(self.tmp / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(self.home),
                               "apply", "--exclude=scripts,externals", *map(str, targets)], capture_output=True, text=True, env=source_tree.chezmoi_env(self.home), timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        (self.home / ".zshrc").write_text(mise_block())

    def install(self):
        self.bin.mkdir(parents=True)
        for name in ("workflows", "lean-change"):
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)

    def zsh(self, flags, command, shims_first=False):
        mise_data = os.environ.get("MISE_DATA_DIR") or os.path.expanduser("~/.local/share/mise")
        # an agent session's PATH has the mise shims ahead of everything: a shell started from it must still put the wrappers first
        ahead = "%s/shims:" % mise_data if shims_first else ""
        env = {"HOME": str(self.home), "USER": os.environ.get("USER", "u"), "TERM": "xterm",
               "PATH": "%s%s:/usr/bin:/bin:/usr/sbin:/sbin" % (ahead, Path(MISE).parent),
               "MISE_DATA_DIR": os.environ.get("MISE_DATA_DIR") or os.path.expanduser("~/.local/share/mise"),
               "MISE_TRUSTED_CONFIG_PATHS": str(self.tmp), "MISE_STATE_DIR": str(self.tmp / "state"), "MISE_CACHE_DIR": str(self.tmp / "cache")}
        done = subprocess.run([ZSH, flags, command], capture_output=True, text=True, env=env, timeout=60, cwd=str(self.tmp))
        return done.stdout.strip().splitlines() if done.stdout.strip() else []

    SHELLS = (("-c", ""), ("-lc", ""), ("-ic", ""), ("-lic", ""), ("-ic", 'eval "$(mise hook-env -s zsh)"; '), ("-lic", 'eval "$(mise hook-env -s zsh)"; '))

    def test_the_wrappers_resolve_first_in_every_shell_agents_use(self):
        self.install()
        for flags, prefix in self.SHELLS:
            with self.subTest(flags=flags, prefix=prefix):
                self.assertEqual(self.zsh(flags, prefix + "command -v workflows; command -v lean-change")[-2:],
                                 [str(self.bin / "workflows"), str(self.bin / "lean-change")])

    def test_the_wrappers_resolve_first_when_the_shell_starts_from_a_path_with_the_mise_shims_first(self):
        self.install()
        for flags, prefix in self.SHELLS:
            with self.subTest(flags=flags, prefix=prefix):
                self.assertEqual(self.zsh(flags, prefix + "command -v workflows; command -v lean-change", shims_first=True)[-2:],
                                 [str(self.bin / "workflows"), str(self.bin / "lean-change")])

    def test_where_the_wrapper_folder_is_absent_lean_change_is_the_rust_pin_and_workflows_is_not_found(self):
        for flags, prefix in self.SHELLS:
            with self.subTest(flags=flags, prefix=prefix):
                found = self.zsh(flags, prefix + "command -v lean-change", shims_first=True)
                self.assertNotIn(str(self.bin), "\n".join(found))
                if "i" in flags:   # an interactive shell has mise active: the Rust pin resolves
                    self.assertEqual(len(found), 1)
                    self.assertIn("mise", found[0])
                self.assertEqual(self.zsh(flags, prefix + "command -v workflows"), [])


if __name__ == "__main__":
    unittest.main()
