import runpy
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/council/SKILL.md"
# Keep the leak checks in sync with triage.
FORBIDDEN_PATTERNS = runpy.run_path(str(ROOT / "tests/triaging-automated-review/test_skill.py"))["FORBIDDEN_PATTERNS"]


class SkillTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SKILL.read_text()
        cls.body = " ".join(cls.text.split("---\n", 2)[-1].split())

    def test_plain_skill_and_front_matter(self):
        self.assertFalse(SKILL.with_name("SKILL.md.tmpl").exists())
        self.assertRegex(self.text, rf"^---\nname: {SKILL.parent.name}\ndescription: Use when [^\n]+\n---\n")

    def test_no_work_profile_content(self):
        for pattern, what in FORBIDDEN_PATTERNS:
            self.assertNotRegex(self.text, pattern, what)

    def test_short_orchestration_with_one_review_bar(self):
        for ref in ("seat-models show", "reviewing-prs", "~/.local/share/agent-harness/finding-triage.md",
                    "~/.local/share/agent-harness/design-principles.md"):
            self.assertIn(ref, self.body)
        self.assertNotRegex(self.body, r"(?i)\b(?:n|\d+)\s*/\s*10\b|\bscore(?:s|card)?\b")

    def test_missing_seat_models_asks_the_owner(self):
        # .chezmoiignore keeps seat-models on personal machines, but this skill is installed on work ones too.
        self.assertRegex(self.body, r"Run `seat-models show` [^.]+\. If `seat-models` is missing, ask the owner which models to use\.")

    def test_independent_first_round_and_frozen_inputs(self):
        first = self.body.split("## Round 2", 1)[0]
        for pattern in (
            r"(?i)owner's question verbatim and the raw sources",
            r"(?i)ask what the user gets and when",
            r"(?i)save local inventory,\s*comparisons,\s*equivalents and collisions for round 2",
            r"(?i)read-only.*wait until everyone in the round has finished before editing",
        ):
            self.assertRegex(first, pattern)

    def test_coverage_requires_matching_evidence(self):
        for pattern in (
            r"(?i)claim\s+.covered.\s+or\s+.already handled.,\s*quote the local line at\s+`path:line`",
            r"(?i)same result at the same trigger and the same lifecycle stage",
            r"(?i)a merge gate cannot establish readiness or replace a pre-review check",
        ):
            self.assertRegex(self.body, pattern)

    def test_all_ideas_survive_comparison_and_reporting(self):
        second = self.body.split("## Round 2", 1)[1]
        for pattern in (
            r"(?i)every round 1 idea",
            r"(?i)only one reviewer caught",
            r"(?i)kept,\s*consolidated,\s*deferred\s+or\s+dropped\s+with\s+evidence",
            r"(?i)unify\s+or\s+replace\s+overlapping\s+tools",
            r"(?i)shared\s+primitive",
            r"(?i)incidental\s+local\s+defects\s+a\s+separate\s+section",
        ):
            self.assertRegex(second, pattern)


if __name__ == "__main__":
    unittest.main()
