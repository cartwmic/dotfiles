#!/usr/bin/env python3
"""Structural seat-policy, model-reference, rule-id, work-isolation and CLI checks for the personal seat playbooks.

    python3 -m unittest discover -s tests/vouch -v
"""
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import rules as rulebook  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SEATS = REPO / "dot_local/share/agent-harness/seats"
IGNORE = (REPO / ".chezmoiignore").read_text(encoding="utf-8")


def rules(seat):
    return (SEATS / f"{seat}.md").read_text(encoding="utf-8")


class SeatRules(unittest.TestCase):
    def test_no_seat_playbook_hardcodes_a_claude_model(self):
        # models are looked up with `seat-models get`; a name written here goes stale when the table changes
        playbooks = sorted(SEATS.glob("*.md"))
        self.assertTrue({"main.md", "coordinator.md"} <= {p.name for p in playbooks}, playbooks)
        for path in playbooks:
            with self.subTest(path.name):
                self.assertNotRegex(path.read_text(encoding="utf-8"), r"(?i)claude-(opus|sonnet|haiku|fable)")

    def test_loaded_rule_files_cite_no_bare_rule_id(self):
        # Once the tags leave the loaded files, a bare id like S-LEAD-10 points at nothing the reader has. Name the section or quote the bullet instead.
        for name in rulebook.OUTPUTS:
            text = (rulebook.HARNESS / name).read_text(encoding="utf-8")
            self.assertIsNone(rulebook.CITED_ID.search(text), f"{name} cites a bare rule id: {rulebook.CITED_ID.search(text) and rulebook.CITED_ID.search(text).group(0)}")

    def test_builder_and_scout_are_model_settings_not_roles(self):
        policy = json.loads((SEATS / "seats.json").read_text())
        self.assertEqual(set(policy["seats"]), {"coordinator", "lead", "reviewer", "computer", "homelab-chat"})  # main's role runs in its own app
        self.assertEqual(set(policy["helper_settings"]), {"builder", "scout"})
        self.assertEqual({p.stem for p in SEATS.glob("*.md")} - {"CONTRACT"}, {"main", "coordinator", "lead", "reviewer", "computer"})
        seed = json.loads((REPO / "dot_config/private_agent-harness/create_seat-models.json").read_text())
        for name, setting in policy["helper_settings"].items():
            self.assertNotIn("playbook", setting)
            self.assertIn(name, seed)  # the owner still picks what helpers and scheduled reads run on
            self.assertIn(f"seat-models get {name}", rules("lead"))

    def test_no_invented_playbook_ids_were_added_for_the_new_rules(self):
        # The new bullets cite no playbook id (`ecd63156`-style): an id must come from the playbook, not from a builder.
        for seat in ("lead", "coordinator", "reviewer"):
            for line in rules(seat).splitlines():
                if "vouch" in line or "inventory" in line:
                    self.assertIsNone(re.search(r"`[0-9a-f]{8}`", line), f"{seat}.md: {line[:60]}")

    def test_the_seat_files_the_vouch_command_and_its_workflow_stay_off_the_work_profile(self):
        # the block that ignores the seat files is the one `if ne .profile "personal"`, and the vouch paths sit in that same block
        at = IGNORE.index(".local/share/agent-harness/seats\n")
        start = IGNORE.rindex("{{- if", 0, at)
        block = IGNORE[start : IGNORE.index("{{- end }}", at)]
        self.assertTrue(block.startswith('{{- if ne .profile "personal" }}'), block[:60])
        for path in (".local/share/vouch\n", ".local/share/vouch/**", ".local/bin/vouch\n", ".t3/workflows\n", ".t3/workflows/**"):
            self.assertIn(path, block + "\n", f"{path.strip()} must be in the personal-only ignore block")

    def test_decision_open_explains_what_the_coordinator_brief_leaves_to_it(self):
        help_text = subprocess.run([sys.executable, "-B", str(REPO / "dot_local/bin/executable_decision-open"), "--help"], capture_output=True, text=True, check=True, timeout=30).stdout
        for words in ('copy its Item: line into "item"', '"urgent":false', "fail closed; stop and tell Main", "--send-with-missing", "inbox off"):
            self.assertIn(words, help_text)


if __name__ == "__main__":
    unittest.main()
