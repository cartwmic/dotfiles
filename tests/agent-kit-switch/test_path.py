"""The kit's `workflows` and the intent CLI `change` win on PATH after an upgrade, in the shells agents use, started from a PATH that has a shims folder FIRST
(the shape of the agent harness's own PATH). On the personal profile nothing on PATH is named `lean-change`: the Rust program is not installed there.

Fresh zsh processes (empty environment) in a throwaway HOME: the source's own dot_zshenv, dot_zprofile, mise config and the personal-only agent-kit.toml rendered by
the real chezmoi, the full mise activation block of the zshrc template and the real mise. Skipped where zsh, mise or chezmoi is missing.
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


@unittest.skipUnless(ZSH and MISE and CHEZMOI, "needs zsh, mise and chezmoi")
class KitPath(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kp-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.bin = self.home / ".local/share/agent-kit/bin"
        self.shims = self.tmp / "data/shims"
        self.assertIn(ACTIVATE, (ROOT / "private_dot_zshrc.tmpl").read_text())     # the line this test stands in for
        (self.tmp / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
        targets = [self.home / name for name in (".zshenv", ".zprofile", ".zshrc", ".config/mise/config.toml",
                                                ".config/mise/conf.d/op-shim.toml", ".config/mise/conf.d/agent-kit.toml")]
        if sys.platform == "linux":   # the Linux file sets its own disable_tools, and the later file's list replaces the earlier one's
            targets.append(self.home / ".config/mise/conf.d/linux.toml")
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
        self.apply(targets)
        zshrc = self.home / ".zshrc"
        rendered = zshrc.read_text()
        start = rendered.index(ACTIVATE)
        zshrc.write_text(rendered[start:rendered.index("\n  fi\nfi", start)] + "\n")
        self.shims.mkdir(parents=True)
        for name in ("workflows", "lean-change"):   # what a shim of that name would be: it must never win over the kit's wrapper
            (self.shims / name).write_text("#!/bin/sh\n")
            (self.shims / name).chmod(0o755)

    def apply(self, targets):
        done = subprocess.run([CHEZMOI, "--source", str(source_tree.source()), "--config", str(self.tmp / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(self.home),
                               "apply", "--exclude=scripts,externals", *map(str, targets)], capture_output=True, text=True, env=source_tree.chezmoi_env(self.home), timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)

    def install(self):
        self.bin.mkdir(parents=True)
        (self.home / ".local/bin").mkdir(parents=True)
        stale = self.bin / "change"
        stale.write_text("#!/bin/sh\n")
        stale.chmod(0o755)
        self.apply([self.bin, self.bin.parent / "libexec", self.home / ".config/workflows",
                    self.home / ".local/bin/change", self.home / ".local/bin/workflows"])

    def zsh(self, flags, command):
        env = {"HOME": str(self.home), "USER": os.environ.get("USER", "u"), "TERM": "xterm",
               "PATH": "%s:%s:/usr/bin:/bin:/usr/sbin:/sbin" % (self.shims, Path(MISE).parent),   # shims FIRST
               "MISE_DATA_DIR": str(self.tmp / "data"), "MISE_TRUSTED_CONFIG_PATHS": str(self.tmp),
               "MISE_STATE_DIR": str(self.tmp / "state"), "MISE_CACHE_DIR": str(self.tmp / "cache")}
        done = subprocess.run([ZSH, flags, command], capture_output=True, text=True, env=env, timeout=60, cwd=str(self.tmp))
        return done.stdout.strip().splitlines() if done.stdout.strip() else []

    # Run the complete prompt hook chain in registration order, as interactive zsh does.
    REFRESH = 'eval "$(mise hook-env -s zsh)"; for hook in $precmd_functions; do "$hook"; done; '
    SHELLS = (("-c", ""), ("-lc", ""), ("-ic", ""), ("-lic", ""), ("-ic", REFRESH), ("-lic", REFRESH))

    def test_the_wrappers_resolve_first_in_every_shell_agents_use(self):
        self.install()
        provider = self.bin / "change"
        self.assertTrue(os.access(provider, os.X_OK))
        self.assertTrue((self.home / ".local/bin/workflows").samefile(self.bin / "workflows"))
        self.assertIn(f'command = "{provider}"', (self.home / ".config/workflows/workflows.toml").read_text())
        for flags, prefix in self.SHELLS:
            with self.subTest(flags=flags, prefix=prefix):
                found = self.zsh(flags, prefix + "command -v workflows; command -v change; print -r -- $PATH")
                paths = found.pop().split(":")
                self.assertLess(paths.index(str(self.home / ".local/bin")), paths.index(str(self.bin)))
                self.assertEqual(found[-2:], [str(self.home / ".local/bin/workflows"), str(self.home / ".local/bin/change")])

    def test_full_activation_keeps_the_op_guard_and_pinned_chezmoi_ahead_of_local_copies(self):
        self.install()
        local = self.home / ".local/bin"
        guard = self.home / ".local/share/op-shim/op"
        pin = next(line.split('"')[1] for line in (self.home / ".config/mise/config.toml").read_text().splitlines()
                   if line.startswith("chezmoi = "))
        pinned = self.tmp / "data/installs/chezmoi" / pin / "chezmoi"
        for exe in (guard, pinned, local / "op", local / "chezmoi"):
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
        project = self.tmp / "project"
        project.mkdir()
        (project / "mise.toml").write_text('[env]\n_.path = ["./bin"]\n')
        expected = list(map(str, (guard, pinned, local / "change", local / "workflows")))
        lookup = "which op chezmoi change workflows; "
        found = self.zsh("-lic", lookup + self.REFRESH + lookup + "cd project; " + lookup)
        self.assertEqual(found, expected * 3)

    def test_where_the_wrapper_folder_is_absent_change_is_not_found_and_workflows_is_not_the_kits(self):
        for flags, prefix in self.SHELLS:
            with self.subTest(flags=flags, prefix=prefix):
                self.assertEqual(self.zsh(flags, prefix + "command -v change"), [])
                self.assertNotIn(str(self.bin), "\n".join(self.zsh(flags, prefix + "command -v workflows")))

    def test_mise_is_told_not_to_install_the_rust_lean_change_with_every_mise_file_applied(self):
        done = subprocess.run([MISE, "settings", "get", "disable_tools"], capture_output=True, text=True, timeout=60, cwd=str(self.tmp),
                              env={"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin" % Path(MISE).parent, "MISE_DATA_DIR": str(self.tmp / "data"),
                                   "MISE_TRUSTED_CONFIG_PATHS": str(self.tmp), "MISE_STATE_DIR": str(self.tmp / "state"), "MISE_CACHE_DIR": str(self.tmp / "cache")})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("lean-change", done.stdout)
        if sys.platform == "linux":
            self.assertIn("rust", done.stdout)
            self.assertIn("pi", done.stdout)


if __name__ == "__main__":
    unittest.main()
