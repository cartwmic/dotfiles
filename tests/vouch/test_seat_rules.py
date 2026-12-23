#!/usr/bin/env python3
"""The audit process locks (Owner Intent v9, F1.1) are written into the personal seat playbooks, and stay personal-only.

    python3 -m unittest discover -s tests/vouch -v
"""
import json
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import rules as rulebook  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
SEATS = REPO / "dot_local/share/agent-harness/seats"
IGNORE = (REPO / ".chezmoiignore").read_text(encoding="utf-8")

INVENTORY = ("~/.t3/workflows/*.ts", "canonical/skills", "~/.local/bin")
SIGN_OFF = ("vouch verify", "--level sign-off", "claim-check")
SWARM = ("cheap helpers", "seat-models get scout", "Hindsight", "qmd")


def rules(seat):
    return (SEATS / f"{seat}.md").read_text(encoding="utf-8")


class SeatRules(unittest.TestCase):
    def need(self, seat, tokens):
        text = rules(seat)
        for token in tokens:
            self.assertIn(token, text, f"{seat}.md is missing {token!r}")

    def test_lead_and_coordinator_inventory_live_workflows_skills_and_commands_before_planning(self):
        self.need("lead", INVENTORY)
        self.need("coordinator", ("lead.md", "inventory-before-planning"))

    def test_lead_and_coordinator_route_audit_swarms_to_cheap_helpers_with_hindsight_and_qmd_context(self):
        self.need("lead", SWARM)
        self.need("coordinator", ("lead.md", "helper-gathered audits", "Hindsight", "qmd"))

    def test_lead_and_coordinator_require_a_real_vouch_sign_off_on_audits_and_closeout(self):
        self.need("lead", SIGN_OFF + ("closeout", "vouch.ts", "vouch --help", "Waive", "vouch waive"))
        self.need("coordinator", ("lead.md", "vouch verify --json"))

    def test_reviewer_knows_how_to_be_a_vouch_reader(self):
        self.need("reviewer", ("vouch", "never the writer", "file-sha256", "`hidden-risk`", "`misleads`", "`note`"))

    def test_the_dedupe_pointers_carry_their_rule(self):
        self.need("lead", ("“Parallel work” in `profile-personal.md`",))
        self.need("coordinator", ("“Escalation (native T3)” in `profile-personal.md`",))
        self.need("main", ("`seat-models get main`", "plain English", "without inferring missing permission"))

    def test_main_never_reads_a_batch_reply_as_consent_a_card_must_give(self):
        self.need("main", ("never bypassing explicit per-card approval rules in `main-inbox`",))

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

    def test_owner_required_audits(self):
        self.assertIn("scout model setting (`seat-models get scout`)", rules("lead"))  # R16: scout is a model setting, so the lead's rules name it
        shared = (SEATS.parent / "canonical/instructions/AGENTS.md").read_text()
        self.assertIn("harness's question tool", shared)  # L22
        self.assertIn("about 120 words", shared)  # L23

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
        self.assertIn("starts with `Seat: Scout`", rules("lead"))  # the scheduled reads start the same way
        self.assertIn("starts with `Seat: Builder`", rules("lead"))  # tells a helper that builds from a lead, in T3's own record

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

    def test_the_coordinator_points_to_decision_clis_and_avoids_duplicating_lead_rules(self):
        self.need("coordinator", ("decision-open", "decision-answer", "gate-park --recommend", "--help", "URGENT:", "fleet-view --more notes", "fail closed on exit 1", "urgent: true", "lead.md", "decision-answer trust rule"))
        for gone in ("coordinator ask open", "t3 workflow store list", "DECISION_INPUT_END", "DECISION_NOTE_END", "<short-name>-<yyyymmdd>-<n>"):
            self.assertNotIn(gone, rules("coordinator"), "CLI heredoc manuals belong in --help, not duplicated in coordinator.md")
        for seat in ("lead", "reviewer", "computer"):
            self.assertNotIn("Always open cards via `decision-open`", rules(seat))

    def test_a_lead_settles_its_own_thread_at_closeout_and_the_coordinator_covers_a_miss(self):
        self.need("lead", (
            "open while unsettled, closed once settled", '`t3_thread_organize` with `action: "settle"` and no `threadId`',
            "Do not settle while waiting on anything", "a later message reopens it",
        ))
        self.need("coordinator", (
            '`t3_thread_organize` with `action: "settle"` and the lead\'s `threadId`',
            "no open decision, run, helper, or PR",
        ))
        for seat in ("reviewer", "computer"):
            self.assertNotIn("t3_thread_organize", rules(seat), "only a lead and the Coordinator close a workstream")

    def test_a_lead_starts_in_personal_hq_and_gives_its_own_thread_to_its_runs(self):
        self.need("coordinator", ("Start every lead as a top-level thread on the lead seat in `personal hq`", "`leads_outside_hq`"))
        self.need("lead", ("`notifyThreadId` set to your own thread id, never the Coordinator's", "your workstream"))
        self.assertNotIn("or the pinned Coordinator thread's", rules("lead"))

    def test_a_lead_forwards_run_owner_gates_to_the_coordinator(self):
        self.need("lead", ("is waiting on the owner", "t3_thread_send", "t3 workflow questions --json", "gate-park --recommend", "never a card", "never signal an owner gate yourself"))
        self.need("coordinator", ("leads forward owner gates here",))

    def test_a_lead_clears_its_own_paused_run_without_waiting_for_the_coordinator(self):
        self.need("lead", ("If told your run is paused, resume it (`t3 workflow resume <run id>`), cancel it (`t3 workflow cancel <run id>`), or state in one line why neither.", "Do not wait for the Coordinator."))

    def test_a_lead_carries_the_single_decision_answer_trust_rule(self):
        self.need("lead", ("(answered by Main)", "non-thread client label", "t3 workflow signal", "REASON MISSING", "NOT A LISTED CHOICE"))
        self.assertNotIn("REASON MISSING", rules("coordinator"), "coordinator.md points to lead.md instead of duplicating the trust paragraph")

    def test_the_coordinator_puts_the_item_key_in_a_card_it_opens_by_hand(self):
        self.need("coordinator", ('copy its `Item:` line into `"item"`', "does not open a duplicate"))


if __name__ == "__main__":
    unittest.main()
