"""Exercise both the archive installer and the skill links without a download."""
import subprocess
import unittest

from test_coverage import managed, source_tree
import source_slice

ROOT = ".local/share/agent-harness/external-skills"
GUIDES = ("anomalyco/blood", "dotfiles/blood-local")


class BloodGuides(unittest.TestCase):
    def test_only_personal_agents_get_the_guides(self):
        for profile in ("axon-work-computer", "termux"):
            self.assertFalse([p for p in managed(profile) if p.startswith((ROOT + "/anomalyco", ROOT + "/dotfiles"))])

        scratch = source_tree.ScratchChezmoi()
        external = scratch.home / ROOT
        targets = [external / g for g in GUIDES]
        marker = external.parent / "canonical/mcp/antigravity-exclude.txt"
        for path in [marker, *targets]:
            path.parent.mkdir(parents=True, exist_ok=True)
        source = source_slice.apply_source("dot_local/share/agent-harness/external-skills",
                                           "dot_local/share/agent-harness/canonical/mcp/antigravity-exclude.txt")
        result = scratch.run("--source", source, "apply", "--no-tty", "--exclude", "scripts", marker, *targets, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        (external.parent / "canonical/skills").mkdir(exist_ok=True)
        adapter = source_tree.REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"
        subprocess.run(["sh", adapter, "skills"], check=True, env=source_tree.chezmoi_env(scratch.home))
        for harness in (".claude/skills", ".codex/skills", ".pi/agent/skills", ".agents/skills", ".gemini/config/skills"):
            for target in targets:
                guide = scratch.home / harness / target.name / "SKILL.md"
                self.assertTrue(guide.samefile(target / "SKILL.md"), guide)
            for name in ("examples/hello.blood", "references/errors.md"):
                self.assertTrue((scratch.home / harness / "blood" / name).samefile(targets[0] / name))

    def test_archive_follows_the_compiler(self):
        scratch = source_tree.ScratchChezmoi()
        pins = (source_tree.REPO / "scripts/ci-tool-pins.txt").read_text()
        versions = {line.split()[1] for line in pins.splitlines() if line.startswith("blood ")}
        version, = versions
        template = (source_tree.REPO / "dot_local/share/agent-harness/external-skills/.chezmoiexternal.toml").read_text()
        source = scratch.root / "source"
        (source / "scripts").mkdir(parents=True)
        for tag in (version, "v99.88.77"):
            (source / "scripts/ci-tool-pins.txt").write_text(pins.replace(version, tag))
            result = scratch.run("--source", source, "execute-template", template, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('include = ["*/skills/blood/**"]', result.stdout)
            self.assertIn(f"https://github.com/anomalyco/blood/archive/refs/tags/{tag}.tar.gz", result.stdout)


if __name__ == "__main__":
    unittest.main()
