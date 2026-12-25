"""The harness skills folders reach the one QMD skill, and the skill says "keyword search by full path only" (docs/qmd.md).

Covered here: Pi, Claude Code, Cursor and agy. Cursor has no skills folder of its own; apply_harness_config.sh links its skills through
~/.agents/skills. agy goes through ~/.gemini/config/skills, which is linked only where canonical/mcp/antigravity-exclude.txt exists.

Codex and Cursor are covered at the skill-link level only: no real session was run in either, because neither CLI is logged in on omarchy.
(Codex's link is also covered by tests/sync-harness-skills.) No harness CLI runs in this test.

It runs the real `skills` step of apply_harness_config.sh on the real canonical tree, into a scratch HOME.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tests/support"))
import source_slice  # noqa: E402
import source_tree  # noqa: E402
APPLY = REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"
CANONICAL = REPO / "dot_local/share/agent-harness/canonical"
SKILL = "searching-with-qmd"
SKILL_TMPL = CANONICAL / "skills" / SKILL / "SKILL.md.tmpl"


def render_skill(profile):
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp) / "home"
        home.mkdir()
        cfg = Path(tmp) / "chezmoi.yaml"
        cfg.write_text("data:\n  profile: %s\n" % profile)
        src = source_slice.source_for(SKILL_TMPL.read_text())
        r = subprocess.run(["chezmoi", "--source", str(src), "--config", str(cfg), "--config-format", "yaml",
                            "--destination", str(home), "execute-template"],
                           input=SKILL_TMPL.read_text(), capture_output=True, text=True,
                           env=source_tree.chezmoi_env(home), timeout=60)
        assert r.returncode == 0, r.stderr
        return r.stdout
FOLDERS = {
    "Pi": ".pi/agent/skills",
    "Claude Code": ".claude/skills",
    "Cursor (through the shared folder)": ".agents/skills",
    "agy": ".gemini/config/skills",
}
FULL_PATH = "~/.local/bin/qmd search"
FORBIDDEN = re.compile(r"qmd\s+(query|vsearch)")


def text_problems(text):
    """What is wrong with the skill text. `qmd query` and `qmd vsearch` may appear only on a line that starts "- Never run"
    (the skill's own ban: the brief's "no qmd query" would fail on that line)."""
    problems = []
    if FULL_PATH not in text:
        problems.append("does not name " + FULL_PATH)
    for line in text.splitlines():
        if FORBIDDEN.search(line) and not line.startswith("- Never run"):
            problems.append("tells the reader to run: " + line.strip())
    return problems


class ReachTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.tmp)
        cls.home = cls.tmp / "home"
        cls.canonical = cls.tmp / "canonical"
        shutil.copytree(CANONICAL, cls.canonical)
        skill_dir = cls.canonical / "skills" / SKILL
        (skill_dir / "SKILL.md").write_text(render_skill("personal"))
        (skill_dir / "SKILL.md.tmpl").unlink()
        (cls.tmp / "external").mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(cls.home), "AGENT_HARNESS_CANONICAL_ROOT": str(cls.canonical),
               "AGENT_HARNESS_EXTERNAL_ROOT": str(cls.tmp / "external"), "AGENT_HARNESS_GENERATED_ROOT": str(cls.tmp / "gen")}
        r = subprocess.run(["sh", str(APPLY), "skills"], env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert r.returncode == 0, r.stdout + r.stderr

    def test_each_harness_folder_links_the_canonical_skill(self):
        for harness, folder in FOLDERS.items():
            with self.subTest(harness):
                link = self.home / folder / SKILL
                self.assertTrue(link.is_symlink(), str(link))
                self.assertEqual(link.resolve(), (self.canonical / "skills" / SKILL).resolve())

    def test_cursor_has_no_second_folder_that_would_list_the_skill_twice(self):
        self.assertFalse((self.home / ".cursor/skills").exists())

    def test_the_text_each_harness_reads_is_keyword_search_by_full_path(self):
        for harness, folder in FOLDERS.items():
            with self.subTest(harness):
                self.assertEqual(text_problems((self.home / folder / SKILL / "SKILL.md").read_text()), [])


class TextCheckControlTest(unittest.TestCase):
    """The text check fails on the texts it exists for."""

    def test_the_real_skill_text_passes(self):
        for profile in ("personal", "axon-work-computer"):
            with self.subTest(profile=profile):
                self.assertEqual(text_problems(render_skill(profile)), [])

    def test_fails_on_an_instruction_to_run_qmd_query(self):
        self.assertTrue(text_problems('Use ~/.local/bin/qmd search.\n- Run ~/.local/bin/qmd query "x"\n'))

    def test_fails_on_an_instruction_to_run_qmd_vsearch(self):
        self.assertTrue(text_problems("Use ~/.local/bin/qmd search.\nTry qmd vsearch first.\n"))

    def test_fails_without_the_full_path(self):
        self.assertTrue(text_problems('Run qmd search "x"\n- Never run `qmd query`\n'))


if __name__ == "__main__":
    unittest.main()
