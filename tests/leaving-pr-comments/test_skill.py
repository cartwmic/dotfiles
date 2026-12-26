import runpy
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/leaving-pr-comments/SKILL.md"
# Keep the leak checks in sync with triage.
FORBIDDEN_PATTERNS = runpy.run_path(str(ROOT / "tests/triaging-automated-review/test_skill.py"))["FORBIDDEN_PATTERNS"]


class SkillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text()

    def test_plain_skill_and_front_matter(self):
        self.assertFalse(SKILL.with_name("SKILL.md.tmpl").exists())
        self.assertRegex(self.text, rf"^---\nname: {SKILL.parent.name}\ndescription: Use whenever [^\n]+\n---\n")

    def test_no_work_profile_content(self):
        for pattern, what in FORBIDDEN_PATTERNS:
            self.assertNotRegex(self.text, pattern, what)


if __name__ == "__main__":
    unittest.main()
