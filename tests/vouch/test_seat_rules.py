#!/usr/bin/env python3
"""The audit process locks (Owner Intent v9, F1.1) are written into the personal seat playbooks, and stay personal-only.

    python3 -m unittest discover -s tests/vouch -v
"""
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "support"))
import inproc  # noqa: E402
import rule_tiers  # noqa: E402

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

    def test_planner_and_lead_inventory_live_workflows_skills_and_commands_before_planning(self):
        self.need("planner", ('- Before planning, inventory live workflows, skills and commands (§11) and cite what exists instead of planning from memory. If nothing fits, say so and name the commands you ran: commands in `lead.md` (the bullet "Before planning, take an inventory").',))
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
        self.need("planner", ("vouched",))

    def test_reviewer_knows_how_to_be_a_vouch_reader(self):
        self.need("reviewer", ("vouch", "never the writer", "file-sha256", "FAIL"))

    def test_the_dedupe_pointers_carry_their_rule(self):
        self.need("lead", ('- Prefer safe parallel work (disjoint slices in isolated worktrees, parallel reviewers; serialize overlaps): canonical rule in `profile-personal.md` (its "Parallel work" section).',))
        self.need("coordinator", ('- Prefer safe parallel work and brief leads to do the same: canonical rule in `profile-personal.md` (its "Parallel work" section).', '- Decisions for Michael are cards, not messages to Main (the "Escalation (native T3)" section of `profile-personal.md`).'))

    def test_loaded_rule_files_cite_no_bare_rule_id(self):
        # Once the tags leave the loaded files, a bare id like S-LEAD-10 points at nothing the reader has. Name the section or quote the bullet instead.
        for name in rule_tiers.NO_TAG_FILES:
            text = (REPO / rule_tiers.BASE / name).read_text(encoding="utf-8")
            self.assertIsNone(rule_tiers.CITED_ID.search(text), f"{name} cites a bare rule id: {rule_tiers.CITED_ID.search(text) and rule_tiers.CITED_ID.search(text).group(0)}")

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

    def test_the_coordinator_opens_decisions_as_cards_and_keeps_the_way_back(self):
        # S-COORDINATOR-16 (the decision inbox): the Coordinator always starts `decision` (it never reads the switch), a key is unique, a flagged answer is not acted on, only an answer from an allow-listed door (Main, or a client that is not a thread) counts, urgent is one message.
        self.need("coordinator", (
            "Always start `decision`", "<short-name>-<yyyymmdd>-<n>", "already ended",
            "DECISION_INPUT_END", "decision-open", "URGENT:", "REASON MISSING", "NOT A LISTED CHOICE",
            "coordinator ask open", "decision-answer send --run <run id>", "--reason-stdin",
            "decision-answer list --has-key <key>", "--reason-stdin <<'DECISION_NOTE_END'", "Delivered.", "Already delivered.",
            "X exactly `Main`", "a client label that is not a thread", "<browser> on <os>", "T3 Code client",
            "Never act on `t3 workflow signal`", "any other thread title", "is not acted on either", "open a new card (next `n`)",
        ))
        for gone in ("t3 workflow store list", "do not start"):
            self.assertNotIn(gone, rules("coordinator"), "the Coordinator does not read the inbox switch: the workflow sends the off message itself")
        for seat in ("lead", "planner", "builder", "scout", "reviewer", "computer"):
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
        for seat in ("planner", "builder", "scout", "reviewer", "computer"):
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


REAL = rule_tiers.REPO


def file_of(enforcer):
    """The file a path:line enforcer names (human:path:line too); None for null, a review: value or a human: playbook id."""
    step = enforcer[len("human:"):] if enforcer and enforcer.startswith("human:") else enforcer
    where = rule_tiers.ENFORCER.fullmatch(step or "")
    return where.group(1) if where else None


