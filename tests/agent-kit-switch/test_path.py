"""The kit's `workflows` and the intent CLI `change` win on PATH after an upgrade, in the shells agents use, started from a PATH that has a shims folder FIRST
(the shape of the agent harness's own PATH). On the personal profile nothing on PATH is named `lean-change`: the Rust program is not installed there.

Fresh zsh processes (empty environment) in a throwaway HOME: the source's own dot_zshenv, dot_zprofile, mise config and the personal-only agent-kit.toml rendered by
the real chezmoi, the complete zshrc and the real mise. Skipped where zsh, mise or chezmoi is missing.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import source_tree  # noqa: E402

MISE = shutil.which("mise")
ZSH = shutil.which("zsh")
CHEZMOI = shutil.which("chezmoi")


@unittest.skipUnless(ZSH and MISE and CHEZMOI, "needs zsh, mise and chezmoi")
class KitPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(tempfile.mkdtemp(prefix="kp-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.root, True)
        cls.home = cls.root / "home"
        (cls.root / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
        targets = [cls.home / name for name in (".zshenv", ".zprofile", ".zshrc", ".config/mise")]
        for t in targets:
            t.parent.mkdir(parents=True, exist_ok=True)
        cls.apply(cls.home, targets)
        (cls.home / ".config/agent-harness").mkdir(parents=True)
        (cls.home / ".config/agent-harness/op-service-token").write_text("scratch")

    def setUp(self):
        # Keep mise data, cache and project files private even when reading the shared shell config.
        self.tmp = Path(tempfile.mkdtemp(dir=self.root))
        self.shims = self.tmp / "data/shims"
        self.shims.mkdir(parents=True)

    @property
    def bin(self):
        return self.home / ".local/share/agent-kit/bin"

    @classmethod
    def apply(cls, home, targets, *, scripts=False, **env):
        done = subprocess.run([CHEZMOI, "--source", str(source_tree.source()), "--config", str(cls.root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                               "--persistent-state", str(home / ".chezmoi-state"), "apply",
                               "--include=scripts" if scripts else "--exclude=scripts,externals", *map(str, targets)],
                              capture_output=True, text=True, env=source_tree.chezmoi_env(home, **env), timeout=300)
        if done.returncode:
            raise AssertionError(done.stderr)

    def install(self):
        self.home = shutil.copytree(self.home, self.tmp / "home", symlinks=True)
        self.bin.mkdir(parents=True)
        (self.home / ".local/bin").mkdir(parents=True)
        stale = self.bin / "change"
        stale.write_text("#!/bin/sh\n")
        stale.chmod(0o755)
        self.apply(self.home, [self.bin, self.bin.parent / "libexec", self.home / ".config/workflows",
                               self.home / ".local/bin/change", self.home / ".local/bin/workflows"])

    def shell_env(self):
        scratch = Path(tempfile.mkdtemp(dir=self.tmp))
        return {"HOME": str(self.home), "USER": os.environ.get("USER", "u"), "TERM": "dumb", "MISE_OFFLINE": "1",
               "PATH": "%s:%s:/usr/bin:/bin:/usr/sbin:/sbin" % (self.shims, Path(MISE).parent),   # shims FIRST
               "MISE_DATA_DIR": str(self.tmp / "data"), "MISE_TRUSTED_CONFIG_PATHS": str(self.root),
               "MISE_SYSTEM_CONFIG_DIR": str(self.tmp / "system"),
               "MISE_STATE_DIR": str(scratch / "state"), "MISE_CACHE_DIR": str(scratch / "cache")}

    def zsh(self, flags, command):
        args = [ZSH, flags, command] if flags.endswith("c") else [ZSH, flags]
        done = subprocess.run(args, input=None if flags.endswith("c") else command + "\nexit\n",
                              capture_output=True, text=True, env=self.shell_env(), timeout=60, cwd=str(self.tmp))
        self.assertIn(done.returncode, (0, 1), done.stderr)
        return done.stdout.strip().splitlines() if done.stdout.strip() else []

    REFRESH = 'eval "$(mise hook-env -s zsh)"; '
    SHELLS = (("-c", ""), ("-lc", ""), ("-ic", ""), ("-lic", ""), ("-ic", REFRESH), ("-lic", REFRESH), ("-i", REFRESH), ("-il", REFRESH))

    def in_shells(self, command):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [pool.submit(self.zsh, flags, prefix + command) for flags, prefix in self.SHELLS]
            return [(mode, result.result()) for mode, result in zip(self.SHELLS, results)]

    def upgrade_shim(self):
        upgrade = self.home / ".config/mise/67_retire_workflows_shim.sh"
        self.apply(self.home, [upgrade], scripts=True, MISE_DATA_DIR=str(self.shims.parent))

    def assert_shim_log(self, outcome):
        record = json.loads((self.home / ".local/state/agent-harness/retire-workflows-shim.jsonl").read_text())
        self.assertEqual(record["outcome"], outcome)
        UUID(record["action_id"])
        self.assertIsNotNone(datetime.fromisoformat(record["ts"]).tzinfo)
        self.assertGreaterEqual(record["duration_ms"], 0)

    def test_upgrade_preserves_an_unrelated_executable(self):
        self.home = shutil.copytree(self.home, self.tmp / "home", symlinks=True)
        other = self.shims / "workflows"
        other.write_text("#!/bin/sh\nexit 7\n")
        other.chmod(0o755)
        self.upgrade_shim()
        self.assert_shim_log("skipped-not-mise")
        self.assertEqual(subprocess.run([other]).returncode, 7)

    def test_upgrade_logs_an_unresolvable_link_and_stops_without_removing_it(self):
        self.home = shutil.copytree(self.home, self.tmp / "home", symlinks=True)
        shim = self.shims / "workflows"
        shim.symlink_to(shim)
        with self.assertRaisesRegex(AssertionError, "retire_workflows_shim.*ERROR"):
            self.upgrade_shim()
        self.assertTrue(shim.is_symlink())
        self.assert_shim_log("error")

    def test_upgrade_keeps_local_mise_edits(self):
        self.home = shutil.copytree(self.home, self.tmp / "home", symlinks=True)
        config = self.home / ".config/mise/config.toml"
        config.write_text("# local edit\n")
        with self.assertRaisesRegex(AssertionError, "Check local edits"):
            self.apply(self.home, [config.parent / "66_retire_shared_config.sh"], scripts=True)
        self.assertEqual(config.read_text(), "# local edit\n")

    def test_the_wrappers_resolve_first_in_every_shell_agents_use(self):
        self.install()
        # A stale workflows shim wins in a shims-first shell until the upgrade runs.
        for name in ("workflows", "chezmoi"):
            (self.shims / name).symlink_to(MISE)
        self.assertEqual(self.zsh("-lic", "command -v workflows"), [str(self.shims / "workflows")])
        self.upgrade_shim()
        self.assert_shim_log("removed")
        self.assertFalse(os.path.lexists(self.shims / "workflows"))
        self.assertTrue((self.shims / "chezmoi").samefile(MISE))
        provider = self.bin / "change"
        self.assertTrue(os.access(provider, os.X_OK))
        self.assertTrue((self.home / ".local/bin/workflows").samefile(self.bin / "workflows"))
        self.assertIn(f'command = "{provider}"', (self.home / ".config/workflows/workflows.toml").read_text())
        for mode, found in self.in_shells("command -v workflows; command -v change; print -r -- $PATH"):
            with self.subTest(mode=mode):
                paths = found.pop().split(":")
                self.assertLess(paths.index(str(self.home / ".local/bin")), paths.index(str(self.bin)))
                self.assertEqual(found[-2:], [str(self.home / ".local/bin/workflows"), str(self.home / ".local/bin/change")])

    def test_full_activation_keeps_the_op_guard_and_pinned_chezmoi_ahead_of_local_copies(self):
        self.install()
        local = self.home / ".local/bin"
        guard = self.home / ".local/share/op-shim/op"
        config = self.home / ".config/mise"
        shared = tomllib.loads((ROOT / "dot_config/mise/config.toml").read_text())
        personal = tomllib.loads((config / "conf.d/00-personal.toml").read_text())
        self.assertEqual(shared["env"].pop("_"), {"path": ["{{ env.HOME }}/.local/share/agent-kit/bin"]})
        self.assertEqual(personal, shared)
        pin = personal["tools"]["chezmoi"]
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
        found = self.zsh("-il", lookup + self.REFRESH + lookup + "cd project; " + lookup)
        self.assertEqual(found, expected * 3)
        paths = self.zsh("-il", self.REFRESH + "print -r -- $PATH")[-1].split(":")
        self.assertLess(paths.index(str(self.shims)), paths.index(str(local)))

        # Upgrade an old desktop, then activate mise from bash with no zsh startup files.
        old = config / "config.toml"
        shutil.copy(ROOT / "dot_config/mise/config.toml", old)
        self.apply(self.home, [config / "66_retire_shared_config.sh"], scripts=True)
        self.assertFalse(old.exists())
        env = self.shell_env()
        env["PATH"] += os.pathsep + str(local)
        command = 'eval "$(mise env -s bash)" && command -v op chezmoi change workflows'
        bash = subprocess.run(["bash", "--noprofile", "--norc", "-c", command], cwd=self.tmp,
                              env=env, text=True, capture_output=True, check=True, timeout=60)
        self.assertEqual(bash.stdout.splitlines(), expected, bash.stderr)

    def test_where_the_wrapper_folder_is_absent_change_is_not_found_and_workflows_is_not_the_kits(self):
        for mode, found in self.in_shells('print -r -- "change=$(command -v change)" "workflows=$(command -v workflows)"'):
            with self.subTest(mode=mode):
                self.assertTrue(found[-1].startswith("change= workflows="), found)
                self.assertNotIn(str(self.bin), found[-1])

    def test_personal_zsh_loads_the_mise_drop_ins_and_disables_the_rust_provider(self):
        disabled = tomllib.loads("tools = " + self.zsh("-c", "mise settings get disable_tools")[0])["tools"]
        self.assertIn("lean-change", disabled)
        if sys.platform == "linux":
            self.assertIn("rust", disabled)
            self.assertIn("pi", disabled)

        tools = self.zsh("-il", self.REFRESH + "mise config ls --json")
        configured = {tool for config in json.loads("\n".join(tools)) for tool in config["tools"]}
        for tool in ("chezmoi", "npm:@tobilu/qmd", "npm:@opencode/browse", "github:kenn-io/agentsview", "antigravity-cli"):
            self.assertIn(tool, configured)


if __name__ == "__main__":
    unittest.main()
