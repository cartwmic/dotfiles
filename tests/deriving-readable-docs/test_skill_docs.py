"""Structural checks on deriving-readable-docs: no owner/ledger leaks, called scripts and flags exist, referenced files exist, no orphan scripts.
Run: python3 -I tests/deriving-readable-docs/test_skill_docs.py"""
import re
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[2] / "dot_local/share/agent-harness/canonical/skills/deriving-readable-docs"
SKILL = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
DRAFTING = (SKILL_DIR / "references/drafting.md").read_text(encoding="utf-8")
READER = (SKILL_DIR / "references/reader-check.md").read_text(encoding="utf-8")
CHECK_BRIEF = (SKILL_DIR / "references/check-brief.md").read_text(encoding="utf-8")
CALLED_FROM_SKILL = ("surfaces.py", "check_citations.py", "lint_main.py", "assemble.py", "slice.py", "score.py", "harvest_points.py", "stamp.py", "lint_brief.py", "final_recheck.py")


class SkillStructureTest(unittest.TestCase):
    def test_no_skill_file_cites_a_ledger_id_or_names_the_owner(self):
        found = []
        for f in sorted(SKILL_DIR.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                for n, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if re.search(r"(?i)decision #\d|\bask #?\d|ledger|\bMichael\b|(?<![\w&])#\d{3,}\b", line):
                        found.append("%s:%d" % (f.relative_to(SKILL_DIR), n))
        self.assertEqual(found, [])

    def test_each_mechanical_script_is_called_by_its_path_and_exists(self):
        for name in CALLED_FROM_SKILL:
            self.assertIn("scripts/" + name, SKILL, name)
            self.assertTrue((SKILL_DIR / "scripts" / name).is_file(), name)

    def test_every_flag_in_a_command_is_one_its_script_has(self):
        seen = 0
        for cmd in re.findall(r"`(python3 -I [^`]+)`", SKILL + READER + DRAFTING + CHECK_BRIEF):
            script = re.search(r"scripts/(\w+\.py)", cmd)
            self.assertIsNotNone(script, cmd)
            source = (SKILL_DIR / "scripts" / script.group(1)).read_text(encoding="utf-8")
            for flag in re.findall(r"(?<![\w-])(--[a-z][a-z-]*)", cmd):
                self.assertIn(flag, source, "%s is not a flag of %s" % (flag, script.group(1)))
                seen += 1
        self.assertGreater(seen, 8)

    def test_every_reference_file_named_exists(self):
        named = set(re.findall(r"references/([\w.-]+)", SKILL + DRAFTING))
        self.assertTrue(named)
        for name in named:
            self.assertTrue((SKILL_DIR / "references" / name).is_file(), name)

    def test_no_script_is_left_that_nothing_calls(self):
        """A script the skill no longer uses is deleted in the same change: each one is named by SKILL.md, drafting.md or another script."""
        scripts = sorted((SKILL_DIR / "scripts").glob("*.py"))
        corpus = {p.name: p.read_text(encoding="utf-8") for p in scripts}
        corpus["SKILL.md"], corpus["drafting.md"] = SKILL, DRAFTING
        for p in scripts:
            users = [n for n, text in corpus.items() if n != p.name and (p.name in text or p.stem in text and re.search(r"import %s\b|from %s import" % (p.stem, p.stem), text))]
            self.assertTrue(users, "%s is used by nothing" % p.name)


if __name__ == "__main__":
    unittest.main()
