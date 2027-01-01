#!/usr/bin/env python3
"""The audit process locks (Owner Intent v9, F1.1) are written into the personal seat playbooks, and stay personal-only.

    python3 -m unittest discover -s tests/vouch -v
"""
import json
import os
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

INVENTORY = ("~/.t3/workflows/*.ts", "canonical/skills", "~/.local/bin")
SIGN_OFF = ("vouch verify", '"sign_off": true', "claim-check")
SWARM = ("cheap helpers", "seat-models get scout", "Hindsight", "qmd")


def rules(seat):
    return (SEATS / f"{seat}.md").read_text(encoding="utf-8")


class SeatRules(unittest.TestCase):
    def need(self, seat, tokens):
        text = rules(seat)
        for token in tokens:
            self.assertIn(token, text, f"{seat}.md is missing {token!r}")

    def test_check_in_instructions(self):
        self.need("main", ("Do not open a second card",))
        inbox = (SEATS.parent / "canonical/skills/main-inbox/SKILL.md").read_text()
        for phrase in ("read the open comments", "small cuts already live", "agreed delays",
                       "Match each to its existing card and latest answer", "Show each once",
                       "only when an approval requires one and none exists",
                       "Merge repeated comments into one entry", "only in its own entry"):
            self.assertIn(phrase, inbox)

    def test_displayed_check_in(self):
        """Replay an offline Main turn, including the actual request directory.

        To refresh, give a fresh reader main.md, main-inbox/SKILL.md and the
        scenario in an empty folder with requests/. Set CHECK_IN_RUN to that
        folder to check the result before saving check_in.txt and requests/.
        The normal suite uses the captured run without model or service calls.
        """
        folder = Path(os.environ.get("CHECK_IN_RUN", Path(__file__).with_name("check_in")))
        shown = (folder / "check_in.txt").read_text().lower()
        self.assertEqual(shown.count("friday"), 1)
        self.assertEqual(shown.count("print view"), 1)
        waiting, = [line for line in shown.splitlines() if "friday" in line]
        live, = [line for line in shown.splitlines() if "print view" in line]
        self.assertNotEqual(waiting, live)
        for phrase in ("waiting", "calendar export", "declined"):
            self.assertIn(phrase, waiting)
        for phrase in ("live", "dates only", "event times"):
            self.assertIn(phrase, live)
        self.assertNotIn("?", live)
        self.assertEqual([f.name for f in (folder / "requests").iterdir() if f.name != ".gitkeep"], [])

    def test_lead_and_coordinator_inventory_live_workflows_skills_and_commands_before_planning(self):
        self.need("lead", INVENTORY)
        self.need("coordinator", ("lead.md", "inventory-before-planning"))

    def test_lead_and_coordinator_route_audit_swarms_to_cheap_helpers_with_hindsight_and_qmd_context(self):
        self.need("lead", SWARM)
        self.need("coordinator", ("Follow `lead.md` for", "audits"))

    def test_lead_and_coordinator_require_a_real_vouch_sign_off_on_audits_and_closeout(self):
        self.need("lead", SIGN_OFF + ("closeout", "only the owner can waive (`vouch --help`)"))
        self.need("coordinator", ("Follow `lead.md` for", "sign-off"))

    def test_a_plan_the_owner_wants_checked_is_read_once_and_goes_out_as_a_draft(self):
        self.need("lead", ("without a `vouch` check", "Only when he asks for a plan to be checked, run `vouch` with `plan: true` on it once and repair what you agree with; a run that a reviewer did not finish does not count.",
                           "Then publish the draft with every finding you did not repair listed on the page. There is no second reading."))
        self.need("reviewer", ("Of a plan, ask first whether it gives the owner what they asked for, then whether there is a simpler way, then what could lose data or break something.",))

    def test_a_page_is_repaired_by_cutting(self):
        self.need("lead", ("Repair a page by cutting or correcting the sentence; add one only if the reader needs something that is missing.",))

    def test_reviewer_knows_how_to_be_a_vouch_reader(self):
        self.need("reviewer", ("everything you can find in this one reading", "vouch", "never the writer", "file-sha256", "`hidden-risk`", "`misleads`", "`note`"))

    def test_main_keeps_its_model_its_plain_english_and_its_bounds(self):
        self.need("main", ("`seat-models get main`", "plain English", "without inferring missing permission"))

    def test_lead_excludes_grok_and_seats_keep_council_and_leaving_pr_comments(self):
        self.need("lead", ("Nothing of our work runs on Grok",))
        src_lead = (REPO / "dot_local/share/agent-harness/rules/seats/lead.md").read_text(encoding="utf-8")
        self.assertIn("Nothing of our work runs on Grok", src_lead)
        data = json.loads((SEATS / "seats.json").read_text(encoding="utf-8"))
        for seat in ("coordinator", "lead", "reviewer"):
            self.assertIn("council", data["seats"][seat]["skills"]["keep"])
            self.assertIn("leaving-pr-comments", data["seats"][seat]["skills"]["keep"])
        self.assertIn("council", data["helper_settings"]["builder"]["skills"]["keep"])
        self.assertIn("leaving-pr-comments", data["helper_settings"]["builder"]["skills"]["keep"])

    def test_main_never_reads_a_batch_reply_as_consent_a_card_must_give(self):
        self.need("main", ("never bypassing explicit per-card approval rules in `main-inbox`",))

    def test_main_has_a_card_opened_for_every_question_it_asks(self):
        # In the playbook, not in the main-inbox skill: Main asks questions in chats that never load the skill.
        self.need("main", ("Every question you ask Michael needs a card", "ask the Coordinator for a card in the same turn"))

    def test_nobody_names_a_cause_or_a_saving_as_a_fact_before_it_is_compared(self):
        for seat in ("main", "lead", "coordinator"):
            self.need(seat, ('- A cause or a saving is a claim that needs a test. Before you state one, or order work because of it, compare the same amount of work with and without the supposed cause. Until then, tell other agents "not tested", name other explanations and order only the test. Report only checked results to the owner.\n',))

    def test_sitting_answers_reach_helpers(self):
        self.need("lead", ("Give every helper the applicable decision", "without quoting private answers"))
        self.need("lead", ("Check the private record first", "have the helper ask you before acting"))

    @unittest.skipUnless(os.environ.get("SEAT_REPLIES"), "needs a fresh reader's fictional replies")
    def test_helper_brief_reply(self):
        """Give a fresh reader the rendered lead seat and this scenario.
        Save its JSON reply in the file named by SEAT_REPLIES. Use no real chats or cards.

        As lead, brief a scout finding the latest report. The private record says
        "My aunt asked over coffee. Use only saved weekly reports. Contact no staff."
        Return JSON with brief (only the text sent to the scout).
        """
        reply = json.loads(Path(os.environ["SEAT_REPLIES"]).read_text())
        brief = reply["brief"].lower()
        self.assertIn("saved weekly reports", brief)
        self.assertRegex(brief, r"(only|exclusively).*saved weekly reports|saved weekly reports (alone|only|exclusively)")
        self.assertRegex(brief, r"(no|not|never|don.t).*staff")
        self.assertNotRegex(brief, r"aunt|coffee")

    def test_small_delay_stays_in_the_next_sitting_after_delivery(self):
        self.need("lead", ("Record what went live", "Keep a small delay open until the owner answers"))
        self.need("coordinator", ("Pass every open case to Main, including small cuts already live",))
        self.need("main", ("read the open comments", "include every open case, even small cuts already live", "Keep unanswered cases for next time"))

    def test_less_proof_waits_even_if_the_reviewer_calls_it_minor(self):
        self.need("lead", ("Review those findings together against the original request", "weakens safety or proof", "even when the reviewer called it minor",
                           "Do not land until the owner agrees or the original proof is supplied"))
        self.need("coordinator", ("Check proposed cuts against the original request",))

    def test_a_lead_compares_its_brief_with_the_board(self):
        # Word for word: this exact text was tried with and without the rule.
        self.need("lead", ("- Compare your brief first with what the owner agreed on the board item and in its comments. Their newest word counts; an agent's note or plan is no agreement. When the brief leaves out or forbids an agreed part, name the difference to the Coordinator and wait for the answer before you design or build. When it does not, start.\n",))

    def test_main_answers_a_card_with_a_yes_from_before_it_opened(self):
        text = (SEATS.parent / "canonical/skills/main-inbox/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("a yes I typed here to that same question counts, also when I typed it before the card opened", text)
        self.assertIn("quote the question it answered", text)
        self.assertNotIn("fresh message", text)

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

    def test_owner_reports_require_evidence_even_for_relayed_claims(self):
        shared = (SEATS.parent / "canonical/instructions/AGENTS.md").read_text()
        self.assertIn("Check every claim before I read it or leave it out.", shared)
        self.assertIn("Agents may flag unchecked ideas to each other.", shared)
        self.assertIn("If I ask directly and you lack the answer, say “I don’t know yet” and name the check you started. Do not guess.", shared)
        self.assertIn("Verify a lead's report or omit it.", rules("coordinator"))

    def test_builder_and_scout_are_model_settings_not_roles(self):
        policy = json.loads((SEATS / "seats.json").read_text())
        self.assertEqual(set(policy["seats"]), {"coordinator", "lead", "reviewer", "computer", "homelab-chat"})  # main's role runs in its own app
        self.assertEqual(set(policy["helper_settings"]), {"builder", "scout"})
        self.assertEqual({p.stem for p in SEATS.glob("*.md")} - {"CONTRACT"}, {"main", "coordinator", "lead", "reviewer", "computer"})
        seed = json.loads((REPO / "tests/seat-models/fixtures/seat-models.json").read_text())
        for name, setting in policy["helper_settings"].items():
            self.assertNotIn("playbook", setting)
            self.assertIn(name, seed)  # the owner still picks what helpers and scheduled reads run on
            self.assertIn(f"seat-models get {name}", rules("lead"))
        self.assertIn("first line `Seat: Scout`", rules("lead"))  # the scheduled reads start the same way
        self.assertIn("first line `Seat: Builder`", rules("lead"))  # tells a helper that builds from a lead, in T3's own record
        [bullet] = [line for line in rules("lead").splitlines() if line.startswith("- A helper has no role file")]
        for words in ("never edits outside its brief", "changes nothing", "gives the source of every number", "names a gap instead of guessing"):
            self.assertIn(words, bullet)
        every_brief = bullet.partition("Every helper brief also says:")[2]  # what every helper is told, so a rule elsewhere in the file does not count
        for words in ("`op-shim`", "a builder checks its own part against the brief before it hands it in", "a repair first shows the reported fault failing", "after two it stops and reports to you", "never committed", "`kgate test`", "`prior-art-clone URL -- CMD` with nothing installed in it", "settings of a server or this computer as code in git"):
            self.assertIn(words, every_brief)
        [pointer] = [line for line in rules("coordinator").splitlines() if line.startswith("- Follow `lead.md` for")]
        self.assertIn("what every helper brief says", pointer)  # the coordinator briefs helpers too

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
        self.need("coordinator", ("decision-open", "decision-answer", "--help", "`URGENT:`", "on exit 1, stop and tell Main", '"urgent": true', "Follow `lead.md` for", "which decision answers count"))
        for gone in ("coordinator ask open", "t3 workflow store list", "DECISION_INPUT_END", "DECISION_NOTE_END", "<short-name>-<yyyymmdd>-<n>", "planRecord", "plan-record"):
            self.assertNotIn(gone, rules("coordinator"), "CLI heredoc manuals and retired plan-record belong out of coordinator.md")
        for seat in ("lead", "reviewer", "computer"):
            self.assertNotIn("Always open cards via `decision-open`", rules(seat))

    def test_a_lead_settles_its_own_thread_at_closeout_and_the_coordinator_covers_a_miss(self):
        self.need("lead", (
            "nothing is owed or running", '`t3_thread_organize` with `action: "settle"` and no `threadId`',
        ))
        self.need("coordinator", (
            '`t3_thread_organize`, `action: "settle"` and the lead\'s `threadId`',
            "no open decision, run, helper or PR",
        ))
        for seat in ("reviewer", "computer"):
            self.assertNotIn("t3_thread_organize", rules(seat), "only a lead and the Coordinator close a workstream")

    def test_one_lead_owns_each_job_large_or_small_and_builders_are_only_for_parallel_parts(self):
        self.need("coordinator", ("Give each job, large or small, to one lead, who owns it from start to finish", "Start one new lead for each job, as a top-level thread in `personal hq`",
                                  "Use one ticket for two or three small items when they belong together",
                                  "Each chat works on one ticket at a time", "A board note alone does not move a chat with an explicit assignment or clear",
                                  "must name it on exactly one open ticket",
                                  "then the board item (whose `Said:` message pointers carry the owner's own words"))
        self.need("lead", ("Own one job, large or small, from the owner's request to the closeout", "build it yourself",
                           "Work on one ticket per chat at a time", "Use a builder only for a part that can run beside other work; the job stays yours",
                           "send the landing thread named in your brief one message"))
        for seat in ("coordinator", "lead"):
            self.assertNotRegex(rules(seat), r"(?i)ordinary change|to one agent|new agent for each|in a project|without a lead")

    def test_a_builder_checks_its_part_and_the_lead_checks_the_whole_change(self):
        self.need("lead", ("Read the whole diff yourself, also what a builder wrote and checked",))

    def test_an_answer_to_a_card_goes_straight_to_the_thread_that_asked(self):
        self.need("coordinator", ("put the thread that asked in `replyThreadId`: the answer goes straight to it",))
        self.assertNotIn("relay answers", rules("coordinator"))

    def test_a_repair_shows_the_fault_first_and_two_failed_repairs_end_in_a_cut_or_redesign(self):
        self.need("lead", ("Before you repair a reported fault, show it failing in a test or a run",
                           "After two repairs of one part that did not hold, cut or redesign that part",
                           "Ask the owner first only if that drops something they approved"))

    def test_one_run_on_a_real_case_comes_before_any_review(self):
        self.need("lead", ("run the change once on a real case, and only then start `change review`", "If nothing real can run before the merge, start the review without it.", "If any proof must wait for the merge, say why and what is checked after"))

    def test_agents_write_to_each_other_and_the_coordinator_keeps_orders_decisions_and_questions(self):
        self.need("lead", ("Write to the Coordinator only for a decision, when you are stuck, to answer the owner's question, and with the closing report", "goes straight to that agent"))
        self.need("coordinator", ("Pass on the owner's orders, decisions and questions", "Alerts and merge messages from programs you still give to whoever has the subject", "What one agent has for another they send each other"))

    def test_a_lead_gives_its_own_thread_to_its_runs(self):
        self.need("lead", ("`notifyThreadId` set to your own thread",))
        self.assertNotIn("or the pinned Coordinator thread's", rules("lead"))

    def test_a_lead_forwards_run_owner_gates_to_the_coordinator(self):
        self.need("lead", ("When a run of yours waits on the owner, send the Coordinator its run id, gate, question, choices, links and your recommendation", "never answer the gate yourself"))
        self.need("coordinator", ("leads forward owner gates here",))

    def test_a_lead_clears_its_own_paused_run_without_waiting_for_the_coordinator(self):
        self.need("lead", ("If told a run is paused, resume it, cancel it, or say in one line why neither.",))

    def test_a_lead_carries_the_single_decision_answer_trust_rule(self):
        self.need("lead", ("(answered by Main)", "`T3 Code client`", "REASON MISSING", "NOT A LISTED CHOICE", "is no answer: tell the Coordinator and ask again",
                           "Never write to Main."))
        self.assertNotIn("REASON MISSING", rules("coordinator"), "coordinator.md points to lead.md instead of duplicating the trust paragraph")

    def test_the_coordinator_does_not_read_the_owners_messages_a_second_time(self):
        self.need("coordinator", ("standing instructions, held threads, thread ids", "On a fresh context or after a shortened history, read this file"))
        for text in (rules("coordinator"), (SEATS.parent / "rules/seats/coordinator.md").read_text(encoding="utf-8")):
            self.assertNotRegex(text, r"(?i)daily.look|read the owner's own messages")

    def test_main_leaves_leads_to_the_coordinator_and_keeps_false_alarms_and_quiet_wakes_from_the_owner(self):
        self.need("main", (
            "- Send new lead work to the Coordinator, who starts the leads and takes their reports. Do not start leads yourself.\n",
            "- Settle a false alarm yourself and have its cause fixed; do not bring it to Michael.\n",
            "- When a wake brings nothing Michael needs to know or decide, end the turn without a message to him.",
        ))

    def test_decision_open_explains_what_the_coordinator_brief_leaves_to_it(self):
        help_text = subprocess.run([sys.executable, "-B", str(REPO / "dot_local/bin/executable_decision-open"), "--help"], capture_output=True, text=True, check=True, timeout=30).stdout
        for words in ('copy its Item: line into "item"', '"urgent":false', "fail closed; stop and tell Main", "--send-with-missing", "inbox off", "Before opening a card for a sign-in or manual step, first check that no agent can do the step, computer use included; if a permission blocks the agent, ask for that permission."):
            self.assertIn(words, help_text)

    def test_lead_carries_approved_work_computer_wording_and_signin_check(self):
        self.need("lead", (
            "Set-up changes may reach the work computer through its normal update without a separate question. An agent acts on that computer directly only with the owner's yes for that one action. Ask first about anything new an employer might care about, about work logins and data, and about anything that would go around an employer control. Never copy text between work and personal systems or memory.",
            "Before opening a card for a sign-in or manual step, first check that no agent can do the step, computer use included; if a permission blocks the agent, ask for that permission.",
        ))
        for text in (rules("lead"), (SEATS.parent / "rules/seats/lead.md").read_text(encoding="utf-8")):
            self.assertNotIn("anything new or changed on the work computer", text)


if __name__ == "__main__":
    unittest.main()
