#!/usr/bin/env python3
"""The reading-review skill is a template: the work profile keeps the old text and the personal profile drops the retired board step.

Renders with the real chezmoi for each profile. Fails (does not skip) when chezmoi is not installed.
Run: python3 -I tests/reading-review/test_skill.py
"""
import functools
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "support"))
import source_slice  # noqa: E402  (execute-template reads a slice of the source: only the templates its text reaches)
SKILL = ROOT / "dot_local/share/agent-harness/canonical/skills/reading-review/SKILL.md.tmpl"
WORK_GOLDEN = ROOT / "tests/reading-review/fixtures/work-SKILL.md"  # the skill as it was before the personal text changed


@functools.cache
def render(profile):
    """The skill text for a profile, from one chezmoi call per profile in a process."""
    with tempfile.TemporaryDirectory() as home:
        config = Path(home) / "chezmoi.yaml"
        config.write_text("{}\n")
        override = json.dumps({"profile": profile})
        result = subprocess.run(
            ["chezmoi", "--source", str(source_slice.source_for(SKILL.read_text(encoding="utf-8"))), "--config", str(config), "execute-template", "--override-data", override],
            input=SKILL.read_text(encoding="utf-8"), capture_output=True, text=True, timeout=120,
        )
    assert result.returncode == 0, result.stderr
    return result.stdout


class ReadingReviewSkillTests(unittest.TestCase):
    def test_chezmoi_is_installed(self):
        self.assertIsNotNone(shutil.which("chezmoi"), "chezmoi is required: this test must not skip")

    def test_work_render_is_the_old_file(self):
        self.assertEqual(render("axon-work-computer"), WORK_GOLDEN.read_text(encoding="utf-8"))

    def test_work_leaves_out_the_seat_model_line_because_it_has_no_seat_model_file(self):
        # the personal "Who runs it" section reads seat-models; the work profile does not deploy that file
        self.assertNotIn("seat-models", render("axon-work-computer"))
        ignore = (ROOT / ".chezmoiignore").read_text(encoding="utf-8")
        block = ignore.split('{{- if ne .profile "personal" }}')
        self.assertTrue(any(".config/agent-harness/seat-models.json" in b.split("{{- end }}")[0] for b in block[1:]),
                        "seat-models.json is no longer personal only: render the Who runs it section on work too")

    def test_personal_drops_the_retired_board_step(self):
        text = render("personal")
        pattern = r"ledger|dashboard|board|Review item|TickTick|step 3|steps 1"
        self.assertEqual(re.findall(pattern, text, re.I), [])

    def test_personal_keeps_the_page_and_the_report(self):
        text = render("personal")
        self.assertTrue(text.startswith("---\nname: reading-review\n"))
        self.assertIn("1. **One shartifacts page**", text)
        self.assertIn("2. **A short report**", text)
        self.assertIn("give Michael the new URL", text)

    def test_personal_names_the_review_seat_model_by_lookup(self):
        text = render("personal")
        # the coordinator is sent to this section by name, so the launch rule must be inside it
        section = text.split("\n## Who runs it\n")[1].split("\n## ")[0]
        self.assertIn("seat-models get reviewers.NAME", section)
        self.assertIn("seat-models show", section)
        self.assertIn("`instance` from `seat-models get lead`. Use the default instance for that harness (`claudeAgent` for Claude Code).", section)
        self.assertNotIn("The reviewer instance has this skill off.", section)
        self.assertIsNone(re.search(r"claude-(opus|sonnet|haiku|fable)", text, re.I))
        self.assertNotIn("Loop Engine", text)

    def test_the_coordinator_is_sent_to_the_launch_rule_it_cannot_load_as_a_skill(self):
        # the coordinator picks the lead's model and instance before any lead can read the skill
        text = (ROOT / "dot_local/share/agent-harness/seats/coordinator.md").read_text(encoding="utf-8")
        bullets = [b for b in re.split(r"\n(?=- )", text) if re.search(r"reading.review", b, re.I)]
        self.assertEqual(len(bullets), 1, bullets)  # a second bullet could contradict the pointer
        self.assertIn("“Who runs it” in `~/.local/share/agent-harness/canonical/skills/reading-review/SKILL.md`", bullets[0])
        self.assertIn("Pi and Cursor launch their own way.", bullets[0])  # the skill gives its instance rule with no harness limit


if __name__ == "__main__":
    unittest.main()
