#!/usr/bin/env python3
"""The audit process locks (Owner Intent v9, F1.1) are written into the personal seat playbooks, and stay personal-only.

    python3 -m unittest discover -s tests/vouch -v
"""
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
SWARM = ("scout seat", "seat-models get scout", "Hindsight", "qmd")


def rules(seat):
    return (SEATS / f"{seat}.md").read_text(encoding="utf-8")


class SeatRules(unittest.TestCase):
    def need(self, seat, tokens):
        text = rules(seat)
        for token in tokens:
            self.assertIn(token, text, f"{seat}.md is missing {token!r}")

    def test_lead_and_coordinator_inventory_live_workflows_skills_and_commands_before_planning(self):
        self.need("lead", INVENTORY)
        self.need("coordinator", ('- Inventory live workflows, skills and commands before briefing a plan, and put what exists in the brief: commands in `lead.md` (the bullet "Before planning, take an inventory").',))

    def test_lead_and_coordinator_route_audit_swarms_to_scouts_with_hindsight_and_qmd_context(self):
        self.need("lead", ("scout seat", "seat-models get scout", "Hindsight", "qmd"))
        self.need("coordinator", SWARM)
        self.need("coordinator", ('- Audit swarms gather with the scout seat (`seat-models get scout`) briefed with Hindsight recall and `qmd`: full rule in `lead.md` (the bullet "Audit swarms gather with the scout seat").',))

    def test_lead_and_coordinator_require_a_real_vouch_sign_off_on_audits_and_closeout(self):
        self.need("lead", SIGN_OFF + ("closeout", "vouch.ts"))
        # Test-edit: sign-off is now `vouch verify --json` and its sign_off field (an owner waiver also sets it), so the pinned bullet changed with it.
        self.need("coordinator", ('- Audits and closeouts reach Michael only when `vouch verify --json FILE` reports `"sign_off": true` (a pass at level sign-off, or his own waiver that still matches the file; a lowered level, a pass at level answer and `claim-check` are not sign-off): full procedure in `lead.md` (the bullet "An audit report, and a workstream closeout").',))

    def test_reviewer_knows_how_to_be_a_vouch_reader(self):
        self.need("reviewer", ("vouch", "never the writer", "file-sha256", "FAIL"))

    def test_the_dedupe_pointers_carry_their_rule(self):
        self.need("lead", ('- Follow “Parallel work” in `profile-personal.md`.',))
        self.need("coordinator", ('- Prefer safe parallel work and brief leads to do the same: canonical rule in `profile-personal.md` (its "Parallel work" section).', '- Decisions for Michael are cards, not messages to Main (the "Escalation (native T3)" section of `profile-personal.md`).'))

    def test_loaded_rule_files_cite_no_bare_rule_id(self):
        # Once the tags leave the loaded files, a bare id like S-LEAD-10 points at nothing the reader has. Name the section or quote the bullet instead.
        for name in rulebook.OUTPUTS:
            text = (rulebook.HARNESS / name).read_text(encoding="utf-8")
            self.assertIsNone(rulebook.CITED_ID.search(text), f"{name} cites a bare rule id: {rulebook.CITED_ID.search(text) and rulebook.CITED_ID.search(text).group(0)}")

    def test_owner_required_audits(self):
        self.assertIn("**Model:** `seat-models get scout`", rules("scout"))  # R16
        shared = (SEATS.parent / "canonical/instructions/AGENTS.md").read_text()
        self.assertIn("harness's question tool", shared)  # L22
        self.assertIn("about 120 words", shared)  # L23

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

    def test_the_coordinator_opens_decisions_as_cards_and_keeps_the_way_back(self):
        # S-COORDINATOR-16 (the decision inbox): the Coordinator always starts `decision` (it never reads the switch), a key is unique, a flagged answer is not acted on, only an answer from an allow-listed door (Main, or a client that is not a thread) counts, urgent is one message.
        self.need("coordinator", (
            "Always start `decision`", "<short-name>-<yyyymmdd>-<n>", "already ended",
            "DECISION_INPUT_END", "decision-open", "URGENT:", "REASON MISSING", "NOT A LISTED CHOICE",
            "decision-answer send --run <run id>", "--reason-stdin",
            "decision-answer list --has-key <key>", "--reason-stdin <<'DECISION_NOTE_END'", "Delivered.", "Already delivered.",
            "X exactly `Main`", "a client label that is not a thread", "<browser> on <os>", "T3 Code client",
            "Never act on `t3 workflow signal`", "any other thread title", "is not acted on either", "open a new card (next `n`)",
        ))
        for gone in ("coordinator ask open", "t3 workflow store list", "do not start"):
            self.assertNotIn(gone, rules("coordinator"), "the Coordinator does not read the inbox switch: the workflow sends the off message itself")
        for seat in ("lead", "builder", "scout", "reviewer", "computer"):
            self.assertNotIn("Always start `decision`", rules(seat))

    def test_a_lead_settles_its_own_thread_at_closeout_and_the_coordinator_covers_a_miss(self):
        # The close mark (S-LEAD-16, S-COORDINATOR-17): a lead's T3 thread is the workstream record, unsettled is open and settled is closed. The tool call is the contract: T3's CLI has no settle.
        self.need("lead", (
            "open while it is unsettled, closed once it is settled", '`t3_thread_organize` with `action: "settle"` and no `threadId`',
            "Do not settle while you wait on an answer, a run or a helper", "A later message to the thread reopens it by itself", "settle again when that work is done",
        ))
        self.need("coordinator", (
            '`t3_thread_organize` with `action: "settle"` and the lead\'s `threadId`',
            "Never settle a lead thread that still has an open decision, run, helper or pull request",
        ))
        for seat in ("builder", "scout", "reviewer", "computer"):
            self.assertNotIn("t3_thread_organize", rules(seat), "only a lead and the Coordinator close a workstream")

    def test_a_lead_starts_in_personal_hq_and_gives_its_own_thread_to_its_runs(self):
        # Where the view finds a workstream (S-COORDINATOR-18) and how a run is tied to it (S-LEAD-14): `fleet-view` joins a run to the thread it reports to, so a lead names its own thread, not the Coordinator's.
        self.need("coordinator", ("Start every lead as a top-level thread on the lead seat in the `personal hq` T3 project", "`leads_outside_hq`"))
        self.need("lead", ("pass `notifyThreadId`: your own thread id, never the Coordinator's", "the run is listed under your workstream"))
        self.assertNotIn("or the pinned Coordinator thread's", rules("lead"), "a lead no longer hands its runs to the Coordinator's thread")

    def test_a_lead_forwards_run_owner_gates_to_the_coordinator(self):
        # An owner gate in a lead-started run lands in the lead's thread (ask-owner.ts); the lead forwards it so the Coordinator records the recommendation with gate-park, not a card (S-COORDINATOR-16).
        self.need("lead", ("is waiting on the owner", "t3_thread_send", "t3 workflow questions --json", "gate-park", "never a card", "Michael's answer reaches the gate's run by code", "never signal an owner gate yourself"))
        self.need("coordinator", ("lead forwards owner gates here)",))

    def test_a_lead_clears_its_own_paused_run_without_waiting_for_the_coordinator(self):
        # S1 (open items): the owner is told first, and may resume or cancel its paused run itself (Michael approved this).
        self.need("lead", ("When you are told your run is paused, resume it (`t3 workflow resume <run id>`), cancel it (`t3 workflow cancel <run id>`), or say in one line why neither.", "Do not wait for the Coordinator: a paused run is yours to restart"))

    def test_a_lead_reads_a_decision_answer_with_the_coordinators_who_answered_text_word_for_word(self):
        # The lead's copy is the Coordinator's line 22 from "His answer returns" to "real pick.", unchanged: the who-answered rule is one rule in two seats.
        coordinator = rules("coordinator")
        start = coordinator.index("His answer returns to your thread as")
        end = coordinator.index("never treat the flagged choice as a real pick.", start) + len("never treat the flagged choice as a real pick.")
        self.need("lead", (coordinator[start:end],))

    def test_the_coordinator_puts_the_item_key_in_a_card_it_opens_by_hand(self):
        # S1: a hand-opened card for a paused run or a gate carries `item`, so the watchdog marks the item carded and opens no second card.
        self.need("coordinator", ('put `"item":"<item key>"` in its JSON input', "The watchdog then sees the card, marks the item carded and never opens a second card for it."))


if __name__ == "__main__":
    unittest.main()
