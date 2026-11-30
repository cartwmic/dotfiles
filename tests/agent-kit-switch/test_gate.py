"""The kit's wrappers, their lib and the settings file are managed on the personal profile only: without them the work Mac and termux keep the Rust `lean-change` and get no `workflows` or `change` command.

The real chezmoi lists what it manages for each profile (`chezmoi managed`: no files written, no network). The gate is the `agent_kit_config.enabled` block of .chezmoiignore.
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

KIT_FILES = {".local/share/agent-kit/bin/workflows", ".local/share/agent-kit/bin/change", ".local/share/agent-kit/libexec/kit.sh", ".config/workflows/workflows.toml"}
CHANGE_SKILL = {".local/share/agent-harness/canonical/skills/using-change/SKILL.md", ".local/share/agent-harness/canonical/skills/using-change/references/README.md"}
OLD_SKILL = {".local/share/agent-harness/canonical/skills/using-lean-change-provider/SKILL.md", ".local/share/agent-harness/canonical/skills/using-lean-change-provider/references/README.md"}
MISE_OFF = ".config/mise/conf.d/agent-kit.toml"   # the file that tells mise not to install the Rust lean-change: personal only
WORK_DATA = {"workGitHost": "git.example.test", "workGlmBaseUrl": "https://gateway.test", "workGlmKeyRef": "op://test/gateway",
             "workGlmModelId": "test-model", "workAwsProfile": "test-aws", "workDevportalMcpUrlRef": "op://test/devportal"}


def managed(profile, extra="", kind="files"):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n%s" % (profile, extra))
        home = root / "home"
        home.mkdir()
        run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                              "managed", "--include=" + kind, "--path-style=relative"], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=300)
        assert run.returncode == 0, run.stderr
        return set(run.stdout.split())


@unittest.skipUnless(shutil.which("chezmoi"), "needs chezmoi")
class ProfileGate(unittest.TestCase):
    def test_personal_manages_the_four_files(self):
        self.assertEqual(KIT_FILES - managed("personal"), set())

    def test_personal_gets_the_change_skill_and_the_mise_file_and_not_the_old_skill_or_the_old_wrapper(self):
        files = managed("personal")
        self.assertEqual((CHANGE_SKILL | {MISE_OFF}) - files, set())
        self.assertEqual((OLD_SKILL | {".local/share/agent-kit/bin/lean-change"}) & files, set())

    def test_the_work_profile_is_unchanged_it_keeps_the_rust_skill_and_gets_no_new_tool(self):
        """The work profile has no kit: the new tool is installed on the personal profile only, so work keeps the Rust `lean-change`, its skill and the shared pin."""
        files = managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
        self.assertEqual(OLD_SKILL - files, set())
        self.assertEqual((CHANGE_SKILL | {MISE_OFF}) & files, set())
        pins = (REPO / "dot_config/mise/config.toml").read_text()
        self.assertIn('lean-change = "github:cartwmic/loop-engine"', pins)
        self.assertNotIn("disable_tools", pins)   # the shared config is not where lean-change is switched off

    def test_the_retirement_script_runs_on_personal_and_not_on_the_work_profile(self):
        script = "64_retire_rust_lean_change_skill.sh"
        self.assertIn(script, managed("personal", kind="scripts"))
        self.assertNotIn(script, managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()), kind="scripts"))

    def test_the_work_profile_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())), set())

    def test_termux_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("termux"), set())

    def test_personal_links_the_two_wrappers_into_local_bin_and_work_and_termux_do_not(self):
        """~/.local/bin is on the PATH the agent harness keeps from its own start, so the links reach every seat's shell; the kit's own folder does not (it was made after that start)."""
        links = {".local/bin/change", ".local/bin/workflows"}
        self.assertEqual(links - managed("personal", kind="symlinks"), set())
        self.assertEqual(links & managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()), kind="symlinks"), set())
        self.assertEqual(links & managed("termux", kind="symlinks"), set())

    def test_the_links_point_at_the_kits_wrappers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "chezmoi.yaml").write_text("data:\n  profile: personal\n")
            home = root / "home"
            (home / ".local/bin").mkdir(parents=True)
            run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                                  "apply", "--exclude=scripts,externals", str(home / ".local/bin/change"), str(home / ".local/bin/workflows")],
                                 capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=300)
            self.assertEqual(run.returncode, 0, run.stderr)
            for name in ("change", "workflows"):
                self.assertEqual(os.readlink(home / ".local/bin" / name), str(home / ".local/share/agent-kit/bin" / name))


if __name__ == "__main__":
    unittest.main()
