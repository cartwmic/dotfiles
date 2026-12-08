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
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APPLY = REPO / "dot_local/user_scripts/executable_apply_harness_config.sh"
CANONICAL = REPO / "dot_local/share/agent-harness/canonical"
SKILL = "searching-with-qmd"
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
        (cls.tmp / "external").mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(cls.home), "AGENT_HARNESS_CANONICAL_ROOT": str(CANONICAL),
               "AGENT_HARNESS_EXTERNAL_ROOT": str(cls.tmp / "external"), "AGENT_HARNESS_GENERATED_ROOT": str(cls.tmp / "gen")}
        r = subprocess.run(["sh", str(APPLY), "skills"], env=env, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        assert r.returncode == 0, r.stdout + r.stderr

    def test_each_harness_folder_links_the_canonical_skill(self):
        for harness, folder in FOLDERS.items():
            with self.subTest(harness):
                link = self.home / folder / SKILL
                self.assertTrue(link.is_symlink(), str(link))
                self.assertEqual(link.resolve(), (CANONICAL / "skills" / SKILL).resolve())

    def test_cursor_has_no_second_folder_that_would_list_the_skill_twice(self):
        self.assertFalse((self.home / ".cursor/skills").exists())

    def test_the_text_each_harness_reads_is_keyword_search_by_full_path(self):
        for harness, folder in FOLDERS.items():
            with self.subTest(harness):
                self.assertEqual(text_problems((self.home / folder / SKILL / "SKILL.md").read_text()), [])


class TextCheckControlTest(unittest.TestCase):
    """The text check fails on the texts it exists for."""

    def test_the_real_skill_text_passes(self):
        self.assertEqual(text_problems((CANONICAL / "skills" / SKILL / "SKILL.md").read_text()), [])

    def test_fails_on_an_instruction_to_run_qmd_query(self):
        self.assertTrue(text_problems('Use ~/.local/bin/qmd search.\n- Run ~/.local/bin/qmd query "x"\n'))

    def test_fails_on_an_instruction_to_run_qmd_vsearch(self):
        self.assertTrue(text_problems("Use ~/.local/bin/qmd search.\nTry qmd vsearch first.\n"))

    def test_fails_without_the_full_path(self):
        self.assertTrue(text_problems('Run qmd search "x"\n- Never run `qmd query`\n'))


if __name__ == "__main__":
    unittest.main()