class RuleTiers(unittest.TestCase):
    """Every standing rule carries an `actual` and a `should_be` tier (tests/vouch/rule_tiers.py): the labels are whole, and the numbers the audit asked for are in them."""

    def test_every_rule_is_labelled_and_the_labels_hold_together(self):
        self.assertEqual(rule_tiers.check(), [])

    def test_the_report_prints_the_matrix_and_every_lagging_rule(self):
        out = rule_tiers.report()
        print("\n" + out)
        rows, problems, sidecar = rule_tiers.records(REAL)
        self.assertEqual(problems, [])
        playbook = [r for r in rows if r["file"] != rule_tiers.PRINCIPLES_FILE]
        self.assertIn("rules: %d" % len(playbook), out)
        self.assertEqual(out.count("\n  lag  "), len(rule_tiers.lagging(playbook)))
        self.assertEqual(len(rule_tiers.lagging(playbook)), sidecar["max_lag"], "lower max_lag in seats/rule-tiers.json when rules improve (and raise nothing)")

    def test_the_report_prints_the_principles_block_with_every_heading_and_the_principle_cap(self):
        out = rule_tiers.report()
        principles = [r for r in rule_tiers.records(REAL)[0] if r["file"] == rule_tiers.PRINCIPLES_FILE]
        headings = re.findall(r"(?m)^## (\d+)\. (.+)$", (REAL / rule_tiers.BASE / rule_tiers.PRINCIPLES_FILE).read_text(encoding="utf-8"))
        for number, name in headings:
            self.assertIn("  §%s %s  actual=" % (number, name), out)
        self.assertIn("  Enforcement (strongest first)  actual=", out)
        lag = len(rule_tiers.lagging(principles))
        self.assertIn("principles: %d   lag: %d   max_principle_lag: %d" % (len(principles), lag, rule_tiers.load(REAL)[1]["max_principle_lag"]), out)
        self.assertIn("Principles: lag %d of cap %d; unchecked: " % (lag, lag), out)
        self.assertEqual(lag, rule_tiers.load(REAL)[1]["max_principle_lag"], "the principles' cap is the lag on the head")

    def test_the_audited_rules_are_seeded_below_their_target(self):
        rows, _, _ = rule_tiers.records(REAL)
        by_audit = {}
        for row in rows:
            if row["audit"]:
                by_audit.setdefault(row["audit"], []).append(row)
        self.assertEqual(sorted(by_audit), ["L22", "L23", "R16"])
        for audit, found in by_audit.items():
            for row in found:
                self.assertEqual((row["actual"], row["should"]), (4, 3), "%s %s" % (audit, row["id"]))
        self.assertEqual(len(by_audit["R16"]), 1, "the scout model line: the swarm rows left the seat table, and the file names the swarm seats now")
        self.assertEqual([r["file"] for r in by_audit["L22"] + by_audit["L23"]], ["canonical/instructions/AGENTS.md"] * 2)

    def test_the_log_gets_one_line_per_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "log/rule-tiers.jsonl"
            env = dict(os.environ, RULE_TIERS_LOG=str(log))
            for _ in range(2):
                done = inproc.run(Path(rule_tiers.__file__), "report", "--log", env=env, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
            lines = [json.loads(line) for line in log.read_text().splitlines()]
            rows, _, sidecar = rule_tiers.records(REAL)
            playbook = [r for r in rows if r["file"] != rule_tiers.PRINCIPLES_FILE]
            principles = [r for r in rows if r["file"] == rule_tiers.PRINCIPLES_FILE]
            self.assertEqual([(l["total"], l["lag"], l["principle_lag"]) for l in lines], [(len(playbook), sidecar["max_lag"], len(rule_tiers.lagging(principles)))] * 2)
            self.assertIn("4>3", lines[0]["matrix"])
            for line in lines:
                self.assertEqual((line["event"], line["tags_in_files"]), ("report", 0))
                playbook = sum(len((REAL / rule_tiers.BASE / f).read_bytes()) for f in rule_tiers.PLAYBOOK_FILES)
                self.assertEqual(line["playbook_bytes"], playbook, "computed from the files, not a fixed number")

    def test_no_rule_file_carries_a_tier_tag(self):
        for name in rule_tiers.NO_TAG_FILES:
            self.assertNotIn("[tier:", (REAL / rule_tiers.BASE / name).read_text(encoding="utf-8"), name)

    def test_the_command_line_check_exits_0_when_whole_and_logs_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "rule-tiers.jsonl"
            env = dict(os.environ, RULE_TIERS_LOG=str(log))
            done = inproc.run(Path(rule_tiers.__file__), "check", env=env, timeout=60)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "rule-tiers: every rule is labelled"), done.stderr)
            line = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"], line["problem_count"]), ("check", "ok", 0, 0), line)
        self.assertEqual(line["problem_groups"], {"tier-tag": 0, "sidecar": 0, "row": 0, "citation": 0})

    def test_a_list_item_takes_its_indented_continuation_lines(self):
        found = rule_tiers.units("seats/x.md", "- first rule\n  carries on here\n- second rule")
        self.assertEqual([(u.kind, u.text) for u in found], [("item", "- first rule\n  carries on here"), ("item", "- second rule")])


class MainInboxSkillRules(unittest.TestCase):
    """The Main inbox rules live in canonical/skills/main-inbox/SKILL.md (personal only, on demand); profile-personal.md keeps one pointer (P-30)."""
    SKILL = "canonical/skills/main-inbox/SKILL.md"
    MOVED = ("P-26", "P-27", "P-28", "P-29", "P-31")

    def test_the_skill_is_a_rule_file_with_no_tags_and_its_frontmatter_is_not_a_rule(self):
        self.assertIn(self.SKILL, rule_tiers.RULE_FILES)
        self.assertIn(self.SKILL, rule_tiers.NO_TAG_FILES)
        text = "---\nname: x\ndescription: y\n---\n\nFirst rule.\n\n- item one\n  more\n"
        units = rule_tiers.units(self.SKILL, text)
        self.assertEqual([(u.kind, u.line) for u in units], [("paragraph", 6), ("item", 8)])

    def test_a_paragraph_with_no_frontmatter_is_still_read_from_line_one(self):
        self.assertEqual([u.line for u in rule_tiers.units(self.SKILL, "Only rule.\n")], [1])

    def test_each_moved_rule_resolves_in_the_skill_and_the_pointer_stays_in_profile_personal(self):
        rows, problems, _ = rule_tiers.records(REAL)
        self.assertEqual(problems, [])
        by_id = {r["id"]: r["file"] for r in rows}
        for rule_id in self.MOVED:
            self.assertEqual(by_id.get(rule_id), self.SKILL, rule_id)
        self.assertEqual(by_id.get("P-30"), "canonical/instructions/profile-personal.md")

    def test_no_rule_text_in_the_skill_carries_a_tier_tag(self):
        self.assertEqual([p for p in rule_tiers.tag_problems(REAL) if self.SKILL in p], [])


