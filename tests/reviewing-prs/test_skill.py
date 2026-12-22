#!/usr/bin/env python3
"""The reviewing-prs skill: the two Approve rule lines are in the template (outside any profile branch, so both profiles get them), and the agent-written header is in the
draft on the personal profile only.
Run: python3 -I -m unittest discover -s tests/reviewing-prs -v
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "dot_local/share/agent-harness/canonical/skills/reviewing-prs/SKILL.md.tmpl"
sys.path.insert(0, str(ROOT / "tests/support"))
from work_data import data_for  # noqa: E402

APPROVE_RULES = (
    "Approve is not used when a point must be fixed before merge: use Comment or Request changes.",
    "When the draft recommends Approve, frame every point as optional: the author can take it now or in a follow-up, never as a step before merge.",
)


class ApproveRuleTest(unittest.TestCase):
    longMessage = False  # a failure names the missing line only, not the whole skill

    def test_both_approve_rule_lines_are_in_the_skill(self):
        flat = " ".join(TEMPLATE.read_text().split())
        for line in APPROVE_RULES:
            self.assertIn(line, flat, "the reviewing-prs skill lacks this rule line: %s" % line)


@unittest.skipUnless(shutil.which("chezmoi"), "chezmoi needed")
class AgentHeaderTest(unittest.TestCase):
    """The gh wrapper refuses an agent's review without the header on personal, so the draft carries it before the owner approves the exact text."""
    PERSONAL_ONLY = re.compile(r'\{\{ if eq \.profile "personal" -\}\}\n.*?\{\{ end -\}\}\n', re.S)

    def render(self, profile, text):
        done = subprocess.run(["chezmoi", "--source", str(ROOT), "execute-template", "--override-data", json.dumps({"profile": profile, **data_for(profile)})],
                              input=text, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_the_personal_draft_step_puts_the_header_first_and_the_work_skill_has_none_of_it(self):
        source = TEMPLATE.read_text()
        personal, work = self.render("personal", source), self.render("axon-work-computer", source)
        draft = personal.split("## 5. Draft")[1].split("## 6.")[0]
        for part in ("Start the summary with the agent-written header", "`> [!NOTE]`", "`> 🤖 Agent-assisted reply for @LOGIN`"):
            self.assertIn(part, draft)
        self.assertNotIn("agent-written header", work)
        without, cut = self.PERSONAL_ONLY.subn("", source)
        self.assertEqual(cut, 1)
        self.assertEqual(work, self.render("axon-work-computer", without))      # the block leaves no byte behind on work


if __name__ == "__main__":
    unittest.main()
