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
        cls.body = " ".join(cls.text.split("---\n", 2)[-1].split())

    def test_plain_skill_and_front_matter(self):
        self.assertFalse(SKILL.with_name("SKILL.md.tmpl").exists())
        self.assertRegex(self.text, rf"^---\nname: {SKILL.parent.name}\ndescription: Use whenever [^\n]+\n---\n")

    def test_no_work_profile_content(self):
        for pattern, what in FORBIDDEN_PATTERNS:
            self.assertNotRegex(self.text, pattern, what)

    def test_all_comments_use_the_checked_body(self):
        for term in ("top-level PR comments", "inline review comments", "thread replies", "bot re-run",
                     "pr-thread-reply", "--body-file", "public-text-check", "quoted text", "attachments"):
            self.assertIn(term, self.body)
        self.assertRegex(self.body, r"Never [^.]*gh pr comment[^.]*gh api")

    def test_owner_approves_the_exact_reply_to_a_person_before_it_is_sent(self):
        self.assertRegex(self.body, r"For a reply to a person, show the owner the final text[^.]*approval[^.]*exact reply before sending\.")

    def test_attribution_comes_from_the_helper(self):
        self.assertEqual(self.text.count("> [!NOTE]\n> 🤖 Agent-assisted reply for @<login>"), 1)
        self.assertIn("active `gh` login", self.body)
        self.assertRegex(self.body, r"Never [^.]*header[^.]*model name")

    def test_verify_before_resolving_and_never_double_post(self):
        self.assertRegex(self.body, r"public-text-check[^.]*posts once[^.]*verifies[^.]*ID, URL and body")
        self.assertRegex(self.body, r"(?i)after a verified post[^.]*participants[^.]*past 20 replies")
        self.assertRegex(self.body, r"resolves only [^.]*bot or the owner")
        self.assertRegex(self.body, r"(?i)human or unknown [^.]*open")
        self.assertRegex(self.body, r"(?i)exit 3.*posted URL[^.]*never retry")
        self.assertRegex(self.body, r"(?i)exit 2 with `post-failed`.*look on the pull request before you try again")


if __name__ == "__main__":
    unittest.main()
