"""The kit's wrappers, their lib and the settings file are managed on the personal profile only: without them the work Mac and termux keep the Rust `lean-change` and get no `workflows` or `change` command.

The real chezmoi lists what it manages for each profile (`chezmoi managed`: no files written, no network). The gate is the `agent_kit_config.enabled` block of .chezmoiignore.
"""
import hashlib
import json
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
SKILLS = ".local/share/agent-harness/canonical/skills"
# The eight skills retired on 2026-12-05, on every profile: no file of any of them is managed (.chezmoiremove takes the deployed folders away).
RETIRED_SKILLS = ("status-page", "catching-up-the-owner", "coordinating-loop-engine", "using-loop-engine", "using-change", "using-lean-change-provider",
                  "using-policy-document-provider", "desloppify")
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

    def test_personal_gets_the_mise_file_and_not_the_old_wrapper(self):
        files = managed("personal")
        self.assertIn(MISE_OFF, files)
        self.assertNotIn(".local/share/agent-kit/bin/lean-change", files)

    def test_none_of_the_eight_retired_skills_has_a_managed_file_on_any_profile(self):
        for profile, extra in (("personal", ""), ("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())), ("termux", "")):
            with self.subTest(profile=profile):
                files = managed(profile, extra)
                stale = sorted(f for f in files for name in RETIRED_SKILLS if f == "%s/%s" % (SKILLS, name) or f.startswith("%s/%s/" % (SKILLS, name)))
                self.assertEqual(stale, [])
                self.assertEqual([f for f in files if f.startswith(".chezmoitemplates/skill-texts")], [])
                if profile != "termux":  # termux ignores the whole harness tree; elsewhere a kept skill shows the listing is not empty for a trivial reason
                    self.assertTrue([f for f in files if f.startswith(SKILLS + "/reviewing-prs/")])

    def test_systematic_debugging_names_the_change_command_where_the_kit_is_and_lean_change_where_it_is_not(self):
        """The skill's one profile-gated line (a template): it names the command that exists on the machine, and no retired skill."""
        dest = ".local/share/agent-harness/canonical/skills/systematic-debugging/SKILL.md"
        for profile, extra, command in (("personal", "", "`change` command"), ("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()), "`lean-change` command")):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "chezmoi.yaml").write_text("data:\n  profile: %s\n%s" % (profile, extra))
                home = root / "home"
                home.mkdir()
                run = subprocess.run(["chezmoi", "--source", str(source_tree.source()), "--config", str(root / "chezmoi.yaml"), "--config-format", "yaml", "--destination", str(home),
                                      "cat", str(home / dest)], capture_output=True, text=True, env=source_tree.chezmoi_env(home), timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertIn("the %s's old-versus-new check enforces failing-first" % command, run.stdout)
                self.assertNotIn("using-change", run.stdout)
                self.assertNotIn("using-lean-change-provider", run.stdout)

    def test_work_mise_shells_and_guide_match_the_pre_split_bytes(self):
        # SHA-256 of the literal work files at be668c77a. The test also runs in archives without .git.
        baseline = {
            ".zshenv": "9d937ce45b18f618172d9ff5d24eeefae96ecb1f736d13ca963c701a2a41b1d4",
            ".zprofile": "50402468bbb5000b0bed90aee00cc888f1852eaf128ffc6cbe1e16d7ad1eedd8",
            ".local/share/agent-harness/README.md": "d301b38753ed4d55f45bf424afa90bcf3d210a7757c401555a3acfecee453e71",
        }
        golden = REPO / "tests/golden-effects/work-mac.jsonl"
        self.assertEqual(hashlib.sha256(golden.read_bytes()).hexdigest(),
                         "b084842e6bfc405623105398746091f176f95c97ace189f09d34effb5d6dd3c7")
        work = source_tree.ScratchChezmoi("axon-work-computer")
        for target, expected in baseline.items():
            for system in ("linux", "darwin"):
                with self.subTest(target=target, system=system):
                    data = json.dumps({**WORK_DATA, "chezmoi": {"os": system}})
                    rendered = work.run("cat", "--override-data", data, work.home / target, check=True).stdout
                    self.assertEqual(hashlib.sha256(rendered).hexdigest(), expected)

        # Work always deploys the current literal pins. Keep a fixed example of the
        # pre-split PATH independently of the versions changed by a release bump.
        literal = "dot_config/mise/config.toml"
        fixture = b'[env]\n_.path = ["{{ env.HOME }}/.local/share/agent-kit/bin"]\n[tools]\ngh = "2.50.0"\n'
        source = work.root / "fixture"
        (source / literal).parent.mkdir(parents=True)
        (source / literal).write_bytes(fixture)
        shutil.copy(REPO / "dot_config/mise/.chezmoiignore", source / "dot_config/mise")
        shutil.copytree(REPO / ".chezmoitemplates", source / ".chezmoitemplates")
        for system in ("linux", "darwin"):
            data = json.dumps({**WORK_DATA, "chezmoi": {"os": system}})
            for tree, expected in ((source, fixture), (source_tree.source(), (REPO / literal).read_bytes())):
                with self.subTest(system=system, tree=tree):
                    rendered = work.run("--source", tree, "cat", "--override-data", data,
                                        work.home / ".config/mise/config.toml", check=True).stdout
                    self.assertEqual(rendered, expected)

    def test_the_work_profile_has_no_kit_so_it_keeps_the_shared_rust_pin_and_gets_no_mise_file(self):
        """The work profile has no kit: the new tool is installed on the personal profile only, so work keeps the Rust `lean-change` and the shared pin."""
        files = managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()))
        self.assertNotIn(MISE_OFF, files)
        pins = (REPO / "dot_config/mise/config.toml").read_text()
        self.assertIn('lean-change = "github:cartwmic/loop-engine"', pins)
        self.assertNotIn("disable_tools", pins)   # the shared config is not where lean-change is switched off

    def test_the_retirement_script_runs_on_personal_and_not_on_the_work_profile(self):
        script = "64_retire_rust_lean_change_skill.sh"
        self.assertIn(script, managed("personal", kind="scripts"))
        self.assertNotIn(script, managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items()), kind="scripts"))

    def test_workflows_shim_cleanup_only_runs_on_personal_desktops(self):
        script = ".config/mise/conf.d/67_retire_workflows_shim.sh"
        self.assertIn(script, managed("personal", kind="scripts"))
        self.assertNotIn(script, managed("axon-work-computer", "  agentKit: {enabled: true}\n", kind="scripts"))
        self.assertNotIn(script, managed("termux", kind="scripts"))
        if sys.platform == "linux":
            self.assertNotIn(script, managed("personal", "  container: {enabled: true}\n", kind="scripts"))

    def test_desktop_config_and_both_migration_hooks_follow_the_kit_setting(self):
        # The separate agent-events gate requires the kit on personal. Exercise the mise gate itself.
        cm = source_tree.ScratchChezmoi()
        source = cm.root / "source"
        shutil.copytree(REPO / "dot_config/mise", source / "dot_config/mise")
        shutil.copytree(REPO / ".chezmoitemplates", source / ".chezmoitemplates")
        literal = ".config/mise/config.toml"
        migration = {".config/mise/conf.d/" + name for name in (
            "00-personal.toml", "66_retire_shared_config.sh", "67_retire_workflows_shim.sh")}
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                cm.config.write_text(f"data:\n  profile: personal\n  agentKit: {{enabled: {str(enabled).lower()}}}\n")
                listed = cm.run("--source", source, "managed", "--path-style=relative", text=True, check=True)
                actual = set(listed.stdout.splitlines()) & (migration | {literal})
                self.assertEqual(actual, migration if enabled else {literal})
                if not enabled:
                    rendered = cm.run("--source", source, "cat", cm.home / literal, check=True)
                    self.assertEqual(rendered.stdout, (REPO / "dot_config/mise/config.toml").read_bytes())

    def test_the_work_profile_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())), set())

    def test_termux_manages_none_of_them(self):
        self.assertEqual(KIT_FILES & managed("termux"), set())

    def test_personal_links_workflows_and_installs_change_and_land(self):
        """~/.local/bin is on the PATH the agent harness keeps from its own start, so the links reach every seat's shell; the kit's own folder does not (it was made after that start)."""
        commands = {".local/bin/change", ".local/bin/land"}
        self.assertEqual(commands - managed("personal"), set())
        self.assertFalse(commands & managed("axon-work-computer", "".join("  %s: %s\n" % kv for kv in WORK_DATA.items())))
        self.assertFalse(commands & managed("termux"))
        links = {".local/bin/workflows"}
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
            self.assertEqual((home / ".local/bin/change").read_bytes(), (REPO / "dot_local/bin/executable_change").read_bytes())
            for name in ("workflows",):
                self.assertEqual(os.readlink(home / ".local/bin" / name), str(home / ".local/share/agent-kit/bin" / name))


if __name__ == "__main__":
    unittest.main()