class RuleTiersCatchBreaches(unittest.TestCase):
    """The check goes red on each way the labels can rot. Each test edits a copy of the real tree and runs the real checker over it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        base = self.repo / rule_tiers.BASE
        for name in rule_tiers.RULE_FILES + (rule_tiers.SIDECAR, "canonical/instructions/profile-work.md"):
            (base / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REAL / rule_tiers.BASE / name, base / name)
        (self.repo / "dot_claude").mkdir(parents=True, exist_ok=True)
        shutil.copy(REAL / "dot_claude/modify_settings.json.tmpl", self.repo / "dot_claude/modify_settings.json.tmpl")  # cites P-24, so the citation check has a live citer
        for enforcer in {file_of(r["enforcer"]) for r in rule_tiers.records(REAL)[0] if file_of(r["enforcer"])}:  # a review: value or a human: playbook id names no file
            (self.repo / enforcer).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REAL / enforcer, self.repo / enforcer)
        self.base = base
        log = patch.dict(os.environ, {"RULE_TIERS_LOG": str(self.repo / "rule-tiers.jsonl")})
        log.start()
        self.addCleanup(log.stop)

    def edit(self, name, old, new, count=1):
        path = self.base / name
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text, "the fixture edit needs %r in %s" % (old, name))
        path.write_text(text.replace(old, new, count), encoding="utf-8")

    def sidecar(self, change):
        path = self.base / rule_tiers.SIDECAR
        data = json.loads(path.read_text(encoding="utf-8"))
        change(data)
        path.write_text(json.dumps(data, indent=1), encoding="utf-8")

    def set_rule(self, rule_id, **fields):
        def change(data):
            entry = next(e for e in data["rules"] if e["id"] == rule_id)
            entry.update(fields)
        self.sidecar(change)

    def unit_of(self, rule_id):
        entry = next(e for e in json.loads((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"))["rules"] if e["id"] == rule_id)
        for unit in rule_tiers.parse(entry["file"], (self.base / entry["file"]).read_text(encoding="utf-8")):
            if unit.sha == entry["text_sha256"]:
                return entry, unit
        raise AssertionError("no unit holds %s" % rule_id)

    def problems(self):
        return rule_tiers.check(self.repo)

    def assertProblem(self, fragment):
        found = self.problems()
        self.assertTrue(any(fragment in p for p in found), "%r not in %s" % (fragment, found))

    def test_the_copy_starts_whole(self):
        self.assertEqual(self.problems(), [])

    def test_a_new_untagged_rule_in_a_seat_file(self):
        self.edit("seats/builder.md", "- Report exactly what you ran", "- A brand new rule nobody labelled.\n- Report exactly what you ran")
        self.assertProblem("no label")

    def test_a_new_untagged_paragraph_and_an_unlabelled_table_row(self):
        self.edit("canonical/instructions/profile-personal.md", "## Bar table", "A new paragraph of rules.\n\n## Bar table")
        self.edit("canonical/instructions/profile-personal.md", "| `github.com/cartwmic/pi-response-visibility`", "| Spy | Haiku 5.5 xhigh |\n| `github.com/cartwmic/pi-response-visibility`")
        found = self.problems()
        self.assertTrue(any("A new paragraph" in p and "no label" in p for p in found), found)
        self.assertTrue(any("Spy" in p and "no label" in p for p in found), found)

    def test_an_edit_anywhere_in_a_sidecar_rule_orphans_it(self):
        self.edit("canonical/instructions/AGENTS.md", "Voice. Write simply, concisely, and in plain English. Do not mince words.", "Voice. Write simply, concisely, and in plain English. Mince words.")
        found = self.problems()
        self.assertTrue(any("Voice." in p and "no label" in p for p in found), found)
        self.assertTrue(any("orphaned" in p for p in found), found)

    def test_a_new_rule_in_agents_md_needs_a_sidecar_entry(self):
        self.edit("canonical/instructions/AGENTS.md", "## The bar", "A new rule for every harness.\n\n## The bar")
        self.assertProblem("no label")

    def test_a_tier_tag_reappearing_in_a_rule_file_fails(self):
        self.edit("seats/builder.md", "- Report exactly what you ran", "- Report exactly what you ran [tier: actual=4 should=4 id=S-BUILDER-99]")
        self.assertProblem("a [tier: ...] tag in a rule file")
        self.edit("seats/builder.md", " [tier: actual=4 should=4 id=S-BUILDER-99]", "")
        self.edit("canonical/instructions/AGENTS.md", "## The bar", "## The bar [tier: actual=4 should=4 id=A-99]")
        self.assertProblem("a [tier: ...] tag in a rule file")

    def test_a_tier_outside_1_to_5(self):
        self.set_rule("S-SCOUT-04", actual=6)
        self.assertProblem("tiers must be 1-5")
        self.set_rule("S-SCOUT-04", actual="four")
        self.assertProblem("must be an integer 1-5")

    def test_a_target_worse_than_today(self):
        self.set_rule("S-SCOUT-04", should_be=5)
        self.assertProblem("the target (should=5) is worse than today (actual=4)")

    def test_a_tier_1_to_3_without_a_real_enforcer(self):
        self.set_rule("S-SCOUT-04", actual=3, should_be=3)
        self.assertProblem("needs an enforcer")
        self.set_rule("S-SCOUT-04", enforcer="no/such/file.py:3")
        self.assertProblem("no such file")
        self.set_rule("S-SCOUT-04", enforcer="dot_local/bin/executable_pr-body-check.tmpl:99999")
        self.assertProblem("the file has no such line")
        self.set_rule("S-SCOUT-04", enforcer="dot_local/bin/executable_pr-body-check.tmpl:104")
        self.assertEqual(self.problems(), [])

    def test_a_tier_3_enforcer_file_that_is_removed(self):
        (self.repo / "dot_local/share/agent-harness/hooks/bash_rules.py.tmpl").unlink()
        self.assertProblem("no such file")

    def test_a_duplicate_id_and_a_bad_id(self):
        self.set_rule("S-SCOUT-05", id="S-SCOUT-04")
        self.assertProblem("id S-SCOUT-04 is used 2 times")
        self.set_rule("S-SCOUT-06", id="lowercase")
        self.assertProblem("must look like")

    def test_a_stray_or_missing_sidecar_key_fails(self):
        self.set_rule("S-SCOUT-04", colour="red")
        self.assertProblem("unknown key(s) colour")
        self.sidecar(lambda d: next(e for e in d["rules"] if e["id"] == "S-SCOUT-04").pop("should_be"))
        self.assertProblem("missing key(s) should_be")

    def test_the_scout_model_line_losing_its_audit_label(self):
        self.set_rule("S-SCOUT-01", audit_id=None)
        self.assertProblem("needs audit_id=R16")

    def test_the_audited_text_moving_away_from_its_label(self):
        self.edit("canonical/instructions/AGENTS.md", "Replies to me.", "Replies.")
        found = self.problems()
        self.assertTrue(any("audit L23: no unit holds 'about 120 words'" in p for p in found), found)
        self.assertTrue(any("orphaned" in p for p in found), found)

    def test_lag_above_max_lag(self):
        self.set_rule("S-SCOUT-04", should_be=3)
        self.assertProblem("lag is %d, above max_lag %d" % (json.loads((self.base / rule_tiers.SIDECAR).read_text())["max_lag"] + 1, json.loads((self.base / rule_tiers.SIDECAR).read_text())["max_lag"]))

    def test_fault_2_a_renamed_id_still_cited_elsewhere_fails_the_citation_check(self):
        self.set_rule("P-24", id="P-99")
        template = "dot_claude/modify_settings.json.tmpl"
        lines = (self.repo / template).read_text(encoding="utf-8").splitlines()
        citation = next(n for n, text in enumerate(lines, 1) if "P-24" in text)
        self.assertProblem(f"{template}:{citation} cites P-24, which no rule has")

    def test_a_note_for_an_id_nobody_has(self):
        self.sidecar(lambda d: d["notes"].update({"S-GONE-01": "x"}))
        self.assertProblem("a note names S-GONE-01")

    def test_a_sidecar_entry_for_text_that_is_gone(self):
        self.sidecar(lambda d: d["rules"].append({"id": "A-99", "file": "canonical/instructions/AGENTS.md", "kind": "paragraph", "text_sha256": "0" * 64, "actual": 4, "should_be": 4, "enforcer": None, "audit_id": None}))
        self.assertProblem("A-99 is orphaned")

    def test_fault_1_a_deleted_label_fails_the_check(self):
        self.sidecar(lambda d: d.update(rules=[e for e in d["rules"] if e["id"] != "S-SCOUT-04"]))
        self.assertProblem("no label")

    def test_fault_3_an_unconfirmed_rekey_writes_nothing_and_the_check_stays_red(self):
        entry, unit = self.unit_of("S-SCOUT-04")
        self.edit("seats/scout.md", unit.text, "- Always verify timestamps in UTC.")
        before = (self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8")
        code, text = rule_tiers.rekey(self.repo)
        self.assertEqual(code, 1, text)
        self.assertIn("S-SCOUT-04", text, "the proposed pair is shown")
        self.assertEqual((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"), before, "nothing written without --yes or --pair")
        self.assertProblem("orphaned")
        record = json.loads((self.repo / "rule-tiers.jsonl").read_text().splitlines()[-1])
        self.assertEqual((record["event"], record["outcome"], record["exit_code"]), ("rekey", "preview", 1))

    def test_rekey_pair_keeps_the_label_and_the_check_goes_green(self):
        entry, unit = self.unit_of("S-SCOUT-04")
        self.edit("seats/scout.md", unit.text, unit.text + " Check it twice.")
        code, _ = rule_tiers.rekey(self.repo, pair_ids=["S-SCOUT-04"])
        self.assertEqual(code, 0)
        self.assertEqual(self.problems(), [])
        after, _ = self.unit_of("S-SCOUT-04")
        self.assertEqual({k: after[k] for k in ("id", "actual", "should_be", "enforcer", "audit_id")}, {k: entry[k] for k in ("id", "actual", "should_be", "enforcer", "audit_id")})
        self.assertNotEqual(after["text_sha256"], entry["text_sha256"])
        record = json.loads((self.repo / "rule-tiers.jsonl").read_text().splitlines()[-1])
        self.assertEqual((record["outcome"], record["exit_code"], record["requested_ids"]), ("ok", 0, ["S-SCOUT-04"]))
        self.assertEqual([r["id"] for r in record["rekeyed"]], ["S-SCOUT-04"])

    def test_rekey_refuses_an_id_that_is_not_a_pending_pair(self):
        before = (self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8")
        code, _ = rule_tiers.rekey(self.repo, pair_ids=["S-GONE-01"])
        self.assertEqual(code, 2)
        self.assertEqual((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"), before)

    def test_a_bad_command_line_is_logged_as_an_error_with_exit_2(self):
        log = Path(os.environ["RULE_TIERS_LOG"])
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "rekey", "--bogus"]), 2)
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "check-trailer", "origin/main"]), 2)
        rekey, trailer = (json.loads(line) for line in log.read_text().splitlines()[-2:])
        self.assertEqual((rekey["event"], rekey["outcome"], rekey["exit_code"], rekey["mode"]), ("rekey", "error", 2, "usage"))
        self.assertEqual((trailer["event"], trailer["outcome"], trailer["exit_code"]), ("check-trailer", "error", 2))

    def test_a_stray_or_missing_top_level_key_fails(self):
        self.sidecar(lambda d: d.update(colour="red"))
        self.assertProblem("unknown top-level key(s) colour")
        self.sidecar(lambda d: (d.pop("colour"), d.pop("notes")))
        self.assertProblem("missing top-level key(s) notes")

    def test_a_rule_with_a_bad_kind_hash_or_enforcer_type_fails(self):
        self.set_rule("S-SCOUT-04", kind="sentence")
        self.assertProblem("kind must be one of")
        self.set_rule("S-SCOUT-04", kind="paragraph", text_sha256="xyz")
        self.assertProblem("text_sha256 must be 64 lowercase hex digits")
        self.set_rule("S-SCOUT-04", enforcer=5)
        self.assertProblem("enforcer must be null or a string")

    def test_rekey_is_a_noop_when_every_label_is_in_step(self):
        code, _ = rule_tiers.rekey(self.repo)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads((self.repo / "rule-tiers.jsonl").read_text().splitlines()[-1])["outcome"], "noop")

    def test_rekey_names_an_ambiguous_file_and_writes_nothing_even_with_yes(self):
        for rule_id in ("S-SCOUT-03", "S-SCOUT-04"):
            entry, unit = self.unit_of(rule_id)
            self.edit("seats/scout.md", unit.text, unit.text + " Check it.")
        before = (self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8")
        code, text = rule_tiers.rekey(self.repo, yes=True)
        self.assertEqual(code, 1)
        self.assertIn("ambiguous seats/scout.md", text)
        self.assertEqual((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"), before)
        self.assertEqual(json.loads((self.repo / "rule-tiers.jsonl").read_text().splitlines()[-1])["outcome"], "manual-needed")

    def test_rekey_yes_writes_the_one_to_one_pair_and_keeps_the_ambiguous_file_pending(self):
        entry, unit = self.unit_of("S-SCOUT-04")
        self.edit("seats/scout.md", unit.text, unit.text + " Check it twice.")
        for rule_id in ("A-09", "A-10"):
            _, unit = self.unit_of(rule_id)
            self.edit("canonical/instructions/AGENTS.md", unit.text, unit.text + " Edited.")
        code, text = rule_tiers.rekey(self.repo, yes=True)
        self.assertEqual(code, 1, text)
        self.assertIn("still pending", text)
        self.assertNotEqual(self.unit_of("S-SCOUT-04")[0]["text_sha256"], entry["text_sha256"])

    def test_the_command_line_runs_rekey_and_check_trailer_and_refuses_an_unknown_pair(self):
        # main() reads the module's REPO, so the rekey calls are pointed at the temp copy: --yes must never reach the real sidecar.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "rekey", "--yes"]), 0)
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "rekey", "--pair", "S-GONE-01"]), 2)
        # check-trailer only reads git (on the real worktree); no step summary is written from here.
        with contextlib.redirect_stdout(io.StringIO()), patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "check-trailer", "HEAD", "HEAD"]), 0)

    def test_a_max_lag_above_the_real_lag_is_reported_for_lowering(self):
        self.sidecar(lambda d: d.update(max_lag=d["max_lag"] + 1))
        lag = len(rule_tiers.lagging([r for r in rule_tiers.records(self.repo)[0] if r["file"] != rule_tiers.PRINCIPLES_FILE]))
        self.assertIn("lag is below max_lag: lower max_lag in %s to %d" % (rule_tiers.SIDECAR, lag), rule_tiers.report(self.repo))

    def test_two_sidecar_entries_for_the_same_text_fail(self):
        def twin(data):
            original = next(e for e in data["rules"] if e["id"] == "S-SCOUT-04")
            data["rules"].append(dict(original, id="S-SCOUT-99"))
        self.sidecar(twin)
        self.assertProblem("sidecar has two entries for the same text in seats/scout.md (S-SCOUT-04 and S-SCOUT-99)")

    def test_the_log_follows_xdg_state_home_when_no_override_is_set(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")}):
            os.environ.pop("RULE_TIERS_LOG")
            self.assertEqual(rule_tiers.log_path(), self.repo / "state" / "agent-harness" / "rule-tiers.jsonl")

    def test_a_log_write_that_fails_never_changes_the_exit_code(self):
        (self.repo / "blocker").write_text("a file, not a folder", encoding="utf-8")
        with patch.dict(os.environ, {"RULE_TIERS_LOG": str(self.repo / "blocker" / "rule-tiers.jsonl")}):
            code, text = rule_tiers.rekey(self.repo)
        self.assertEqual((code, text.startswith("rekey: every label is in step")), (0, True), text)

    def test_a_sidecar_that_is_not_json_makes_rekey_exit_2(self):
        (self.base / rule_tiers.SIDECAR).write_text("{ not json", encoding="utf-8")
        code, text = rule_tiers.rekey(self.repo, yes=True)
        self.assertEqual(code, 2)
        self.assertTrue(text.startswith("rekey error:"), text)

    def test_a_sidecar_write_that_fails_exits_2_and_says_so(self):
        entry, unit = self.unit_of("S-SCOUT-04")
        self.edit("seats/scout.md", unit.text, unit.text + " Check it three times.")
        before = (self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8")
        with patch.object(rule_tiers, "write_sidecar", side_effect=OSError("disk full")):
            code, text = rule_tiers.rekey(self.repo, yes=True)
        self.assertEqual(code, 2, text)
        self.assertIn("writing seats/rule-tiers.json failed: disk full", text)
        self.assertEqual((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"), before)

    def test_a_file_that_is_not_utf8_is_skipped_by_the_citation_scan(self):
        (self.repo / "blob.txt").write_bytes(b"\xff\xfe not text")
        self.assertEqual(self.problems(), [])

    def test_no_arguments_prints_the_usage_and_exits_2(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rule_tiers.main(["rule_tiers.py"]), 2)
        self.assertIn("GITHUB_STEP_SUMMARY", err.getvalue())

    def test_the_check_command_logs_a_refusal_with_the_count_and_the_strings_of_each_rule_that_fired(self):
        entry, unit = self.unit_of("S-SCOUT-04")
        self.edit("seats/scout.md", unit.text, unit.text + " Check it three times.")  # an orphan and an unlabelled unit: the sidecar group
        (self.repo / "notes.md").write_text("see S-BUILDER-99 for the old rule\n", encoding="utf-8")  # a citation of an id nobody has
        with contextlib.redirect_stdout(io.StringIO()), patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "check"]), 1)
        line = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"]), ("check", "refused", 1), line)
        self.assertEqual(line["problem_groups"]["tier-tag"], 0)
        self.assertGreater(line["problem_groups"]["sidecar"], 0)
        self.assertEqual(line["problem_groups"]["citation"], 1)
        self.assertEqual(line["problem_count"], sum(line["problem_groups"].values()))
        self.assertTrue(any("S-BUILDER-99" in p for p in line["problems"]["citation"]), line["problems"])
        self.assertTrue(any("no label" in p for p in line["problems"]["sidecar"]), line["problems"])

    def test_a_check_that_cannot_read_the_sidecar_exits_2_and_is_logged(self):
        (self.base / rule_tiers.SIDECAR).write_text("{ not json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "check"]), 2)
        line = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"]), ("check", "error", 2), line)
        self.assertTrue(line["error"], line)

    def test_a_bad_check_or_top_level_command_line_is_logged_with_exit_2(self):
        log = Path(os.environ["RULE_TIERS_LOG"])
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "check", "extra"]), 2)
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "bogus"]), 2)
            self.assertEqual(rule_tiers.main(["rule_tiers.py"]), 2)
        check, bogus, none = (json.loads(line) for line in log.read_text().splitlines()[-3:])
        self.assertEqual((check["event"], check["outcome"], check["exit_code"]), ("check", "error", 2), check)
        self.assertEqual((bogus["event"], bogus["outcome"], bogus["exit_code"], bogus["command"]), ("usage", "error", 2, "bogus"), bogus)
        self.assertEqual((none["event"], none["outcome"], none["command"]), ("usage", "error", None), none)
        self.assertIn("unknown or missing subcommand: bogus", err.getvalue())
        self.assertIn("GITHUB_STEP_SUMMARY", err.getvalue())

    def test_a_bare_report_logs_one_full_record_and_prints_the_matrix(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "report"]), 0)
        self.assertIn("actual>should_be:", out.getvalue())
        lines = Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()
        self.assertEqual(len(lines), 1, lines)
        line = json.loads(lines[0])
        rows = rule_tiers.records(self.repo)[0]
        self.assertEqual((line["event"], line["outcome"], line["exit_code"], line["error"]), ("report", "ok", 0, None), line)
        playbook = [r for r in rows if r["file"] != rule_tiers.PRINCIPLES_FILE]
        principles = [r for r in rows if r["file"] == rule_tiers.PRINCIPLES_FILE]
        self.assertEqual((line["total"], line["lag"], line["tags_in_files"]), (len(playbook), len(rule_tiers.lagging(playbook)), 0), line)
        self.assertEqual(line["principle_lag"], len(rule_tiers.lagging(principles)), line)
        self.assertEqual(line["matrix"], rule_tiers.matrix([r for r in rows if r["file"] != rule_tiers.PRINCIPLES_FILE]))
        self.assertEqual(line["playbook_bytes"], sum(len((self.base / f).read_bytes()) for f in rule_tiers.PLAYBOOK_FILES), line)
        self.assertTrue(line["action_id"].startswith("report-") and line["ts"].endswith("Z") and isinstance(line["duration_ms"], int), line)

    def test_a_report_with_a_bad_argument_exits_2_and_is_logged(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "report", "--bogus"]), 2)
        self.assertIn("usage: rule_tiers.py report [--log]", err.getvalue())
        line = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"]), ("report", "error", 2), line)
        self.assertEqual(line["arguments"], ["--bogus"], line)
        self.assertTrue(line["error"], line)

    def test_a_report_that_cannot_read_the_sidecar_exits_2_and_is_logged(self):
        (self.base / rule_tiers.SIDECAR).write_text("{ not json", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err, patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "report"]), 2)
        self.assertTrue(err.getvalue().startswith("report error:"), err.getvalue())
        line = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"]), ("report", "error", 2), line)
        self.assertTrue(line["error"], line)
        self.assertEqual((line["total"], line["playbook_bytes"]), (None, None), line)

    def test_a_report_that_cannot_read_a_playbook_exits_2_and_is_logged(self):
        (self.base / "canonical/instructions/profile-work.md").unlink()  # the tag count reads every rule file, this one included
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), patch.object(rule_tiers, "REPO", self.repo):
            self.assertEqual(rule_tiers.main(["rule_tiers.py", "report"]), 2)
        line = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((line["event"], line["outcome"], line["exit_code"]), ("report", "error", 2), line)
        self.assertIn("profile-work.md", line["error"])


    # ---- principles: design-principles.md, one unit per `## ` section (DP-01..DP-16, DP-ENF) ----

    PRINCIPLES = rule_tiers.PRINCIPLES_FILE

    def principle_text(self):
        return (self.base / self.PRINCIPLES).read_text(encoding="utf-8")

    def write_principles(self, text):
        (self.base / self.PRINCIPLES).write_text(text, encoding="utf-8")

    def test_fault_p1_an_edited_principle_section_orphans_its_label(self):
        self.edit(self.PRINCIPLES, "Build small tools that each do one job and can be combined.", "Build small tools that each do two jobs and can be combined.")
        self.assertProblem("sidecar rule DP-01 is orphaned")

    def test_fault_p2_an_appended_untagged_section_17_fails(self):
        self.write_principles(self.principle_text() + "\n## 17. A new principle\nSomething new, with no label.\n")
        self.assertProblem("no label")
        self.assertTrue(any("A new principle" in p and "no label" in p for p in self.problems()), self.problems())

    def test_fault_p3_a_tier_1_to_3_principle_naming_a_missing_line_fails(self):
        self.set_rule("DP-01", actual=3, should_be=3, enforcer="dot_local/share/agent-harness/seats/builder.md:999999")
        self.assertProblem("enforcer dot_local/share/agent-harness/seats/builder.md:999999: the file has no such line")

    def test_fault_p4_a_tier_2_principle_with_a_review_owning_check_fails(self):
        self.set_rule("DP-02", actual=2, should_be=2, enforcer="review:change-record principles row 2 (merge-gate.ts)")
        self.assertProblem("needs an enforcer path:line")

    def test_fault_p5_principle_lag_over_its_own_cap_fails_and_a_playbook_drop_does_not_hide_it(self):
        self.set_rule("DP-01", should_be=2)  # one more principle lagging: 8 against a cap of 7
        self.set_rule("S-SCOUT-01", should_be=4)  # a playbook rule's lag falls by one
        found = self.problems()
        self.assertTrue(any("principle lag is 8, above max_principle_lag 7" in p for p in found), found)
        self.assertFalse(any("lag is" in p and "above max_lag" in p for p in found), found)

    def test_fault_p6_a_review_value_naming_the_wrong_row_fails(self):
        self.set_rule("DP-03", enforcer="review:change-record principles row 4 (merge-gate.ts)")
        self.assertProblem("is null or review:change-record principles row 3 (merge-gate.ts)")

    def test_a_review_value_naming_its_own_row_passes(self):
        self.set_rule("DP-03", enforcer="review:change-record principles row 3 (merge-gate.ts)")
        self.assertEqual(self.problems(), [])

    def test_a_tier_4_value_that_is_neither_review_nor_null_fails(self):
        self.set_rule("DP-04", enforcer="dot_local/share/agent-harness/seats/builder.md:3")
        self.assertProblem("a tier 4 principle's enforcer is null or review:change-record principles row 4")

    def test_a_review_value_on_the_enforcement_section_fails(self):
        self.set_rule("DP-ENF", enforcer="review:change-record principles row 1 (merge-gate.ts)")
        self.assertProblem("the Enforcement section has no row")

    def test_a_tier_5_principle_with_a_principle_id_as_its_human_step_fails(self):
        self.set_rule("DP-04", actual=5, should_be=5, enforcer="human:DP-03")
        self.assertProblem("names a playbook rule id or a path:line (got 'DP-03')")

    def test_a_tier_5_principle_with_a_missing_human_line_fails(self):
        self.set_rule("DP-04", actual=5, should_be=5, enforcer="human:dot_local/share/agent-harness/seats/builder.md:999999")
        self.assertProblem("enforcer human:dot_local/share/agent-harness/seats/builder.md:999999: the file has no such line")

    def test_a_tier_5_principle_with_a_non_human_value_fails(self):
        self.set_rule("DP-04", actual=5, should_be=5, enforcer="dot_local/share/agent-harness/seats/builder.md:3")
        self.assertProblem("a tier 5 principle's enforcer is null or human:<step>")

    def test_a_tier_5_principle_with_a_valid_path_line_or_playbook_id_passes(self):
        self.set_rule("DP-04", actual=5, should_be=5, enforcer="human:dot_local/share/agent-harness/seats/builder.md:3")
        self.assertEqual(self.problems(), [])
        self.set_rule("DP-04", actual=5, should_be=5, enforcer="human:S-SCOUT-01")
        self.assertEqual(self.problems(), [])

    def test_a_max_principle_lag_that_is_bool_negative_or_a_string_is_a_schema_problem_not_an_exception(self):
        for bad in (True, -1, "3"):
            self.sidecar(lambda d, bad=bad: d.update(max_principle_lag=bad))
            found = self.problems()
            self.assertTrue(any("max_principle_lag must be a whole number 0 or more (got %r)" % bad in p for p in found), (bad, found))

    def test_a_principle_with_no_note_a_blank_note_or_a_rejustify_note_fails(self):
        for note in (None, "  ", "REJUSTIFY: a reason from before the rekey"):
            def change(d, note=note):
                if note is None:
                    d["notes"].pop("DP-05")
                else:
                    d["notes"]["DP-05"] = note
            self.sidecar(change)
            self.assertProblem("no reason in notes for DP-05")
            self.sidecar(lambda d: d["notes"].__setitem__("DP-05", "A reason, one line."))

    def test_a_principle_rekey_with_no_note_writes_no_reason_and_the_check_stays_red(self):
        self.edit(self.PRINCIPLES, "Give each meaningful value its own type", "Give each meaningful value its own type, always")
        self.sidecar(lambda d: d["notes"].pop("DP-03"))
        self.assertEqual(rule_tiers.rekey(self.repo, yes=True)[0], 0)
        notes = json.loads((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"))["notes"]
        self.assertEqual(notes["DP-03"], "REJUSTIFY: (no reason)")
        self.assertProblem("no reason in notes for DP-03")

    def test_a_principle_rekey_with_a_note_already_rejustify_keeps_exactly_one_prefix(self):
        self.edit(self.PRINCIPLES, "Give each meaningful value its own type", "Give each meaningful value its own type, always")
        self.sidecar(lambda d: d["notes"].__setitem__("DP-03", "REJUSTIFY: old reason"))
        self.assertEqual(rule_tiers.rekey(self.repo, yes=True)[0], 0)
        notes = json.loads((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"))["notes"]
        self.assertEqual(notes["DP-03"], "REJUSTIFY: old reason")

    def test_a_principle_rekey_writes_a_rejustify_note_carrying_the_old_reason(self):
        self.edit(self.PRINCIPLES, "Give each meaningful value its own type", "Give each meaningful value its own type, always")
        old = json.loads((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"))["notes"]["DP-03"]
        self.assertEqual(rule_tiers.rekey(self.repo, yes=True)[0], 0)
        notes = json.loads((self.base / rule_tiers.SIDECAR).read_text(encoding="utf-8"))["notes"]
        self.assertEqual(notes["DP-03"], "REJUSTIFY: " + old)
        self.assertProblem("no reason in notes for DP-03")

    def test_the_principles_are_parsed_as_sections_and_the_playbook_files_are_not(self):
        found, _ = rule_tiers.load(self.repo)
        self.assertTrue(all(u.kind == "section" for u in found[self.PRINCIPLES]))
        self.assertTrue(all(u.kind != "section" for n in rule_tiers.PLAYBOOK_FILES for u in found[n]))

    def test_the_principle_units_are_sections_and_the_intro_is_not_a_unit(self):
        text = "Intro line that is not a rule.\n\n## 1. First\nBody.\n\n## 2. Second\nMore.\n"
        units = rule_tiers.section_units(self.PRINCIPLES, text)
        self.assertEqual([u.text for u in units], ["## 1. First\nBody.", "## 2. Second\nMore."])
        self.assertEqual([u.line for u in units], [3, 6])


class TrailerCheck(unittest.TestCase):
    """`check-trailer` on throwaway git repos (the only file is the sidecar): a re-key says why, a delete-then-re-add cannot hide one, and the
    post-migration window counts what landed on the base without ever counting pre-migration history."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.sidecar = self.dir / rule_tiers.BASE / rule_tiers.SIDECAR
        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "builder", "GIT_AUTHOR_EMAIL": "builder@example.invalid",
               "GIT_COMMITTER_NAME": "builder", "GIT_COMMITTER_EMAIL": "builder@example.invalid",
               "RULE_TIERS_LOG": str(self.dir / "rule-tiers.jsonl"), "GITHUB_STEP_SUMMARY": str(self.dir / "summary.md")}
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            os.environ.pop(var, None)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.dir, check=True, capture_output=True, text=True).stdout

    def commit(self, rules, message):
        self.sidecar.parent.mkdir(parents=True, exist_ok=True)
        self.sidecar.write_text(json.dumps({"rules": rules}), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def check(self, base, head):
        return rule_tiers.check_trailer(base, head, cwd=self.dir)

    def test_fault_6a_a_rekey_with_no_trailer_is_refused_and_logged(self):
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Label the builder rule")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2")], "Reword the builder rule")
        code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"]), (1, "refused"), text)
        self.assertEqual((record["rekeyed_ids"], record["missing_commits"]), (["S-BUILDER-01"], [head]))
        logged = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((logged["event"], logged["outcome"], logged["exit_code"]), ("check-trailer", "refused", 1))

    def test_a_rekey_with_a_trailer_passes_and_the_summary_gets_the_record(self):
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Label the builder rule")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2")], "Reword the builder rule\n\nRekey: auto")
        code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"], record["rekeyed_ids"], record["missing_commits"]), (0, "ok", ["S-BUILDER-01"], []), text)
        self.assertIn("```json", Path(os.environ["GITHUB_STEP_SUMMARY"]).read_text(encoding="utf-8"))

    def test_fault_6b_a_delete_then_readd_split_is_refused_by_the_net_check(self):
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Label the builder rule")
        self.commit([], "Delete the builder label")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2")], "Re-add the builder label with new text")
        code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"]), (1, "refused"), text)
        self.assertEqual((record["rekeyed_ids"], record["net_rekeyed_ids"]), ([], ["S-BUILDER-01"]), text)

    def test_fault_6c_a_split_is_refused_even_when_another_commit_in_the_range_carries_a_rekey(self):
        # B is deleted and re-added with new text, unmarked; A is re-keyed properly in between. A's marker must not cover B's split.
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "a1"), rule("S-BUILDER-02", "seats/builder.md", "b1")], "Label two builder rules")
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "a2"), rule("S-BUILDER-02", "seats/builder.md", "b1")], "Reword A\n\nRekey: auto")
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "a2")], "Delete the B label")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "a2"), rule("S-BUILDER-02", "seats/builder.md", "b2")], "Re-add the B label with new text")
        code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"]), (1, "refused"), text)
        # A is re-keyed properly (its own commit says so); B is the split. Only B is refused.
        self.assertEqual((record["rekeyed_ids"], record["net_rekeyed_ids"]), (["S-BUILDER-01"], ["S-BUILDER-01", "S-BUILDER-02"]), text)
        self.assertIn("refused: S-BUILDER-02 re-keyed", text)
        self.assertNotIn("refused: S-BUILDER-01", text)

    def test_a_split_passes_when_the_commit_that_re_adds_the_label_says_why(self):
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "a1"), rule("S-BUILDER-02", "seats/builder.md", "b1")], "Label two builder rules")
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "a1")], "Delete the B label")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "a1"), rule("S-BUILDER-02", "seats/builder.md", "b2")],
                           "Re-add the B label with new text\n\nRekey: manual")
        code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"], record["net_rekeyed_ids"]), (0, "ok", ["S-BUILDER-02"]), text)

    def test_fault_7a_pre_migration_history_never_counts_toward_the_window(self):
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1")], "Pre-migration: label an AGENTS rule")
        reword = self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h2")], "Pre-migration: reword it with no trailer")
        migration = self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h2"), rule("S-BUILDER-01", "seats/builder.md", "h1")],
                                "Migrate the seat labels into the sidecar")
        code, text, record = self.check(reword, migration)
        self.assertEqual(code, 0, text)
        self.assertEqual((record["window_commits"], record["window_manual"], record["window_unmarked"], record["threshold_reached"]), (0, 0, 0, False), text)

    def test_fault_7b_post_migration_unmarked_rekeys_are_counted_manual_and_trip_the_threshold(self):
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1")], "Pre-migration")
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1"), rule("S-BUILDER-01", "seats/builder.md", "h1")], "Migrate the seat labels")
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1"), rule("S-BUILDER-01", "seats/builder.md", "h2")], "Squash-like rekey, trailer dropped")
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1"), rule("S-BUILDER-01", "seats/builder.md", "h3")], "Rekey: auto\nRekey ok")
        self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1"), rule("S-BUILDER-01", "seats/builder.md", "h4")], "Squash-like rekey, trailer dropped")
        head = self.commit([rule("A-01", "canonical/instructions/AGENTS.md", "h1"), rule("S-BUILDER-01", "seats/builder.md", "h5")], "Squash-like rekey, trailer dropped")
        code, text, record = self.check(head, head)
        self.assertEqual(code, 0, text)
        self.assertEqual((record["window_commits"], record["window_manual"], record["window_auto"], record["window_unmarked"]), (4, 3, 1, 3), text)
        self.assertTrue(record["threshold_reached"])
        self.assertIn("WARNING: course-change threshold reached", text)

    def test_a_single_post_migration_dropped_trailer_is_never_zero(self):
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Migrate the seat labels")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2")], "Squash-like rekey, trailer dropped")
        code, text, record = self.check(head, head)
        self.assertEqual((record["window_commits"], record["window_manual"], record["window_unmarked"], record["threshold_reached"]), (1, 1, 1, False), text)

    def test_a_commit_that_only_adds_a_label_is_not_a_rekey_and_rekey_manual_counts_manual(self):
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Migrate the seat labels")
        self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1"), rule("S-LEAD-01", "seats/lead.md", "h1")], "Add a label only")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2"), rule("S-LEAD-01", "seats/lead.md", "h1")], "Reword\n\nRekey: manual")
        code, text, record = self.check(head, head)
        self.assertEqual(code, 0, text)
        self.assertEqual((record["window_commits"], record["window_manual"], record["window_auto"], record["window_unmarked"]), (2, 1, 0, 0), text)

    def test_a_ref_that_does_not_exist_exits_2_and_is_logged(self):
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Label the builder rule")
        code, text, record = self.check("no-such-ref", head)
        self.assertEqual((code, record["outcome"], record["exit_code"]), (2, "error", 2), text)
        logged = json.loads(Path(os.environ["RULE_TIERS_LOG"]).read_text().splitlines()[-1])
        self.assertEqual((logged["event"], logged["outcome"]), ("check-trailer", "error"))

    def test_a_summary_that_cannot_be_written_never_changes_the_verdict(self):
        base = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h1")], "Label the builder rule")
        head = self.commit([rule("S-BUILDER-01", "seats/builder.md", "h2")], "Reword the builder rule\n\nRekey: auto")
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(self.dir)}):  # a folder: the open fails
            code, text, record = self.check(base, head)
        self.assertEqual((code, record["outcome"]), (0, "ok"), text)


def rule(rule_id, file, sha):
    return {"id": rule_id, "file": file, "text_sha256": sha}


if __name__ == "__main__":
    unittest.main()
