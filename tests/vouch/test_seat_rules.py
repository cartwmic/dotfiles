#!/usr/bin/env python3
"""The audit process locks (Owner Intent v9, F1.1) are written into the personal seat playbooks, and stay personal-only.

    python3 -m unittest discover -s tests/vouch -v
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SEATS = REPO / "dot_local/share/agent-harness/seats"
IGNORE = (REPO / ".chezmoiignore").read_text(encoding="utf-8")

INVENTORY = ("~/.t3/workflows/*.ts", "canonical/skills", "~/.local/bin")
SIGN_OFF = ("vouch verify", "--level sign-off", "claim-check")
SWARM = ("scout seat", "Haiku 5.5 xhigh", "Hindsight", "qmd")


def rules(seat):
    return (SEATS / f"{seat}.md").read_text(encoding="utf-8")


class SeatRules(unittest.TestCase):
    def need(self, seat, tokens):
        text = rules(seat)
        for token in tokens:
            self.assertIn(token, text, f"{seat}.md is missing {token!r}")

    def test_planner_and_lead_inventory_live_workflows_skills_and_commands_before_planning(self):
        self.need("planner", INVENTORY)
        self.need("lead", INVENTORY)
        self.need("coordinator", ("~/.t3/workflows/*.ts",))

    def test_lead_and_coordinator_route_audit_swarms_to_scouts_with_hindsight_and_qmd_context(self):
        self.need("lead", SWARM)
        self.need("coordinator", SWARM)

    def test_lead_and_coordinator_require_a_real_vouch_sign_off_on_audits_and_closeout(self):
        self.need("lead", SIGN_OFF + ("closeout", "vouch.ts"))
        self.need("coordinator", SIGN_OFF + ("closeout",))
        self.need("planner", ("vouched",))

    def test_reviewer_knows_how_to_be_a_vouch_reader(self):
        self.need("reviewer", ("vouch", "never the writer", "file-sha256", "FAIL"))

    def test_no_invented_playbook_ids_were_added_for_the_new_rules(self):
        # The new bullets cite no playbook id (`ecd63156`-style): an id must come from the playbook, not from a builder.
        for seat in ("lead", "coordinator", "planner", "reviewer"):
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


if __name__ == "__main__":
    unittest.main()
