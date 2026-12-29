import json
import runpy
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL_TMPL = ROOT / "dot_local/share/agent-harness/canonical/skills/council/SKILL.md.tmpl"
# Keep the leak checks in sync with triage.
FORBIDDEN_PATTERNS = runpy.run_path(str(ROOT / "tests/triaging-automated-review/test_skill.py"))["FORBIDDEN_PATTERNS"]


def render_skill(profile: str) -> str:
    res = subprocess.run(
        [
            "chezmoi",
            "execute-template",
            "--override-data",
            json.dumps({"profile": profile}),
        ],
        input=SKILL_TMPL.read_text(),
        text=True,
        capture_output=True,
        check=True,
    )
    return res.stdout


class SkillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.personal = render_skill("personal")
        cls.work = render_skill("axon-work-computer")

    def test_template_renders_valid_front_matter_on_both_profiles(self):
        self.assertFalse(SKILL_TMPL.with_name("SKILL.md").exists())
        for text in (self.personal, self.work):
            self.assertRegex(text, rf"^---\nname: {SKILL_TMPL.parent.name}\ndescription: Use when [^\n]+\n---\n")

    def test_no_work_profile_content(self):
        for text in (self.personal, self.work):
            for pattern, what in FORBIDDEN_PATTERNS:
                self.assertNotRegex(text, pattern, what)

    def test_personal_requires_all_three_companies_and_leaves_work_unchanged(self):
        first_lines = "\n".join(self.personal.splitlines()[:18])
        for phrase in (
            "council-start",
            "Claude, Codex and Gemini",
            "own blind seat",
            "--quote",
            "--message-id",
            "refuses and starts none: tell the Coordinator",
            "seat-models",
            "Code reviews are separate",
            "still gets around it",
        ):
            self.assertIn(phrase, first_lines)
        for forbidden_on_work in (
            "council-start",
            "Coordinator",
            "Claude, Codex and Gemini",
            "--quote",
            "--message-id",
            "Code reviews are separate",
            "still gets around it",
        ):
            self.assertNotIn(forbidden_on_work, self.work)
        self.assertIn("seat-models show", self.work)


if __name__ == "__main__":
    unittest.main()
