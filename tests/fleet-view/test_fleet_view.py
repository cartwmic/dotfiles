"""fleet-view (dot_local/bin/executable_fleet-view): the owner's check-in, and the counts of --gate-measures.

The journeys run the real script against a private SQLite database, state folder and clock, with stand-ins for `gh` and, except in one test,
for open-items. The rules of the text are tested on records in memory.

Run directly: python3 tests/fleet-view/test_fleet_view.py
"""
import json
import os
import re
import runpy
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlite_fixture import add_message, add_thread, add_workflow, make_db

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests/support"))
import inproc  # noqa: E402

SCRIPT = ROOT / "dot_local/bin/executable_fleet-view"
fleet_view = SimpleNamespace(**runpy.run_path(str(SCRIPT)))
fs = fleet_view.fs
REAL_OPEN_ITEMS = ROOT / "dot_local/bin/executable_open-items"
NOW = "2026-12-08T20:00:00Z"
THEN = fs.parse_time(NOW)
COORDINATOR = "mcp:coordinator"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64

# A stand-in command: it notes its arguments, then prints the files of the first case that fits them.
STAND_IN = """#!/bin/sh
echo "$*" >> "$FAKES/%(name)s.calls"
case " $* " in %(cases)s esac
cat "$FAKES/%(name)s.$mode.out"
cat "$FAKES/%(name)s.$mode.err" >&2
exit "$(cat "$FAKES/%(name)s.$mode.exit")"
"""
FAKE_OPEN_ITEMS = STAND_IN % {"name": "open-items", "cases": '*" --match "*) mode=match; cat > /dev/null;; *" --measures "*) mode=measures;; *) mode=json;;'}
FAKE_GH = STAND_IN % {"name": "gh", "cases": '*" --merged "*) mode=merged;; *) mode=opened;;'}

ZERO_MEASURES = json.dumps({"primary": {"missed": [], "missed_count": 0, "max_age_h": 0, "no_row": 0, "table_missing": False, "status_unknown": 0},
                            "duplicates": 0, "unmapped": {"log_rows": 0, "open_gates_without_row": 0}})


def hours_ago(hours):
    return fs.utc_stamp(THEN - timedelta(hours=hours))


def gate_entry(run_id, name, title, mover="owner", asked="2026-12-08T18:00:00Z", links=(), recommendation=None, folded=()):
    """One open-items --json entry in its real shape: links at the top level, no data field."""
    return {"key": "%s:%s" % (run_id, name), "kind": "gate", "mover": mover, "pageBacked": False, "item": "%s:%s" % (run_id, name),
            "question": title, "choices": [], "links": [{"label": "L", "url": u} for u in links], "recommendation": recommendation,
            "also_recommended": [], "folded_cards": list(folded), "runId": run_id, "name": name, "askedAt": asked, "thread": None,
            "complete": True}


def card_entry(run_id, title, item=None, links=(), recommendation=None, asked="2026-12-08T18:00:00Z"):
    return {"key": "%s:card" % run_id, "kind": "card", "mover": "card", "pageBacked": False, "item": item, "question": title,
            "choices": [{"value": "yes"}, {"value": "no", "requireReason": True}], "links": [{"label": "L", "url": u} for u in links],
            "recommendation": recommendation, "also_recommended": [], "folded_cards": [], "runId": run_id, "name": "decision", "askedAt": asked,
            "thread": None, "complete": True}


def request_entry(run_id, lines, recommendation=None, **over):
    request = {"lines": lines, "exclusions": ["No new pipes."], "examples": ["The beds are wet at seven."]}
    title = "land-intent-%s: Approve this intent? %s" % (SHA_C, json.dumps(request))
    return dict(card_entry(run_id, title, recommendation=recommendation), **over)


def item(kind, key, run_id, first_seen, **over):
    """An open-items.json item in the v1 shape; `over` sets any field."""
    row = {"kind": kind, "key": key, "runId": run_id, "workflow": None, "detail": "", "firstSeen": first_seen, "lastStep": "seen",
           "lastStepAt": first_seen, "toldPauseCount": 0, "owner": "coordinator", "carded": False}
    row.update(over)
    return row


def keyed(*rows):
    return {row["key"]: row for row in rows}


def merged_pr(number, title="fix(pump): a title", body="", hours=2):
    return {"number": number, "title": title, "repository": {"name": "garden", "nameWithOwner": "someone/garden"}, "body": body, "closedAt": hours_ago(hours)}


def open_pr(number, title="fix(pump): a title", intent=None, draft=True, hours=2):
    return {"number": number, "title": title, "repository": {"name": "garden", "nameWithOwner": "someone/garden"},
            "body": "Words.\n\nIntent: %s\n" % intent if intent else "Words.", "isDraft": draft, "updatedAt": hours_ago(hours)}


def lead(tid, *, hours=1, **over):
    return {"threadId": tid, "title": "Lead " + tid, "link": "", "updatedAt": hours_ago(hours), "status": "completed", "workspaceRoot": "", **over}


def lost_question(run_id, **asked):
    """A question of the last day that could not reach the owner, as fleet_sources reads it."""
    return {"runId": run_id, "title": "decision hose", "status": "completed", "key": "hose", "outcome": "off-undelivered", "choice": "", "endedAt": hours_ago(3),
            "asked": {"key": "hose", **asked}}


def data(**over):
    """What gather() returns, with nothing in it."""
    db = {"threads": [], "closed_leads": [], "active_runs": [], "decisions_ended": [], "last_messages": {}, **over.pop("db", {})}
    return {"db": db, "entries": [], "merged": [], "opened": [], "refused": [], "alerts": [], "notes": [], "paused_since": {},
            "errors": {}, **over}


def view_of(**over):
    return fleet_view.gather_view(data(**over), THEN)


class Text(unittest.TestCase):
    """The rules of the text, on records in memory."""

    def test_deadlines_break_ties_only_within_each_priority(self):
        needs = [dict(n=n, urgent=n in (2, 4, 5, 6)) for n in range(1, 8)]
        ordered = fleet_view.ordered_questions(needs, {2: THEN, 5: THEN, 3: THEN - timedelta(days=1)})
        self.assertEqual([q["n"] for q in ordered], [2, 5, 4, 6, 3, 1, 7])

    def test_saved_correction_and_grouped_deadline(self):
        body = "**Release?**\n\nHold.\n- **Advice:** Wait\n[Full record](https://example.org)"
        card = dict(card_entry("c", "Old?"), readerText=body, urgent=True, story={"today":"Due Friday"})
        gate = gate_entry("g", "approve-plan", "Plan?", folded=[card, card_entry("old", "Earlier?")])
        gate["choices"] = [dict(value="approve"), dict(value="revise", requireReason=True), dict(value="stop")]
        grouped = fleet_view.need_of(gate, {"c": body})
        grouped["n"] = 9
        shown = "\n".join(fleet_view.need_lines(grouped, THEN))
        for text in ["Plan?", "Earlier?", "- approve", "- revise (needs a reason)", "- stop"]:
            self.assertIn(text, shown)
        answer = "\n".join(fleet_view.answer_lines(grouped, {"utc": gate["askedAt"]}))
        self.assertIn("--run 'g' --wait 'approve-plan'", answer)
        self.assertNotIn("Yes →", answer)
        self.assertEqual(grouped["today"], "Due Friday")
        self.assertTrue(grouped["urgent"])
        updated = body.replace("Hold.", "Waiting.")
        self.assertEqual(fleet_view.need_of(card, {"c": updated})["readerText"], updated)

    def test_chat_and_undelivered_preserve_correction_and_missing(self):
        with_record = "**Release?**\n\n[Full record](https://example.org/view/r1)"
        item = dict(runId="q", key="k", title="Card", endedAt=None,
                    asked=dict(readerText=with_record, correction=True, original="Wait", missing="Cost"))
        need = fleet_view.need_of(fleet_view.undelivered_row(item))
        self.assertTrue(need["urgent"])
        for visible in [fleet_view.chat_decision_item(item), need["readerText"]]:
            self.assertIn("Correction (previous wording is in the Full record).", visible)
            self.assertNotIn("Correction. Original: Wait", visible)
            self.assertIn("Missing: Cost", visible)
        no_orig = dict(runId="q2", key="k2", title="Card", endedAt=None,
                       asked=dict(readerText=with_record, correction=True))
        self.assertIn("Correction (original not given).", fleet_view.chat_decision_item(no_orig))
        no_link = dict(runId="q3", key="k3", title="Card", endedAt=None,
                       asked=dict(readerText="**Release?**", correction=True, original="Wait"))
        self.assertIn("Correction. Original: Wait", fleet_view.chat_decision_item(no_link))

    def test_need_of_extracts_bold_question_from_background_first_card(self):
        body = "This check makes sure nothing you asked for is forgotten.\n\n**Switch the check to once a day?**\n\n- **Yes:** Once a day.\n- **No:** Keep hourly.\n- **Advice:** Yes."
        row = dict(kind="card", runId="r1", card_key="check-1", question=body, readerText=body, recommendation="Yes.", choices=[])
        self.assertEqual(fleet_view.need_of(row)["text"], "Switch the check to once a day?")

    def test_order_needs_sorts_two_different_urgent_deadlines_earliest_first(self):
        needs = [dict(n=n, urgent=n in (2, 4, 5)) for n in range(1, 6)]
        ordered = fleet_view.ordered_questions(
            needs,
            {2: THEN + timedelta(hours=2), 5: THEN + timedelta(hours=1), 3: THEN - timedelta(hours=1)},
        )
        self.assertEqual([q["n"] for q in ordered], [5, 2, 4, 3, 1])

    def test_saved_question_keeps_urgency_answers_and_chat_text(self):
        body = "**Release?**\n\nWaiting for permission.\n\n- **Yes:** Release"
        row = dict(card_entry("new", body), readerText=body, urgent=True,
                   choices=[dict(value="approve", description="Release"), dict(value="other", requireReason=True)])
        need = fleet_view.need_of(row)
        need["n"] = 12
        old = fleet_view.need_of(card_entry("old", "Older?", asked="2020-01-01T00:00:00Z"))
        self.assertIs(fleet_view.order_needs([old, need])[0], need)
        self.assertIn("urgent", fleet_view.need_lines(need, THEN)[0].lower())
        answer = "\n".join(fleet_view.answer_lines(need, {"utc": row["askedAt"]}))
        self.assertIn("Yes → approve", answer)
        self.assertIn("other (needs a reason)", answer)
        self.assertIn(body, fleet_view.chat_decision_item({"asked": row}))

    def test_every_line_break_survives_markdown(self):
        self.assertEqual(fleet_view.markdown(["**A: 1**", "- one", "", "**B: 0**"]), "**A: 1**  \n- one\n\n**B: 0**\n")

    def test_quiet_threads_are_not_evidence_of_stuck_work(self):
        messages = {"a": "Paused.", "b": "Paused.", "install": "Alarm set for six.", "builder": "Finished."}
        view = view_of(db={"threads": [lead(t, hours=25) for t in messages], "last_messages": messages})
        self.assertEqual(view["groups"]["Working"], [])
        self.assertEqual(len(view["groups"]["Idle or interrupted"]), 4)

    def test_a_question_nobody_is_named_for_or_that_could_not_reach_you_needs_you(self):
        lost = lost_question("r-lost", decision="Buy a new hose? The old one leaks.", recommendation="Yes: it is cheap.", choices=["yes", "no"])
        ended = [lost, {**lost, "runId": "r-chat", "outcome": "off"}, {**lost, "runId": "r-ok", "outcome": "answered"}]
        view = view_of(entries=[gate_entry("r-g", "ask", "Which hose?", mover="unknown")], db={"decisions_ended": ended})
        self.assertEqual([(need["runId"], need["text"], need["rec"]) for need in view["needs"]],
                         [("r-lost", "Buy a new hose?", "Yes: it is cheap."), ("r-g", "Which hose?", "")])
        self.assertEqual(len(view["groups"]["Questions sent in chat"]), 1)
        self.assertEqual(len(view["groups"]["Decisions closed"]), 1)

    def test_the_answer_to_a_question_that_could_not_reach_you_goes_to_the_thread_that_asked(self):
        for thread, words in (("mcp:asker", "Send the answer with t3_thread_send to mcp:asker."), (None, "to the Coordinator, who finds out who asked.")):
            with self.subTest(thread=thread):
                need, = view_of(db={"decisions_ended": [lost_question("r", decision="Buy a new hose?", choices=["yes"], replyThreadId=thread)]})["needs"]
                text = "\n".join(fleet_view.answer_lines(need, {"utc": NOW}))
                self.assertIn(words, text)
                self.assertNotIn("decision-answer", text)
        need, = view_of(db={"decisions_ended": [lost_question("r")]})["needs"]  # nothing of the question reads
        self.assertEqual((need["question"], need["rec"], need["choices"]), ("decision hose", "", []))

    def test_a_paused_job_that_already_asks_you_is_not_shown_twice(self):
        paused = [{"runId": "r-p", "workflow": "change", "title": "change pump", "status": "paused", "startedAt": hours_ago(20)}]
        for name, entry in (("its gate", gate_entry("r-p", "ask", "Go on?")), ("a card about it", card_entry("r-c", "k: Go on?", "r-p:x"))):
            with self.subTest(name=name):
                view = view_of(entries=[entry], db={"active_runs": paused}, paused_since=keyed(item("paused-run", "r-p:x", "r-p", hours_ago(20))))
                self.assertEqual((len(view["needs"]), view["groups"]["Questions for agents and paused jobs"]), (1, []))

    def test_what_needs_you_shows_its_own_words_or_only_its_kind(self):
        def shown(entry):
            need = fleet_view.need_of(entry)
            return need["kind"], need["text"], need["rec"], fleet_view.showable(need)

        advice = "Yes: the tank is full. It holds a week."
        self.assertEqual(shown(card_entry("r", "pump-key: Start the pump? It is dry. Recommendation: " + advice, recommendation=advice)),
                         ("question", "Start the pump?", "Yes: the tank is full.", True))
        self.assertEqual(shown(card_entry("r", "pump-key: Start the pump?")), ("question", "Start the pump?", "", False))
        self.assertEqual(shown(request_entry("r", ["1. The beds are watered at seven. Every day."], "Yes: it is cheap.")),
                         ("request", "The beds are watered at seven.", "Yes: it is cheap.", True))
        self.assertEqual(shown(request_entry("r", ["The beds are watered."], "Check the numbered lines and approve."))[2:], ("", False))
        self.assertEqual(shown(card_entry("r", "k: Stop alerts.", recommendation="Yes."))[1:], ("Stop alerts.", "Yes.", True))
        self.assertFalse(fleet_view.is_plain("Stop alerts.yml from running."))
        # A card the watchdog opened before 24 December 2026 can still be open.
        self.assertEqual(shown(gate_entry("r", "watchdog-alert", "Watchdog [warn]: main is red."))[:2], ("question", "Watchdog [warn]: main is red."))
        folded = gate_entry("r", "plan", "approve-plan-r3 `x`", folded=[{"runId": "r-c", "question": "k: Build the shed?"}])
        self.assertEqual(shown(folded)[1], "Build the shed?")
        structured_intent = {
            **card_entry("r-si", "1. Water the beds at seven.\nRepository: example/repo (Plane: AGENT-1). Recommendation: Yes: simple.", recommendation="Yes: simple."),
            "card_key": "land-intent-" + SHA_C,
            "intent": {"repo": "example/repo", "lines": ["1. Water the beds at seven. Every day."], "exclusions": ["No sprinklers."], "examples": [], "exceptions": []},
        }
        self.assertEqual(shown(structured_intent), ("request", "Water the beds at seven.", "Yes: simple.", True))
        colon_card = {
            **card_entry("r-col", "Urgent: replace the battery? Recommendation: Yes: it is low.", recommendation="Yes: it is low."),
            "card_key": "battery-20261225-1",
        }
        self.assertEqual(shown(colon_card)[:3], ("question", "Urgent: replace the battery?", "Yes: it is low."))
        folded_colon = gate_entry("r-fc", "plan", "approve-plan-r4 `x`", folded=[{"runId": "r-c2", "question": "Payroll: approve rollback?"}])
        self.assertEqual(fleet_view.need_of(folded_colon)["text"], "Payroll: approve rollback?")
        folded_plain = gate_entry("r-fp", "plan", "approve-plan-r5 `x`", folded=[{"runId": "r-c3", "question": "Catch me up on a phone: approve rollback?"}])
        self.assertEqual(fleet_view.need_of(folded_plain)["text"], "Catch me up on a phone: approve rollback?")
        folded_lower = gate_entry("r-fl", "plan", "approve-plan-r6 `x`", folded=[{"runId": "r-c4", "card_key": "rollback-20261225-1", "question": "dotfiles: roll back now? Recommendation: Yes: broken."}], recommendation="")
        need_lower = fleet_view.need_of(folded_lower)
        self.assertEqual(need_lower["text"], "dotfiles: roll back now?")
        self.assertEqual(need_lower["question"], "approve-plan-r6 `x`\ndotfiles: roll back now?")
        folded_both = gate_entry("r-fb", "plan", "Approve plan?", folded=[{"runId": "r-c5", "card_key": "rollback-20261225-2", "question": "dotfiles: roll back now? Recommendation: Yes."}], recommendation="Yes.")
        need_both = fleet_view.need_of(folded_both)
        self.assertEqual(need_both["text"], "Approve plan?")
        self.assertEqual(need_both["question"], "Approve plan?\ndotfiles: roll back now?")

    def test_a_request_that_does_not_read_is_still_counted(self):
        for question in ("land-intent-%s: Approve this intent? {bad" % SHA_C, "land-intent-%s: Approve this intent? {}" % SHA_C,
                         "land-intent-%s: Approve this intent? {\"lines\": [], \"examples\": 3}" % SHA_C):
            with self.subTest(question=question[-30:]):
                need = fleet_view.need_of(card_entry("r", question))
                self.assertEqual((need["kind"], need["text"]), ("request", ""))
                self.assertTrue(fleet_view.need_lines(dict(need, n=1), THEN))

    def test_an_answer_command_survives_a_quote_in_a_name(self):
        need = {"runId": "it's", "name": "a b", "reply_to": None, "answer_target": "Who's there?"}
        self.assertEqual(shlex.split(fleet_view.answer_lines(need, {"utc": NOW})[-1]),
                         ["decision-answer", "send", "--run", "it's", "--wait", "a b",
                          "--question", "Who's there?", "--id", "ans-it's-<n>", "--choice", "<choice>"])

    def test_a_bad_open_items_file_is_rejected_whole(self):
        bad = {
            "not JSON": '{"version": 1,', "root is a list": "[]", "version 2": '{"version": 2, "items": {}}', "version true": '{"version": true, "items": {}}',
            "items is a list": '{"version": 1, "items": []}', "item is not an object": '{"version": 1, "items": {"k": "x"}}',
            "blank kind": '{"version": 1, "items": {"k": {"kind": " ", "key": "k"}}}', "key does not match": '{"items": {"k": {"kind": "gate", "key": "other"}}}',
            "run id is a number": '{"version": 1, "items": {"k": {"kind": "gate", "key": "k", "runId": 5}}}',
        }
        for name, raw in bad.items():
            with self.subTest(name=name):
                items, present, error = fleet_view.parse_open_items(raw)
                self.assertEqual((items, present), ({}, False))
                self.assertTrue(error)
        for raw, present in (("", False), (" \n", False), ("{}", True), ('{"version": 1, "items": {}}', True)):
            with self.subTest(raw=raw):
                self.assertEqual(fleet_view.parse_open_items(raw), ({}, present, None))

    def test_a_paused_job_ages_from_the_oldest_time_it_was_seen(self):
        items = keyed(item("paused-run", "r:a", "r", "not a time"), item("paused-run", "r:b", "r", "2026-12-08T17:00:00Z"),
                      item("paused-run", "r:c", "r", "2026-12-08T10:00:00Z"), item("gate", "r:d", "r", "2026-12-01T10:00:00Z"))
        self.assertEqual(fleet_view.match_open_item(items, "paused-run", "r")[0], "r:c")
        self.assertIsNone(fleet_view.match_open_item(items, "paused-run", None))

    def test_a_card_joins_its_gate_only_when_that_gate_asks_the_owner(self):
        card = card_entry("r-c", "k: Card?")
        for mover, places in (("owner", ["needs"]), (None, ["needs"]), ("agent", ["waiting", "needs"]), ("unknown", ["needs"])):
            with self.subTest(mover=mover):
                rows = fleet_view.summary_entries([gate_entry("r-g", "ask", "Q?", mover=mover), card], {"r-c": "r-g:ask"}, [], {})
                self.assertEqual([row["section"] for row in rows], places)
        rows = fleet_view.summary_entries([gate_entry("r-g", "ask", "Q?"), card], {"r-c": "r-gone:ask"}, [], {})
        self.assertEqual(len(rows), 2)


class FleetCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "statev2.sqlite"
        self.con = make_db(self.db)
        self.addCleanup(self.con.close)
        (self.dir / "environment-id").write_text("env-test\n")
        self.state = self.dir / "agent-ops"
        self.state.mkdir()
        (self.state / "coordinator-thread-id").write_text(COORDINATOR + "\n", encoding="utf-8")
        self.state_md = self.dir / "STATE.md"
        self.state_md.write_text("# Coordinator State\n\nNone.\n", encoding="utf-8")
        self.log = self.dir / "fleet.jsonl"
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        for name, text in (("open-items", FAKE_OPEN_ITEMS), ("gh", FAKE_GH)):
            (self.bin / name).write_text(text, encoding="utf-8")
            (self.bin / name).chmod(0o755)
        self.oi = {"json": {"stdout": "[]"}, "measures": {"stdout": ZERO_MEASURES}, "match": {"exit": 1}}
        self.gh = {"merged": {"stdout": "[]"}, "opened": {"stdout": "[]"}}

    def calls(self, name):
        path = self.dir / (name + ".calls")
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def env(self, **extra):
        self.con.commit()
        for name, modes in (("open-items", self.oi), ("gh", self.gh)):
            for mode, spec in modes.items():
                for part, text in (("out", spec.get("stdout", "")), ("err", spec.get("stderr", "")), ("exit", str(spec.get("exit", 0)))):
                    (self.dir / ("%s.%s.%s" % (name, mode, part))).write_text(text, encoding="utf-8")
        return dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]), FAKES=str(self.dir), TZ="UTC", AGENT_COORDINATOR_THREAD_ID="",
                    T3CODE_THREAD_ID="thread-main", FLEET_VIEW_T3_DB=str(self.db), FLEET_VIEW_STATE=str(self.state), FLEET_VIEW_LOG=str(self.log),
                    FLEET_VIEW_NOW=NOW, FLEET_VIEW_COORDINATOR_DIR=str(self.dir), FLEET_VIEW_STATE_MD=str(self.state_md),
                    FLEET_VIEW_HQ_ROOT="/home/u/.local/share/coordinator-workspace", FLEET_VIEW_OPEN_ITEMS=str(self.bin / "open-items"),
                    FLEET_VIEW_UNREAD_SYNC="0", GATE_MOVERS_PATH=str(self.dir / "gate-movers.json"), **extra)

    def run_view(self, *args, **env):
        return inproc.run(SCRIPT, *args, env={**self.env(), **env}, isolated=False)

    def view(self, *args, **env):
        """What a call prints, without the two spaces that keep a line break; the call must succeed."""
        done = self.run_view(*args, **env)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout.replace("  \n", "\n")

    def rows(self):
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def add_thread(self, tid, title, msg=None, *, project="hq", updated_at="2026-12-08T19:55:00Z", **fields):
        add_thread(self.con, tid, "p-" + project, title, "codex", updated_at, msg=msg, **fields)

    def add_run(self, rid, workflow, name, *, status="waiting", started_at="2026-12-08T18:00:00Z", **fields):
        add_workflow(self.con, rid, workflow, workflow + " " + name, status, started_at, **fields)

    def write_items(self, rows=None, raw=None):
        """open-items.json: the v1 document holding `rows` (items by key), or `raw` (bytes) exactly as given."""
        if raw is None:
            raw = json.dumps({"version": 1, "updatedAt": NOW, "items": rows}).encode()
        (self.state / "open-items.json").write_bytes(raw)


class CheckIn(FleetCase):
    def busy_day(self):
        """More of everything than one screen holds."""
        self.oi["json"]["stdout"] = json.dumps(
            [dict(card_entry("r-pump", "pump: Start the pump tonight? It is dry.", recommendation="Yes: the tank is full.", asked="2026-12-08T09:00:00Z"), card_key="pump"),
             card_entry("r-shed", "shed: Paint the shed green? It is grey.", recommendation="No: wait for spring.", asked="2026-12-08T10:00:00Z")]
            + [request_entry("r-q%d" % n, ["The beds are watered at seven."]) for n in range(5)]
            + [gate_entry("r-agent", "ask", "Which hose?", mover="agent", asked="2026-12-08T10:00:00Z")])
        self.gh["merged"]["stdout"] = json.dumps(
            [merged_pr(1, body="New for you: The gate closes by itself after ten minutes."), merged_pr(2, body="New for you: nothing new")] + [merged_pr(n) for n in (3, 4, 5)])
        self.gh["opened"]["stdout"] = json.dumps([open_pr(6, intent=SHA_A, draft=False), open_pr(7), open_pr(8, title="Clean the pond filter", draft=False, hours=50)])
        self.add_thread("mcp:lead-a", "Garden lead", "Planting.", run_status="running")
        self.add_thread("mcp:lead-b", "Shed lead", "Stopped.", updated_at="2026-12-08T14:00:00Z")
        self.add_thread("mcp:lead-c", "Pond lead", "Idle: waits for fish", updated_at="2026-12-08T14:00:00Z")
        self.add_thread("mcp:lead-done", "Fence lead", "Done.", settled_at="2026-12-08T10:00:00Z")
        self.add_run("r-job", "change", "hose", status="running")
        self.state_md.write_text("# Coordinator State\n\n## Unsent FYIs\n- The plumber came.\n- The bill is paid.\n", encoding="utf-8")

    def test_one_report_has_the_decisions_work_waits_and_notes(self):
        self.busy_day()
        text = self.view("--all-sections")
        for words in ("Waits for the owner: 7", "Garden lead", "Planting.", "Done.", "waits for fish", "Which hose?", "The plumber came.", "Clean the pond filter"):
            self.assertIn(words, text)
        self.assertNotIn("Not shown:", text)
        self.assertNotIn("plumber", self.log.read_text())

    def test_an_item_in_full_says_what_each_answer_and_link_means(self):
        card = {"kind": "card", "runId": "r-1", "question": "Where does the pump go?", "askedAt": hours_ago(2), "links": [{"label": "The pump plan", "url": "https://example.org/plan"}],
                "choices": [{"value": "a", "description": "Move it to the pond"}, "b", {"value": "other", "description": "None of these", "requireReason": True}]}
        need = {**fleet_view.need_of(card), "n": 1}
        self.assertEqual(fleet_view.need_lines(need, THEN)[-7:], ["The pump plan: https://example.org/plan", "Opened: 8 Dec", "", "Answers:", "- a: Move it to the pond", "- b",
                                                                  "- other: None of these (needs a reason)"])

    def test_a_request_in_full_names_its_repository_what_it_reserves_and_an_old_plan_record(self):
        request = {"repo": "someone/garden", "lines": ["1. Water the beds."], "exclusions": [], "exceptions": ["spend", "work-machine"]}
        old = card_entry("r", "land-intent-%s: Approve this intent? %s" % (SHA_C, json.dumps(request)),
                         recommendation="Check the numbered lines and exclusions against the original request.\n\nPlan:\n- Delete the old hose.")
        lines = fleet_view.need_lines({**fleet_view.need_of(old), "n": 1}, THEN)
        self.assertEqual(lines[1:9], ["1. Water the beds.", "", "Repository: someone/garden", "Needs your yes for: spend, work-machine", "", "→ No recommendation yet.",
                                      "Also: Plan:", "- Delete the old hose."])

    def test_reader_views_leave_private_context_in_the_material(self):
        self.busy_day()
        self.assertIn("Owner context", self.view())
        card = self.view("--card", "201").strip()
        for args in (("--batch", "7"), ("--clarify", "201")):
            text = self.view(*args)
            self.assertNotIn("Owner context", text)
            self.assertIn(card, text)
        self.assertIn("Owner context", self.view("--item", "201"))

    def test_deadline_change_does_not_skip_unseen_questions(self):
        self.busy_day()
        self.view()
        first = self.view("--batch", "1", "--due", "201=2027-01-02")
        self.assertIn("Start the pump", first)
        following = self.view("--batch", "1", "--shown", "201", "--due", "202=2027-01-01", "--due", "201=2027-01-02")
        self.assertIn("Paint the shed", following)
        self.assertNotIn("Start the pump", following)
        self.assertIn("5 more", following)

    def test_first_batch_and_clarification_keep_urgency_and_every_choice(self):
        def question(key, urgent):
            body = f"**Repair {key}?**\n\nThe switch failed.\n\n- **Yes:** Repair now.\n- **No:** Wait.\n- **Advice:** Repair.\n\n[Full record](https://example.org/{key})"
            return dict(card_entry(key, body, recommendation="Repair."), readerText=body, urgent=urgent)
        cards = [question("pump", False), question("fan", True), question("lamp", True), question("shed", True)]
        self.oi["json"]["stdout"] = json.dumps(cards)
        self.view()
        ids = {c["runId"]: str(c["n"]) for c in json.loads(next((self.state / "check-ins").glob("*.json")).read_text())["needs"]}
        args = ["--due", ids["pump"] + "=2027-01-01T08:00Z", "--due", ids["fan"] + "=2027-01-02T10:00Z",
                "--due", ids["lamp"] + "=2027-01-02T01:00-08:00"]
        text = self.view("--batch", "3", *args)
        self.assertLess(text.index("Repair lamp?"), text.index("Repair fan?"))
        self.assertLess(text.index("Repair fan?"), text.index("Repair shed?"))
        self.assertNotIn("Repair pump?", text)
        self.assertIn("1 more", text)
        self.assertEqual(self.view("--batch", "3", *args), text)
        last = self.view("--batch", "3", "--shown", ids["lamp"], ids["fan"], ids["shed"], *args)
        self.assertIn(cards[0]["readerText"], last)
        self.assertNotIn("more waiting", last)
        self.assertEqual(self.rows()[-1]["numbers"], [int(ids["pump"])])
        promoted = self.view("--batch", "1", "--urgent", ids["pump"], *args)
        self.assertIn(cards[0]["readerText"], promoted)
        self.assertIn(", urgent**", promoted)
        self.assertNotIn("Repair lamp?", promoted)
        self.assertIn(", urgent**", self.view("--clarify", ids["pump"], "--urgent", ids["pump"]))
        self.assertNotIn(", urgent**", self.view("--item", ids["pump"]))
        self.assertEqual(self.view("--batch", "1", "--urgent", ids["pump"], *args), promoted)
        self.assertEqual(self.view("--batch", "3", *args), text)
        self.assertIn("Repair pump?", self.view("--batch", "1", "--urgent", ids["pump"], "--shown", ids["lamp"], *args))
        reply = self.view("--clarify", ids["lamp"], ids["fan"])
        self.assertLess(reply.index("Repair lamp?"), reply.index("Repair fan?"))
        self.assertIn("Which", reply)
        for c in cards[1:3]:
            self.assertIn(c["readerText"], reply)
            self.assertIn(c["readerText"], text)
        self.assertNotIn("decision-answer", reply)
        self.assertNotIn("Repair shed?", reply)
        self.assertNotIn("Repair pump?", reply)
        for invalid in (("--clarify", ids["lamp"], "999"), ("--batch", "0"), ("--batch", "2", "--due", ids["fan"] + "=bad")):
            result = self.run_view(*invalid)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)

    def test_missing_card_key_never_generates_an_answer_command(self):
        entry = card_entry("missing", "Keep it?")
        self.oi["json"]["stdout"] = json.dumps([entry])
        self.view()
        result = self.view("--item", "201")
        self.assertIn("No verified target", result)
        self.assertNotIn("decision-answer send", result)

    def test_old_check_in_recovers_exact_key_without_renumbering(self):
        original = dict(card_entry("saved", "Keep it?"), card_key="key with space ")
        self.oi["json"]["stdout"] = json.dumps([original])
        self.view()
        file = next((self.state / "check-ins").glob("*.json"))
        shot = json.loads(file.read_text())
        del shot["needs"][0]["answer_target"]
        file.write_text(json.dumps(shot))
        self.oi["json"]["stdout"] = json.dumps([dict(original, runId="new", card_key="other"), original])
        command = shlex.split(self.view("--item", "201").splitlines()[-1])
        self.assertEqual(command[command.index("--run")+1], "saved")
        self.assertEqual(command[command.index("--question")+1], "key with space ")
        self.assertEqual(json.loads(file.read_text()), shot)
        for entries in ([], [dict(original, question="Changed?")], [original, original]):
            self.oi["json"]["stdout"] = json.dumps(entries)
            result = self.run_view("--item", "201")
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("decision-answer send", result.stdout)

        self.oi["json"] = {"exit": 1, "stderr": "lookup unavailable"}
        result = self.run_view("--item", "201")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lookup unavailable", result.stderr)
        self.assertIn("lookup unavailable", json.loads(self.log.read_text().splitlines()[-1])["error"])
        self.assertNotIn("decision-answer send", result.stdout)

    def test_a_number_means_the_list_that_was_shown_also_after_a_new_question(self):
        self.busy_day()
        self.view()
        new = dict(card_entry("r-new", "new: Call the plumber?", recommendation="Yes: it leaks.", asked="2026-12-01T09:00:00Z"), card_key="new")
        self.oi["json"]["stdout"] = json.dumps([new] + json.loads(self.oi["json"]["stdout"]))
        self.assertIn("Call the plumber?", self.view(T3CODE_THREAD_ID="thread-other"))
        text = self.view("--item", "201")
        self.assertIn("**201. Question, 11 hours old**\nStart the pump tonight? It is dry.\n\n→ Yes: the tank is full.\n", text)
        self.assertIn("From the check-in of 20:00.", text)
        self.assertIn("--owner-message '<messageId>'", text)
        self.assertEqual(self.rows()[-1]["item"], "r-pump")
        self.assertIn("    decision-answer send --run 'r-pump' --wait 'decision' --question 'pump' --id 'ans-r-pump-<n>' --choice '<choice>'\n", text)
        # With persistent fixed numbers starting at 201+, r-pump keeps #201 and newly added r-new gets #208
        self.assertIn("--run 'r-new' ", self.view("--item", "208", T3CODE_THREAD_ID="thread-other"))
        for n in ("0", "209"):
            self.assertEqual(self.run_view("--item", n).returncode, 2)

    def test_a_quiet_day_says_so(self):
        self.assertIn("# Open changes\nNothing.", self.view())
        self.assertEqual(self.run_view("--item", "1").returncode, 2)

    def test_github_that_does_not_answer_is_said_and_never_counted_as_nothing(self):
        self.busy_day()
        good = dict(self.gh)
        for name, spec in (("no network", {"exit": 1, "stderr": "error connecting to api.github.com"}), ("no JSON", {"stdout": "oops"}),
                           ("no list", {"stdout": "{}"}), ("too many to be all of them", {"stdout": json.dumps([merged_pr(1)] * 1000)})):
            with self.subTest(name=name):
                self.gh = {**good, "merged": spec}
                text = self.view("--all-sections")
                self.assertIn("Could not be read: finished changes.", text)
                self.assertIsNone(self.rows()[-1]["merged"])
        self.gh = {**good, "opened": {"exit": 1, "stderr": "no"}}
        text = self.view()
        self.assertIn("# Open changes\nNot known.", text)
        self.assertIn("Could not be read: changes being built.", text)

    def test_missing_start_collects_three_days(self):
        self.view("--all-sections")
        self.assertEqual(sorted(self.calls("gh")), [
            "search prs --owner @me --limit 1000 --merged --merged-at >=2026-12-05T20:00:00Z --json number,title,repository,body,closedAt",
            "search prs --owner @me --limit 1000 --state open --archived=false --json number,title,repository,body,isDraft"])

    def test_every_source_that_fails_is_said_and_the_others_still_show(self):
        self.busy_day()
        (self.dir / "actions.jsonl").mkdir()
        (self.state / "workflows.jsonl").mkdir()
        (self.state / "steward-threads.json").write_text("{", encoding="utf-8")
        self.write_items(raw=b"\xff")
        self.state_md.unlink()
        text = self.view()
        self.assertIn("Start the pump tonight?", text)
        self.assertIn("Could not be read: which threads are the standing agents', refused merges, alerts, notes from the Coordinator, how long jobs were paused.",
                      text)
        self.assertEqual(sorted(self.rows()[-1]["errors"]), ["actions", "notes", "paused_since", "standing", "workflows"])
        self.oi["json"] = {"exit": 1, "stderr": "boom"}
        text = self.view(FLEET_VIEW_T3_DB=str(self.dir / "gone.sqlite"))
        self.assertIn("Waits for the owner: not known", text)
        self.assertIn("questions and requests, threads and jobs", text)
        self.assertIsNone(self.rows()[-1]["needs"])

    def test_bad_chat_does_not_hide_urgent_decisions(self):
        import sqlite_fixture
        self.add_thread("bad", "Unreadable", "Unrelated")
        sqlite_fixture.set_payload(self.con, "bad", "[]")
        self.oi["json"]["stdout"] = json.dumps([dict(card_entry("pump", "Repair the pump?"), urgent=True)])
        for args in (("--questions-only",), ()):
            self.assertIn("Could not be read: some threads.", self.view(*args))
            self.assertEqual(self.rows()[-1]["outcome"], "partial")
            self.assertIn("Repair the pump?", self.view("--batch", "1"))

    def test_unreadable_saved_wording_cannot_be_pasted_as_a_complete_question(self):
        self.oi["json"]["stdout"] = json.dumps([card_entry("pump", "Old question")])
        path = self.state / "card-paragraphs.json"
        body = "**Repair the pump?**\n\nA leak.\n\n- **Yes:** Fix\n- **No:** Wait\n- **Advice:** Fix\n\n[Full record](https://example.org/pump)"
        path.write_text(json.dumps({"pump": body}))
        self.view("--questions-only")
        self.assertIn(body, self.view("--batch", "1"))
        for broken in (b"{", b"[]", b"\xff"):
            path.write_bytes(broken)
            failure = self.run_view("--questions-only")
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn("older card background", failure.stderr)
            self.assertEqual(failure.stdout, "")
            self.assertIn(body, self.view("--clarify", "201"))
        self.assertIn("older card background", self.view())
        for args in (("--batch", "1"), ("--clarify", "201"), ("--item", "201")):
            self.assertNotEqual(self.run_view(*args).returncode, 0)
        path.write_text(json.dumps({"pump": body}))
        self.view("--questions-only")
        self.assertIn(body, self.view("--batch", "1"))

    def test_partial_refresh_keeps_previous_questions_and_never_gives_a_total(self):
        self.busy_day()
        self.view()
        original = self.view("--batch", "2")
        self.oi["json"] = {"exit": 2, "stdout": "[]", "stderr": "open-items: Gate table missing: /x\n"}
        missing = self.run_view("--questions-only")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("who must answer", missing.stderr)
        self.assertFalse(missing.stdout)
        self.assertEqual(self.view("--batch", "2"), original)
        self.oi["json"] = {"stdout": "[]"}
        locked = self.run_view("--questions-only", FLEET_VIEW_T3_DB=str(self.dir / "missing"))
        self.assertNotEqual(locked.returncode, 0)
        self.assertIn("threads and jobs", locked.stderr)
        self.assertEqual(self.view("--batch", "2"), original)

    def test_a_missing_gate_table_is_said_and_its_gates_need_you(self):
        self.oi["json"] = {"exit": 2, "stdout": json.dumps([gate_entry("r-g", "ask", "Which hose?", mover="unknown")]), "stderr": "open-items: Gate table missing: /x\n"}
        text = self.view()
        self.assertIn("Waits for the owner: not known", text)
        self.assertIn("Which hose?", text)
        self.assertIn("Could not be read: who must answer each question.", text)
        self.assertEqual(self.rows()[0]["errors"], {"gate_table": "missing: /x"})

    def test_a_state_file_without_the_heading_for_notes_is_said(self):
        self.state_md.write_text("# Coordinator State\n\n- The plumber came.\n", encoding="utf-8")
        self.assertIn("Could not be read: notes from the Coordinator.", self.view())

    def test_a_check_in_that_cannot_be_saved_is_not_shown(self):
        self.busy_day()
        (self.state / "check-ins").write_text("in the way", encoding="utf-8")
        done = self.run_view()
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("nothing was printed", done.stderr)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_the_saved_check_in_is_for_the_owner_only_and_item_needs_one(self):
        for args in (("--item", "1"),):
            done = self.run_view(*args)
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn("run fleet-view first", done.stderr)
        self.view(T3CODE_THREAD_ID="../../escape")
        self.view()
        saved = sorted((self.state / "check-ins").iterdir())
        self.assertEqual([path.name for path in saved], ["cli.json", "thread-main.json"])
        self.assertEqual({stat.S_IMODE(path.stat().st_mode) for path in saved}, {0o600})

    def test_the_standing_agents_are_no_leads(self):
        (self.state / "steward-threads.json").write_text(json.dumps({"a": "mcp:steward"}), encoding="utf-8")
        for tid in (COORDINATOR, "mcp:steward", "mcp:lead"):
            self.add_thread(tid, tid, "Words.", project="dot", updated_at="2026-12-08T10:00:00Z")
        text = self.view("--all-sections")
        self.assertIn("mcp:lead", text)
        self.assertNotIn("mcp:steward", text)
        self.assertNotIn(COORDINATOR, text)

    def test_bad_arguments_exit_2_and_read_nothing(self):
        for args, error in ((("--nope",), "unrecognized arguments"), (("--allowances", "--gate-measures"), "argument --gate-measures: not allowed with argument --allowances")):
            with self.subTest(args=args):
                done = self.run_view(*args)
                self.assertEqual((done.returncode, done.stdout), (2, ""))
                self.assertIn("usage: fleet-view", done.stderr)
                self.assertEqual((self.rows()[-1]["outcome"], self.rows()[-1]["error"]), ("usage-error", error))
        self.assertEqual(self.calls("open-items") + self.calls("gh"), [])

    def test_with_no_folder_named_the_state_and_the_log_are_under_the_users_state_folder(self):
        env = {key: value for key, value in self.env(HOME=str(self.dir / "home")).items() if key not in ("FLEET_VIEW_STATE", "FLEET_VIEW_LOG", "XDG_STATE_HOME")}
        self.assertEqual(inproc.run(SCRIPT, env=env, isolated=False).returncode, 0)
        folder = self.dir / "home/.local/state/agent-ops"
        self.assertEqual(sorted(path.name for path in folder.iterdir()), ["check-ins", "fleet.jsonl"])

    def test_the_real_open_items_gives_the_questions_and_their_recommendations(self):
        """The one test with the real open-items: only t3, which it asks for the questions, is a stand-in."""
        questions = [
            {"runId": "r-c", "name": "decision", "askedAt": "2026-12-08T19:00:00Z", "request": {
                "title": "pump: Start the pump tonight?", "kind": "decision", "links": [], "choices": ["yes", "no"], "data": {"recommendation": "Yes: the tank is full."}}},
            {"runId": "r-g", "name": "ask", "askedAt": "2026-12-08T18:00:00Z", "request": {"title": "Which hose?", "links": []}}]
        (self.dir / "questions.json").write_text(json.dumps(questions), encoding="utf-8")
        (self.bin / "t3").write_text('#!/bin/sh\ncase "$1 $2" in\n  "workflow questions") cat "$FAKES/questions.json";;\n  *) echo "[]";;\nesac\n', encoding="utf-8")
        (self.bin / "t3").chmod(0o755)
        text = self.view(FLEET_VIEW_OPEN_ITEMS=str(REAL_OPEN_ITEMS), DECISION_T3_BIN=str(self.bin / "t3"), DECISION_CLI_LOG=str(self.dir / "decision-cli.jsonl"),
                         XDG_STATE_HOME=str(self.dir / "xdg"), INPROC_CHILDREN="0")
        self.assertIn("Start the pump tonight?\n\n→ Yes: the tank is full.\n", text)


class CatchUp(FleetCase):
    """What Main writes the answer to "catch me up" from. NOW is 20:00."""

    def say(self, at, text, who="main"):
        """One message in the chat: from the owner, from their voice assistant, from Main, or from another agent."""
        ids = {"voice": "message:mcp:client%3Asign-in-1:thread-send:" + at, "stranger": "message:mcp:client%3Asign-in-2:thread-send:" + at}
        add_message(self.con, "thread-main", ids.get(who, "m-" + at), "assistant" if who == "main" else "user", "2026-12-08T%s:00.000Z" % at, text,
                    "user" if who == "owner" else "agent")

    def home(self):
        folder = self.dir / "home/.config/agent-harness"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "owner-sign-in").write_text("sign-in-1\n", encoding="utf-8")
        return str(self.dir / "home")

    def material(self):
        return self.view(HOME=self.home())

    def test_catch_up_pace_keeps_separate_accounts_and_limits(self):
        rows = [dict(kind=kind, driver=driver, scope=scope, readingAt=NOW, left=left) for driver, kind, scope, left in (
            ("codex", "weekly", "", 11), ("codex", "weekly", "", 22), ("codex", "monthly", "", 33),
            ("claudeAgent", "weekly", "Fable", 44), ("cursor", "monthly", "", 55))]
        table = "\n".join(fleet_view.pace_table({"allowances": rows}, THEN))
        for name, left in (("Codex 1", 11), ("Codex 2", 22), ("Codex monthly", 33),
                           ("Claude Fable", 44), ("Cursor monthly", 55)):
            self.assertIn(f"| {name} | {left}% |", table)

    def test_catch_up_pace_repeated_reading_and_expired_target(self):
        old = dict(driver="codex", kind="weekly", readingAt=hours_ago(1.1), left=25, mayUsePerHour=1,
                   resetsAt="2026-12-10T20:00:00Z",
                   recent=dict(perHour=9, minutes=40, lastsUntil="2026-12-08T22:00:00Z"))
        claude = dict(driver="claudeAgent", kind="weekly", readingAt=NOW, left=40, expected=dict(keep=4, resetsAt=NOW))
        table = "\n".join(fleet_view.pace_table(dict(utc=NOW, allowances=[old, claude]), THEN))
        self.assertIn("| Codex | 25% | Dec 10 12:00 pm | Renewal | — | — | Reading at least an hour old", table)
        self.assertNotIn("9 (40 min)", table)
        self.assertIn("Dec 8 10:54 am", table)
        self.assertIn("Target ended | — | — | too few readings to say", table)

    def test_catch_up_pace_old_reading_without_history(self):
        now = fleet_view.fs.parse_time("2026-12-26T03:35:00Z")
        row = dict(driver="claudeAgent", kind="weekly", readingAt="2026-12-26T02:29:00Z", left=97)
        for target in (None, dict(keep=4, resetsAt="2026-12-26T03:00:00Z")):
            table = fleet_view.pace_table({"allowances": [dict(row, expected=target)]}, now)
            claude = next(line for line in table if line.startswith("| Claude |"))
            self.assertIn("97%", claude)
            self.assertIn("Dec 25 6:29 pm", claude)
            self.assertIn("Reading at least an hour old", claude)
            self.assertIn("too few readings to say", claude)

    def test_catch_up_pace_records_source_and_keeps_missing_plans(self):
        path = self.state / "workflows.jsonl"
        for outcome in ("missing", "unavailable", "unreadable"):
            if outcome == "unavailable":
                path.write_text(json.dumps(dict(action="allowances", utc=NOW, outcome=outcome)) + "\n")
            if outcome == "unreadable":
                path.write_bytes(b"\xff")
            self.assertIn("| Claude | — | — | — | — | — | too few readings to say", self.material())
            self.assertEqual(self.rows()[-1]["pace_outcome"], outcome)
            self.assertEqual(self.rows()[-1]["pace_scan"], NOW if outcome == "unavailable" else None)

    def test_catch_up_pace(self):
        weekly = dict(kind="weekly", scope="", readingAt=NOW, resetsAt="2026-12-10T20:00:00Z",
                      left=20, perHour=99, mayUsePerHour=0.42, state="ok")
        rows = [dict(weekly, driver="claudeAgent"), dict(weekly, driver="claudeAgent", scope="Fable"),
                dict(weekly, driver="codex", expected=dict(keep=4, resetsAt="2026-12-09T00:00:00Z"),
                     mayUsePerHour=4, recent=dict(perHour=8, minutes=45, lastsUntil="2026-12-08T22:00:00Z")),
                dict(weekly, driver="antigravity", recent=dict(perHour=0, minutes=60, lastsUntil=weekly["resetsAt"])),
                dict(weekly, driver="antigravity", scope="Claude and GPT", readingAt=hours_ago(3))]
        path = self.state / "workflows.jsonl"
        path.write_text(json.dumps(dict(action="allowances", utc=NOW, allowances=rows)) + "\n")
        report = self.material()
        self.assertIn("| Codex | 20% | Dec 10 12:00 pm | 4% by Dec 8 4:00 pm | 8 (45 min) | 4 | Dec 8 2:00 pm |", report)
        self.assertIn("| Claude | 20% | Dec 10 12:00 pm | Renewal | — | 0.42 | too few readings to say |", report)
        self.assertIn("| Google | 20% | Dec 10 12:00 pm | Renewal | 0 (60 min) | 0.42 | Dec 10 12:00 pm |", report)
        self.assertIn("| Claude on Google's plan | —", report)
        self.assertEqual(report.count("| Claude |"), 1)
        self.assertEqual(self.rows()[-1]["pace_scan"], NOW)
        self.assertIn("Pacific", report)
        rows[2]["expected"]["resetsAt"] = NOW
        rows[3]["recent"] = "bad data"
        path.write_text(json.dumps(dict(action="allowances", utc=NOW, allowances=rows)) + "\n"
                        + json.dumps(dict(action="allowances", utc=NOW, isTest=True, allowances=[])) + "\n")
        report = self.material()
        self.assertIn("Target ended | 8 (45 min) | — | Awaiting next scan", report)
        self.assertIn("| Google | 20% | Dec 10 12:00 pm | Renewal | — | 0.42 | too few readings to say |", report)

    def test_main_catch_up_preserves_news_outside_chat_and_never_expires_without_ack(self):
        workflows = Path(self.home()) / ".t3/workflows"
        workflows.mkdir(parents=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
        (self.state / "notice-minutes").write_text("catch-up")
        queue = self.state / "waiting-main.json"
        queue.write_text(json.dumps([dict(id="a", at=1, sender="lead", text="Saved result", routine=True)]))
        self.assertNotIn("Saved result", self.view(HOME=self.home(), T3CODE_THREAD_ID="other"))
        self.assertIn("Saved result", self.view(HOME=self.home()))
        self.assertEqual(self.rows()[-1]["notice_ids"], ["a"])
        for _ in range(2):
            self.assertIn("Saved result", self.view("--since", hours_ago(1), HOME=self.home()))
        self.assertIn("Saved result", self.view("--since", NOW, HOME=self.home()), "ordinary saved news must stay until explicitly acknowledged")
        self.assertEqual(self.rows()[-1]["notice_ids"], ["a"])

    def test_saved_news_ingests_verbatim_into_unread_list_without_model_or_duplication_and_stays_until_seen(self):
        workflows = Path(self.home()) / ".t3/workflows"
        workflows.mkdir(parents=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
        (self.state / "notice-minutes").write_text("catch-up")
        scrub = self.dir / "scrub-terms"
        scrub.write_text("AcmeCorp\n")
        queue = self.state / "waiting-main.json"
        fail_runner = self.dir / "scout-must-not-run.py"
        fail_runner.write_text('#!/usr/bin/env python3\nimport sys\nsys.exit(9)\n', encoding="utf-8")
        fail_runner.chmod(0o755)
        queue.write_text(json.dumps([
            dict(id="rep-1", at=10, sender="lead", text="Garden audit ready: https://shartifacts.example.invalid/view/aud1", routine=True),
            dict(id="ord-2", at=11, sender="land", text="Background chore merged citing https://github.com/example/repo/pull/42", routine=True),
            dict(id="mix-3", at=12, sender="lead", text="Roof audit ready: https://shartifacts.example.invalid/view/roof1. Backup failed.", routine=True),
        ]))
        env = dict(
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="1",
            UNREAD_RESULTS_SCRUB_TERMS=str(scrub),
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fail_runner}",
            UNREAD_RESULTS_MODEL="test-scout",
        )
        combined = self.view(**env)
        self.assertNotIn("# Saved news for catch-up", combined, "ingested notices must not duplicate into Saved news")
        self.assertIn("Garden audit ready: https://shartifacts.example.invalid/view/aud1", combined)
        self.assertIn("Roof audit ready: https://shartifacts.example.invalid/view/roof1. Backup failed.", combined)
        self.assertIn("Background chore merged", combined)
        self.assertEqual(self.rows()[-1]["ingested_notice_ids"], ["mix-3", "ord-2", "rep-1"])
        self.assertFalse(queue.exists())

        follow = self.view("--since", NOW, **env)
        self.assertIn("Garden audit ready", follow)
        self.assertIn("Roof audit ready: https://shartifacts.example.invalid/view/roof1. Backup failed.", follow, "older linked verbatim notice must keep its full text including trailing alerts")
        self.assertIn("Background chore merged", follow, "unacknowledged older ordinary saved news must stay listed in consolidated unread results until seen")
        self.assertIn("unread-results seen --id", follow)

    def test_existing_unread_answer_survives_compaction_and_new_main_chat_until_seen_and_no_save_shown(self):
        workflows = Path(self.home()) / ".t3/workflows"
        workflows.mkdir(parents=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
        scrub = self.dir / "scrub-terms"
        scrub.write_text("AcmeCorp\n")
        self.say("18:00", "what is TextFold?", "owner")
        self.say("18:02", "TextFold shrinks long papers.", "main")
        add_message(
            self.con, "thread-main", "m-coord-omit", "user", "2026-12-08T18:10:00.000Z",
            "Agent update: Your slow-starts report went to the makers on 24 December.", "agent",
        )
        fake_runner = self.dir / "scout-e2e.py"
        fake_runner.write_text(
            """#!/usr/bin/env python3
import json, sys
p = sys.stdin.read()
msgs = p.split("<messages>", 1)[-1]
adds = []
if "SAFETY CHECK" not in p:
    if "slow-starts report" in msgs:
        adds.append({
            "subject": "T3 reports", "kind": "answer", "title": "Slow starts report",
            "asked_message_id": "m-coord-omit", "request": "Send slow-starts report",
            "result": "Went to the makers on 24 December.", "links": [], "source_message_id": "m-coord-omit",
        })
    if "TextFold shrinks" in msgs:
        adds.append({
            "subject": "TextFold", "kind": "answer", "title": "What is TextFold",
            "asked_message_id": "m-18:00", "request": "what is TextFold?",
            "result": "TextFold shrinks long papers.", "links": [], "source_message_id": "m-18:02",
        })
    if "Late arrival" in msgs:
        adds.append({
            "subject": "Migration", "kind": "answer", "title": "Late report before new chat",
            "asked_message_id": "m-late", "request": "Late report",
            "result": "Late arrival before opening new Main chat.", "links": [], "source_message_id": "m-late",
        })
print(json.dumps({"adds": adds, "updates": [], "clears": [], "cost_usd": 0.001}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        env = dict(
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="1",
            UNREAD_RESULTS_SCRUB_TERMS=str(scrub),
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-scout",
        )
        self.assertFalse((self.state / "unread-results.json").exists())
        first = self.view("--since", hours_ago(3), **env)
        self.assertTrue((self.state / "unread-results.json").exists())
        self.assertIn("# Unread results and answers", first)
        self.assertIn("What is TextFold", first)
        self.assertIn("Slow starts report", first)

        saved_before_bg = json.loads((self.state / "unread-results.json").read_text())["last_shown"]["thread-main"]
        self.oi["json"]["stdout"] = json.dumps([card_entry("fresh", "Replace the pump?")])
        self.assertIn("Replace the pump?", self.view("--questions-only", **env))
        self.assertIn("Replace the pump?", self.view("--batch", "1", **env))
        self.assertEqual(saved_before_bg, json.loads((self.state / "unread-results.json").read_text())["last_shown"]["thread-main"])
        self.oi["json"]["stdout"] = "[]"
        bg = self.view("--no-save-shown", "--since", hours_ago(3), **env)
        self.assertIn("What is TextFold", bg)
        saved_after_bg = json.loads((self.state / "unread-results.json").read_text())["last_shown"]["thread-main"]
        self.assertEqual(saved_before_bg, saved_after_bg, "--no-save-shown must not overwrite last_shown")

        rerun = self.view("--since", hours_ago(3), **env)
        self.assertIn("### TextFold — 1 unread", rerun, "explicit --since rerun must keep consolidated unread subject in full")
        self.assertIn("What is TextFold", rerun)

        other = self.view(T3CODE_THREAD_ID="thread-unrelated-project", **env)
        self.assertNotIn("# Unread results and answers", other)
        self.assertNotIn("What is TextFold", other)

        add_message(self.con, "thread-main", "m-late", "assistant", "2026-12-08T19:30:00.000Z", "Late arrival before opening new Main chat.", "agent")
        self.con.execute("DELETE FROM fixture_rows WHERE kind = 'message' AND data->>'$.thread_id' = 'thread-main' AND data->>'$.message_id' IN ('m-18:00', 'm-18:02')")
        self.con.commit()
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main-2";')
        migrated = self.view("--since", hours_ago(3), T3CODE_THREAD_ID="thread-main-2", **env)
        self.assertIn("What is TextFold", migrated, "existing unread answer must survive compaction and Main chat switch")
        self.assertIn("Late report before new chat", migrated)

        new_shot = json.loads((self.state / "unread-results.json").read_text())["last_shown"]["thread-main-2"]
        tf_item = next(it for it in json.loads((self.state / "unread-results.json").read_text())["items"] if it["title"] == "What is TextFold")
        tf_num = new_shot["ids"].index(tf_item["id"]) + 1
        add_message(
            self.con, "thread-main-2", "m-main-delivered", "assistant", "2026-12-08T20:01:00.000Z",
            "1. Late report before new chat\n2. What is TextFold\n3. Slow starts report", "agent",
        )
        add_message(self.con, "thread-main-2", "m-owner-clear", "user", "2026-12-08T20:05:00.000Z", f"seen {tf_num}", "user")
        self.con.commit()
        repo_root = Path(__file__).resolve().parents[2]
        clear_env = dict(
            os.environ,
            HOME=self.home(),
            FLEET_VIEW_T3_DB=str(self.db),
            UNREAD_RESULTS_STATE=str(self.state / "unread-results.json"),
            UNREAD_RESULTS_LOG=str(self.state / "unread-results.jsonl"),
            UNREAD_RESULTS_NOW="2026-12-08T20:06:00Z",
            T3CODE_THREAD_ID="thread-main-2",
        )
        clr = subprocess.run(
            [sys.executable, "-I", str(repo_root / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
             "seen", str(tf_num), "--owner-message", "m-owner-clear"],
            capture_output=True, text=True, env=clear_env, check=False,
        )
        self.assertEqual(clr.returncode, 0, clr.stderr)
        after_clear = self.view("--since", hours_ago(3), T3CODE_THREAD_ID="thread-main-2", **env)
        self.assertNotIn("What is TextFold", after_clear)

    def test_incomplete_sync_surfaces_warning_and_keeps_unsynced_notices(self):
        workflows = Path(self.home()) / ".t3/workflows"
        workflows.mkdir(parents=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
        (self.state / "notice-minutes").write_text("catch-up")
        scrub = self.dir / "scrub-terms"
        scrub.write_text("AcmeCorp\n")
        big = "Busy chat line. " * 600
        self.say("17:00", "First batch? " + big, "owner")
        self.say("17:05", "First reply. " + big, "main")
        self.say("17:10", "Second batch? " + big, "owner")
        self.say("17:15", "Second reply. " + big, "main")
        queue = self.state / "waiting-main.json"
        queue.write_text(json.dumps([
            dict(id="n-later", at=1796760000, sender="lead", text="Later report: https://shartifacts.example.invalid/view/later1", routine=True),
        ]))
        fake_runner = self.dir / "scout-slow.py"
        fake_runner.write_text(
            """#!/usr/bin/env python3
import json, sys
sys.stdin.read()
print(json.dumps({"adds": [], "updates": [], "clears": [], "cost_usd": 0.001}))
""",
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        out = self.view(
            "--since", hours_ago(4),
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="0",
        )
        self.assertIn("# Saved news for catch-up", out, "notice must stay visible in Saved news while sync is off")
        self.assertIn("Later report", out)

        (self.state / "notice-minutes").write_text("20")
        remaining = json.loads(queue.read_text())
        remaining[0]["chat_delivered"] = True
        queue.write_text(json.dumps(remaining))
        still_visible = self.view(
            "--since", hours_ago(4),
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="0",
        )
        self.assertIn("# Saved news for catch-up", still_visible, "chat_delivered notice must stay visible in catch-up while sync is off or failing")
        self.assertIn("Later report", still_visible)

        partial = self.view(
            "--since", hours_ago(4),
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="1",
            FLEET_VIEW_UNREAD_SYNC_BUDGET="0.000001",
            UNREAD_RESULTS_SCRUB_TERMS=str(scrub),
            UNREAD_RESULTS_RUNNER=f"{sys.executable} {fake_runner}",
            UNREAD_RESULTS_MODEL="test-scout",
        )
        self.assertIn("Note: unread-results sync incomplete:", partial)
        self.assertIn("Could not be read:", partial)
        self.assertIn("Later report", partial, "waiting notice is captured verbatim immediately even when chat sync hits budget")
        self.assertFalse(queue.exists())

    def test_failed_unread_save_shown_preserves_previous_decision_numbers(self):
        workflows = Path(self.home()) / ".t3/workflows"
        workflows.mkdir(parents=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";')
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-old", "Approve old plan?")])
        first = self.view(HOME=self.home(), FLEET_VIEW_UNREAD_SYNC="0")
        self.assertIn("Approve old plan?", first)
        self.assertIn("Approve old plan?", self.view("--item", "201", HOME=self.home()))

        self.oi["json"]["stdout"] = json.dumps([card_entry("r-new", "Approve new plan?")])
        broken_ur = self.dir / "broken-ur.py"
        broken_ur.write_text(
            """#!/usr/bin/env python3
import sys
if sys.argv[1] == "render":
    print("Nothing unread.")
    sys.exit(0)
if sys.argv[1] == "save-shown":
    sys.stderr.write("disk full\\n")
    sys.exit(1)
sys.exit(0)
""",
            encoding="utf-8",
        )
        broken_ur.chmod(0o755)
        failed = self.run_view(
            HOME=self.home(),
            FLEET_VIEW_UNREAD_SYNC="0",
            FLEET_VIEW_UNREAD_RESULTS=str(broken_ur),
        )
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(failed.stdout, "")
        self.assertIn("Approve old plan?", self.view("--item", "201", HOME=self.home()), "failed save-shown must not overwrite previous decision numbers")

        store_path = self.state / "unread-results.json"
        store_path.write_text(json.dumps({
            "version": 1, "seq": 1, "cursors": {}, "backlog": None,
            "last_shown": {"thread-main": {"utc": "2026-12-08T19:00:00Z", "ids": ["m-0001"], "versions": {"m-0001": "2026-12-08T18:00:00Z"}}},
            "items": [{
                "id": "m-0001", "subject": "General", "kind": "answer", "title": "Old item",
                "request": "Old?", "result": "Old.", "links": [], "asked_at": "2026-12-08T18:00:00Z",
                "asked_message_id": "", "updated_at": "2026-12-08T18:00:00Z", "recorded_at": "2026-12-08T18:00:00Z",
                "source_message_id": "", "in_backlog": False, "status": "unread",
                "seen_at": None, "seen_version_at": None, "seen_message_id": None, "seen_how": None, "restored_at": None,
            }],
        }))
        check_ins_dir = self.state / "check-ins"
        check_ins_dir.chmod(0o500)
        try:
            failed_shot = self.run_view(HOME=self.home(), FLEET_VIEW_UNREAD_SYNC="0")
        finally:
            check_ins_dir.chmod(0o700)
        self.assertEqual(failed_shot.returncode, 1)
        self.assertEqual(failed_shot.stdout, "")
        after = json.loads(store_path.read_text())
        self.assertEqual(after["last_shown"]["thread-main"]["utc"], "2026-12-08T19:00:00Z", "failed decision shot staging must not overwrite unread last_shown")

    def test_status_material_includes_work_changes_finishes_and_waits(self):
        self.say("19:59", "so whats currently in flight?", "owner")
        self.add_run("active", "review", "opaque", status="waiting", detail="agent proof", asked={"repo": "someone/garden", "pr": 1})
        self.add_run("batch", "land", "opaque", status="running", detail="tests", asked={"repo": "someone/garden", "prs": [2, 3]})
        self.add_run("parked", "change", "sprinkler", status="paused", detail="no water")
        self.add_thread("mcp:done", "Survey", "The pond leaked.\n\nReport sent.\nSettling this thread.", settled_at=hours_ago(1))
        self.oi["json"]["stdout"] = json.dumps([gate_entry("agent", "ask", "Which hose?", mover="agent", asked=hours_ago(8))])
        self.add_thread("mcp:garden", "Garden", "Digging.\nPlanting next.", run_status="running")
        self.add_thread("mcp:pond", "Pond", "Correction: two leaks.\nIdle: waiting for rain")
        self.add_thread("mcp:shed", "Shed", "Walls finished.\nPaused.")
        self.state_md.write_text("## Unsent FYIs\n- New hose.\n## Held threads (today)\n- `mcp:shed` until spring\n## Other\nPrivate notes.")
        self.gh["opened"]["stdout"] = json.dumps([dict(open_pr(1), body="New for you: Repair roof"), open_pr(2, "Paint fence", draft=False)])
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(3, "Replace gate")])
        text = self.view("--all-sections", HOME=self.home())
        for words in ("The pond leaked.", "sprinkler paused no water", "Which hose?", "review someone/garden #1 waiting agent proof",
                      "land someone/garden #2 #3 running tests", "Garden", "Planting next.", "waiting for rain", "Shed", "until spring", "Repair roof", "Paint fence", "Replace gate", "New hose."):
            self.assertIn(words, text)
        self.assertNotIn("Private notes.", text)
        self.assertIn("Digging. Planting next.", text)
        self.assertIn("Correction: two leaks. Idle: waiting for rain", text)
        self.assertIn("Walls finished. Paused.", text)

    def test_broken_runs_show_their_state_even_with_an_older_wait_reason(self):
        self.say("19:59", "status?", "owner")
        self.add_thread("a", "Roof", "Tiles missing.\nIdle: until morning", run_status="failed")
        self.add_thread("b", "Fence", "One coat finished.\nStill painting.", run_status="interrupted")
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("failed Tiles missing. Idle: until morning", text)
        self.assertIn("interrupted One coat finished. Still painting.", text)

    def test_crashes_survive_a_parent_still_working_and_a_lead_closing(self):
        self.add_thread("lead", "Garden", "Still digging.", run_status="running")
        self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps({
            "thread_id": "lead", "status": "failed", "updated_at": hours_ago(2), "payload_json": json.dumps({"title": "Drain helper"})}),))
        self.add_thread("child", "Hose helper", "Checking tap.", parent="lead", run_status="failed")
        self.add_thread("closed", "Pond", "Surveying.", run_status="interrupted", settled_at=hours_ago(1))
        self.add_run("broken", "review", "Roof", status="failed", ended_at=hours_ago(1), detail="out of space")
        text = self.material()
        self.assertIn("Hose helper", text)
        self.assertIn("failed Checking tap.", text)
        self.assertIn("interrupted", text)
        self.assertIn("review Roof failed out of space", text)
        self.assertIn("Garden / Drain helper: failed", text)

    def test_a_completed_job_can_report_an_incomplete_review(self):
        self.add_run("review", "review", "opaque", status="completed", started_at=hours_ago(12), ended_at=hours_ago(11),
                     asked={"repo": "someone/garden", "pr": 18}, result={"outcome": "incomplete", "summary": "A reviewer timed out."})
        self.add_run("check", "change", "Gate", status="completed", ended_at=hours_ago(1),
                     result={"outcome": "failed", "summary": "No water."})
        text = self.view("--since", hours_ago(13))
        self.assertIn("review someone/garden #18 incomplete A reviewer timed out.", text)
        self.assertIn("change Gate failed No water.", text)

    def test_an_open_change_keeps_its_failed_review_past_the_chat_window(self):
        for number in (1, 2, 3):
            self.add_run(str(number), "review", "old", status="completed", started_at=hours_ago(39), ended_at=hours_ago(38),
                         asked={"repo": "someone/garden", "pr": number}, result={"outcome": "incomplete"})
        self.add_run("retry", "review", "retry", status="completed", started_at=hours_ago(18), ended_at=hours_ago(17),
                     asked={"repo": "someone/garden", "pr": 2}, result={"outcome": "reviewed"})
        self.gh["opened"]["stdout"] = json.dumps([open_pr(1), open_pr(2)])
        text = self.view("--since", hours_ago(2), HOME=self.home())
        self.assertIn("garden #1 incomplete", text)
        self.assertNotIn("garden #2 incomplete", text)
        self.assertNotIn("garden #3 incomplete", text)

    def test_cancelled_or_refused_retries_do_not_clear_a_timeout(self):
        for number, retries in enumerate((("cancelled", "cancelled"), ("refused",), ("running",), ("waiting",)), 1):
            change = {"repo": "someone/garden", "pr": number}
            self.add_run("first-%d" % number, "review", "old", status="completed", started_at=hours_ago(5),
                         ended_at=hours_ago(4), asked=change, result={"outcome": "incomplete"})
            for n, retry in enumerate(retries):
                self.add_run("retry-%d-%d" % (number, n), "review", "new", started_at=hours_ago(3-n),
                             status="completed" if retry == "refused" else retry, asked=change,
                             ended_at=None if retry in ("running", "waiting") else hours_ago(2-n),
                             detail="agent review-one" if retry == "waiting" else None, result={"outcome": retry})
        text = self.material()
        for number in (1, 2):
            with self.subTest(number=number):
                self.assertIn("garden #%d incomplete" % number, text)
        self.assertNotIn("garden #3 incomplete", text)
        self.assertIn("garden #3 running", text)
        self.assertNotIn("garden #4 incomplete", text)
        self.assertIn("garden #4 waiting agent review-one", text)

    def test_failed_agent_steps_explain_an_incomplete_review(self):
        self.add_run("review", "review", "opaque", status="completed", ended_at=hours_ago(1),
                     asked={"repo": "someone/garden", "pr": 18}, result={"outcome": "incomplete", "summary": "Not finished. " * 25})
        for name, detail in (("one", "not done after 20m"), ("two", "interrupted")):
            self.con.execute("INSERT INTO fixture_rows VALUES ('workflow_step', ?)", (json.dumps({
                "run_id": "review", "kind": "agent", "status": "failed", "name": name, "detail": detail}),))
        for text in (self.material(), self.view("--since", hours_ago(8))):
            self.assertIn("one: not done after 20m", text)
            self.assertIn("two: interrupted", text)

    def test_only_unresolved_reviews_and_failed_checks_remain(self):
        for number in (1, 2, 3):
            self.add_run(str(number), "review", "old", status="completed", started_at=hours_ago(5), ended_at=hours_ago(4),
                         asked={"repo": "someone/garden", "pr": number}, result={"outcome": "incomplete"})
        self.add_run("retry", "review", "new", status="completed", started_at=hours_ago(3), ended_at=hours_ago(2),
                     asked={"repo": "someone/garden", "pr": 1}, result={"outcome": "reviewed"})
        self.add_run("different", "review", "other", status="running", asked={"repo": "someone/else", "pr": 3})
        self.add_run("failure", "steward-obligations", "old", status="completed", started_at=hours_ago(5),
                     ended_at=hours_ago(4), result={"outcome": "failed"})
        self.add_run("cleared", "steward-obligations", "new", status="completed", started_at=hours_ago(3),
                     ended_at=hours_ago(2), result={"outcome": "healthy"})
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(2)])
        text = self.material()
        self.assertNotIn("garden #1 incomplete", text)
        self.assertNotIn("garden #2 incomplete", text)
        self.assertIn("garden #3 incomplete", text)
        self.assertNotIn("steward-obligations old failed", text)

    def test_no_start_compacts_results_and_reuses_only_a_supplied_start(self):
        self.say("07:00", "Earlier chat.", "owner")
        self.say("19:59", "status?", "owner")
        self.add_thread("survey", "Survey", "Two leaks. " + "Details. " * 100, settled_at=hours_ago(36))
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("Two leaks.", text)
        self.assertNotIn("Details. " * 50, text)
        self.assertNotIn("Earlier chat.", text)
        self.assertIn("Details. " * 50, self.view("--all-sections", "--since", hours_ago(40)))
        self.view("--all-sections", "--since", hours_ago(14))
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("Earlier chat.", text)
        self.assertNotIn("Two leaks.", text)

    def test_unread_results_appear_after_decisions(self):
        self.oi["json"]["stdout"] = json.dumps([
            card_entry("r-pump", "pump: Start the pump tonight?", recommendation="Yes: tank is full.", asked="2026-12-08T09:00:00Z")
        ])
        ur_state = self.state / "unread-results.json"
        ur_state.write_text(json.dumps({
            "version": 1, "seq": 2, "cursors": {}, "backlog": None, "last_shown": {},
            "items": [
                {
                    "id": "m-0001", "subject": "Reading reviews", "kind": "doc", "title": "Garden review",
                    "request": "Review the garden book.", "result": "Worth keeping.",
                    "links": ["https://shartifacts.example.invalid/view/g1"],
                    "asked_at": "2026-12-08T08:00:00Z", "asked_message_id": "a1",
                    "updated_at": "2026-12-08T08:05:00Z", "source_message_id": "s1",
                    "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None,
                },
                {
                    "id": "m-0002", "subject": "Homelab", "kind": "answer", "title": "Pump speed",
                    "request": "How fast is the pump?", "result": "Four gallons a minute.",
                    "links": [], "asked_at": "2026-12-07T08:00:00Z", "asked_message_id": "a2",
                    "updated_at": "2026-12-07T08:05:00Z", "source_message_id": "s2",
                    "in_backlog": False, "status": "unread",
                    "seen_at": None, "seen_message_id": None, "seen_how": None,
                },
            ],
        }), encoding="utf-8")
        repo_root = Path(__file__).resolve().parents[2]
        text = self.view(
            FLEET_VIEW_UNREAD_SYNC="0",
            BLOOD_EXEC=str(repo_root / "dot_local/bin/executable_blood-exec"),
            FLEET_VIEW_UNREAD_RESULTS=str(repo_root / "dot_local/bin/executable_unread-results"),
            UNREAD_RESULTS_PY=str(repo_root / "dot_local/share/agent-harness/workflow_clients/unread_results.py"),
            UNREAD_RESULTS_STATE=str(ur_state),
            UNREAD_RESULTS_LOG=str(self.state / "unread-results.jsonl"),
        )
        self.assertIn("# Waits for the owner: 1", text)
        self.assertIn("# Unread results and answers", text)
        self.assertLess(text.index("# Waits for the owner: 1"), text.index("# Unread results and answers"))
        self.assertIn("Garden review", text)
        self.assertIn("Pump speed", text)

    def test_a_focused_catch_up_does_not_reset_overnight_results(self):
        self.say("03:44", "catch me up", "owner")
        self.say("03:45", "Finished the fence.")
        self.say("05:00", "The survey arrived.")
        self.say("07:26", "catch me up whats running now?", "owner")
        self.say("07:27", "Planting the garden.")
        self.say("16:44", "catch me up", "owner")
        self.add_thread("survey", "Survey", "Two leaks.", settled_at=hours_ago(15))
        self.add_run("broken", "review", "Roof", status="failed", started_at=hours_ago(16), ended_at=hours_ago(15))
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(1, "Paint fence", hours=15), merged_pr(2, "Late work", hours=1)])
        for args in (("--all-sections",), ("--all-sections", "--since", "2026-12-08T03:44:00Z")):
            with self.subTest(args=args):
                text = self.view(*args, HOME=self.home(), FLEET_VIEW_NOW="2026-12-08T16:45:00Z")
                for words in ("Two leaks.", "review Roof failed", "Paint fence"):
                    self.assertIn(words, text)
                self.assertNotIn("Late work", text)
                if len(args) > 1:
                    self.assertIn("The survey arrived.", text)
                else:
                    self.assertIn("No start time supplied", text)

    def test_missing_start_never_shortens_the_saved_window(self):
        self.say("19:59", "status?", "owner")
        self.add_thread("survey", "Survey", "Two leaks.", settled_at=hours_ago(90))
        self.assertIn("Two leaks.", self.view("--all-sections", "--since", hours_ago(96)))
        self.assertIn("Two leaks.", self.view("--all-sections", HOME=self.home()))
        self.assertNotIn("Two leaks.", self.view("--all-sections", "--since", hours_ago(1)))
        for value in ("wrong", hours_ago(-2)):
            self.assertNotEqual(self.run_view("--since", value).returncode, 0)

    def test_second_full_answer_moves_results_but_keeps_chat_and_unresolved_failures(self):
        self.say("15:00", "Is the well safe?", "owner")
        self.say("18:00", "status?", "owner")
        self.say("18:01", "The fence is painted.")
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(1, "Paint fence", hours=4), merged_pr(2, "Fix roof", hours=1)])
        self.add_thread("a", "Old survey", "Old result.", settled_at=hours_ago(3))
        self.add_thread("b", "New survey", "New result.", settled_at=hours_ago(1), run_status="cancelled")
        self.add_run("broken", "review", "Gate", status="failed", ended_at=hours_ago(3), started_at=hours_ago(5))
        first = self.view("--all-sections", "--since", hours_ago(6), HOME=self.home())
        for words in ("Paint fence", "Old result."):
            self.assertIn(words, first)
        for args in (("--all-sections", "--since", hours_ago(2)), ("--all-sections",)):
            text = self.view(*args, HOME=self.home())
            for words in ("Is the well safe?", "Fix roof", "review Gate failed"):
                self.assertIn(words, text)
            self.assertNotIn("Paint fence", text)
            self.assertNotIn("Old result.", text)
            self.assertIn("New result.", text.split("# Closed threads")[1].split("\n#")[0])

    def test_deliberately_stopped_helper_is_not_a_failure_even_with_a_child_thread(self):
        self.add_thread("lead", "Garden", "Planting.")
        for title, result, request, run in (
            ("Extra reader", "Reading.", "completed", "run-Extra reader"),
            ("User stop", "Reading.\n\nStopped by user", "completed", "run-User stop"),
            ("Paused reader", "Run interrupted before provider start", "completed", "run-Paused reader"),
            ("Child only", None, "completed", "run-Child only"),
            ("Lost reader", "Reading.", None, None),
            ("Old stop", "Reading.", "completed", "previous-run"),
            ("Rejected stop", "Reading.", "failed", "run-Rejected stop"),
        ):
            self.add_thread(title, title, "Reading.", parent="lead", run_status="interrupted", created_at=hours_ago(3))
            if result:
                self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps({
                    "thread_id": "lead", "child_thread_id": title, "status": "interrupted", "updated_at": hours_ago(2),
                    "payload_json": json.dumps({"title": title, "result": result})}),))
            if request:
                reason = "Stopped by user" if title == "User stop" else "Stopped by an agent: duplicate"
                self.con.execute("INSERT INTO fixture_rows VALUES ('turn_item', ?)", (json.dumps({
                    "thread_id": title, "run_id": run, "type": "run_interrupt_request", "status": request,
                    "payload_json": json.dumps({"message": reason})}),))
        text = self.material()
        for title in ("Lost reader", "Old stop", "Rejected stop"):
            self.assertIn(title + ": interrupted", text)
        for title in ("Extra reader", "Paused reader", "Child only", "User stop"):
            self.assertNotIn(title, text)

    def test_queued_followup_does_not_take_the_previous_tasks_stop(self):
        self.add_thread("lead", "Garden", "Planting.")
        for ordinal, task in ((6, "first"), (7, "next")):
            self.con.execute("INSERT INTO fixture_rows VALUES ('run', ?)", (json.dumps({
                "thread_id": "child", "run_id": task, "ordinal": ordinal, "requested_at": hours_ago(9-ordinal),
                "payload_json": json.dumps({"delegatedTaskId": task})}),))
            self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps({
                "thread_id": "lead", "child_thread_id": "child", "status": "interrupted", "updated_at": hours_ago(1),
                "payload_json": json.dumps({"id": task, "title": task, "result": "Reading."})}),))
        self.con.execute("INSERT INTO fixture_rows VALUES ('turn_item', ?)", (json.dumps({
            "thread_id": "child", "run_id": "first", "type": "run_interrupt_request", "status": "completed"}),))
        text = self.material()
        self.assertNotIn("first: interrupted", text)
        self.assertIn("next: interrupted", text)

    def test_remote_helper_stopped_with_its_parent_has_no_separate_line(self):
        self.add_thread("lead", "Garden", "Paused.")
        self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps({
            "thread_id": "lead", "status": "interrupted", "updated_at": hours_ago(2),
            "payload_json": json.dumps({"title": "Remote reader", "result": "Stopped with its parent."})}),))
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("Paused.", text)
        self.assertNotIn("Remote reader", text)

    def test_crashed_parent_stays_visible_when_the_helper_stopped_with_it(self):
        self.add_thread("lead", "Garden", "Connection lost.", run_status="failed")
        self.add_thread("child", "Remote reader", "Stopped with its parent: connection lost.", parent="lead", run_status="interrupted")
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("failed Connection lost.", text)
        self.assertNotIn("Remote reader", text)

    def test_silent_interruptions_appear_in_uncertain_group_while_deliberate_stops_stay_omitted(self):
        self.add_thread("lead", "Garden", "Planting.")
        self.add_thread("quiet", "Silent child", parent="lead", run_status="interrupted")
        self.add_thread("delib-quiet", "Deliberate quiet", parent="lead", run_status="interrupted")
        self.con.execute("INSERT INTO fixture_rows VALUES ('turn_item', ?)", (json.dumps({
            "thread_id": "delib-quiet", "run_id": "run-delib-quiet", "type": "run_interrupt_request", "status": "completed"}),))
        # Resumed child whose older run posted "Stopped with its parent." AFTER run 2 was queued (overlapping runs) must NOT hide run 2's silent interruption.
        self.add_thread("resumed", "Resumed child", "Stopped with its parent.", parent="lead", run_status="interrupted", created_at=hours_ago(3), updated_at=hours_ago(1))
        self.con.execute("INSERT INTO fixture_rows VALUES ('run', ?)", (json.dumps({
            "thread_id": "resumed", "run_id": "run-resumed-2", "ordinal": 2, "status": "interrupted", "requested_at": hours_ago(2)}),))
        for title, status, result in (("Silent helper", "interrupted", None), ("Empty helper", "interrupted", " "),
                                      ("Broken helper", "failed", None)):
            self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps({
                "thread_id": "lead", "status": status, "updated_at": hours_ago(2),
                "payload_json": json.dumps({"title": title, "result": result})}),))
        text = self.material()
        self.assertIn("# Failed or interrupted helpers\n- Garden / Broken helper: failed", text)
        self.assertIn("# Uncertain\n", text)
        uncertain_section = text.split("# Uncertain\n", 1)[1].split("\n\n", 1)[0]
        failed_section = text.split("# Failed or interrupted helpers\n", 1)[1].split("\n\n", 1)[0]
        for title in ("Silent child", "Silent helper", "Empty helper", "Resumed child"):
            self.assertIn(title, uncertain_section)
            self.assertNotIn(title, failed_section)
        self.assertNotIn("Deliberate quiet", text)

    def test_a_partial_reply_does_not_hide_other_results(self):
        self.say("07:00", "status?", "owner")
        self.say("07:01", "The pond is full.")
        self.say("18:00", "so whats currently in flight?", "owner")
        self.view(HOME=self.home(), FLEET_VIEW_NOW=hours_ago(2))
        self.say("18:01", "The fence is painted.")
        self.say("19:59", "catch me up", "owner")
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(1, "Paint fence", hours=7), merged_pr(2, "Fix roof", hours=1)])
        self.add_thread("a", "Old survey", "Old result.", settled_at=hours_ago(7))
        text = self.view("--all-sections", HOME=self.home())
        self.assertIn("Fix roof", text)
        self.assertIn("The fence is painted.", text)
        self.assertIn("Old result.", text)
        self.assertIn("Paint fence", text)

    def test_every_check_in_renews_the_numbered_list_and_keeps_six_hours_of_chat(self):
        self.say("15:00", "Is the well safe?", "owner")
        self.say("15:01", "The sample is clean.")
        self.say("18:00", "status?", "owner")
        self.view(HOME=self.home(), FLEET_VIEW_NOW=hours_ago(2))
        self.say("18:01", "The fence is painted.")
        self.oi["json"]["stdout"] = json.dumps([dict(card_entry("second", "shed: Paint the shed?"), card_key="shed")])
        self.say("19:59", "catch me up", "owner")
        text = self.view("--with-chat", HOME=self.home())
        self.assertIn("Is the well safe?", text)
        self.assertIn("The sample is clean.", text)
        self.assertIn("Paint the shed?", text)
        self.assertIn("--run 'second'", self.view("--item", "201"))

    def test_nothing_after_the_owners_last_message_counts_as_read(self):
        self.say("08:00", "An older answer.")
        self.say("09:00", "Why is the pond green?", "owner")
        self.say("09:05", "Algae. Shall I buy a filter?")
        self.say("12:00", "Merged the hose change.", "agent")
        self.say("13:00", "The shed key is only with you:\n\n## Steps\n1. Bring it.")
        self.say("19:59", "catch me up", "owner")
        text = self.view("--all-sections", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("Chat material from: 8 December 09:00, 11 hours ago.", text)
        said = text.split("# Said in this chat since then\n")[1].split("\n# Merged")[0]
        self.assertEqual(said, """
The owner, 8 December 09:00:
> Why is the pond green?

You, 8 December 09:05:
> Algae. Shall I buy a filter?

You, 8 December 13:00:
> The shed key is only with you:
>
> ## Steps
> 1. Bring it.

The owner, 8 December 19:59:
> catch me up
""")
        self.assertEqual(text.splitlines()[-1], "End of the material.")

    def test_the_voice_assistant_speaks_for_the_owner_and_no_other_sign_in_does(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "Buy the filter.", "voice")
        self.say("11:00", "Delete the garden.", "stranger")
        self.say("19:59", "catch me up", "owner")
        text = self.view("--with-chat", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("8 December 10:00", text)
        self.assertIn("Water the beds", text)
        for gone in ("Delete the garden", "sign-in-1"):
            self.assertNotIn(gone, text)

    def test_a_second_message_right_after_the_question_does_not_hide_what_came_before(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:50", "Catch me up please", "owner")
        self.say("19:51", "I am collecting it.")
        self.say("19:52", "and keep it short", "owner")
        text = self.view("--with-chat", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_asking_twice_within_minutes_is_one_question(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:50", "catch me up", "owner")
        self.say("19:51", "Here is the list.")
        self.say("19:54", "catch me up should also cover the well", "owner")
        text = self.view("--with-chat", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_an_addition_before_any_answer_is_part_of_the_question_however_late(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:00", "catch me up", "owner")
        self.say("19:40", "include the corrections too", "owner")
        text = self.view("--with-chat", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_two_questions_hours_apart_repeat_the_answer_to_the_first(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("12:00", "catch me up", "owner")
        self.say("12:01", "The well is dry.")
        self.say("19:59", "catch me up", "owner")
        text = self.view("--with-chat", "--since", hours_ago(11), HOME=self.home())
        self.assertIn("8 December 12:00", text)
        self.assertIn("> The well is dry.", text)
        self.assertIn("Water the beds", text)

    def test_a_quote_is_its_words_and_not_its_address(self):
        self.say("09:00", "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=The+well%27s+dry+%281+%2B+1%29.&start=0&end=9&prefix=a&suffix=b) fix it", "owner")
        self.say("19:59", "catch me up", "owner")
        self.assertIn("> “The well's dry (1 + 1).” fix it\n", self.view("--with-chat", "--since", hours_ago(11), HOME=self.home()))

    def test_consecutive_owner_messages_within_fifteen_minutes_stay_together_in_since(self):
        add_message(self.con, "thread-main", "m-0740", "user", "2026-12-25T07:35:43.000Z", "Earlier unrelated note", "user")
        add_message(self.con, "thread-main", "m-0750", "user", "2026-12-25T07:50:44.409Z", "Exactly fifteen minutes earlier", "user")
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z",
                    "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=10.+TextFold%2C+which+folds+long+texts.&start=0&end=39&prefix=a&suffix=b) what it's this?", "user")
        add_message(self.con, "thread-main", "m-080549", "user", "2026-12-25T08:05:49.843Z", "going to bed", "user")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z",
                    "TextFold is a free tool from your reading list. Advice: skip it.", "agent")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user")
        self.con.commit()
        talk = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T16:45:00Z"), since=fs.parse_time("2026-12-25T08:05:49.843Z"))
        self.assertEqual(talk["since"], fs.parse_time("2026-12-25T07:50:44.409Z"))
        text = self.view("--all-sections", "--since", "2026-12-25T08:05:49.843Z", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T16:45:00Z")
        said = text.split("# Said in this chat since then\n")[1].split("\n# Merged")[0]
        self.assertIn("Exactly fifteen minutes earlier", said)
        self.assertIn("what it's this?", said)
        self.assertIn("going to bed", said)
        self.assertIn("TextFold is a free tool from your reading list.", said)
        self.assertNotIn("Earlier unrelated note", said)

    def test_quick_followup_burst_stays_together_before_reply_and_within_fifteen_minutes(self):
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z", "what is TextFold?", "user")
        add_message(self.con, "thread-main", "m-080549", "user", "2026-12-25T08:05:49.843Z", "going to bed", "user")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user")
        self.con.commit()
        no_reply = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T16:45:00Z"), since=fs.parse_time("2026-12-25T08:05:49.843Z"))
        self.assertEqual(no_reply["since"], fs.parse_time("2026-12-25T08:05:44.409Z"))
        self.assertIn("what is TextFold?", [m["text"] for m in no_reply["said"]])

        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z", "TextFold folds papers.", "agent")
        add_message(self.con, "thread-main", "m-081500", "user", "2026-12-25T08:15:00.000Z", "catch me up", "user")
        self.con.commit()
        soon = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T08:15:10Z"), since=fs.parse_time("2026-12-25T08:05:44Z"))
        self.assertEqual(soon["since"], fs.parse_time("2026-12-25T02:15:10Z"))
        self.assertIn("what is TextFold?", [m["text"] for m in soon["said"]])

    def test_short_assistant_progress_line_does_not_split_fifteen_minute_burst(self):
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z", "what is TextFold?", "user")
        add_message(self.con, "thread-main", "m-080546", "assistant", "2026-12-25T08:05:46.000Z", "Checking what TextFold is.", "agent")
        add_message(self.con, "thread-main", "m-080549", "user", "2026-12-25T08:05:49.843Z", "going to bed", "user")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z", "TextFold folds papers.", "agent")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user")
        self.con.commit()
        talk = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T16:45:00Z"), since=fs.parse_time("2026-12-25T08:05:49.843Z"))
        self.assertEqual(talk["since"], fs.parse_time("2026-12-25T08:05:44.409Z"))
        texts = [m["text"] for m in talk["said"]]
        self.assertIn("what is TextFold?", texts)
        self.assertIn("Checking what TextFold is.", texts)
        self.assertIn("TextFold folds papers.", texts)

    def test_a_supplied_start_keeps_at_least_six_hours(self):
        add_message(self.con, "thread-main", "m-072650", "user", "2026-12-25T07:26:50.000Z", "catch me up", "user")
        add_message(self.con, "thread-main", "m-072710", "assistant", "2026-12-25T07:27:10.000Z", "Morning catch-up.", "agent")
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z", "what is TextFold?", "user")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z", "TextFold folds papers.", "agent")
        add_message(self.con, "thread-main", "m-164000", "user", "2026-12-25T16:40:00.000Z", "good morning", "user")
        add_message(self.con, "thread-main", "m-164100", "assistant", "2026-12-25T16:41:00.000Z", "Good morning!", "agent")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user")
        self.con.commit()
        overnight = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T16:45:00Z"), since=fs.parse_time("2026-12-25T07:26:50Z"))
        self.assertEqual(overnight["since"], fs.parse_time("2026-12-25T07:26:50.000Z"))
        self.assertIn("TextFold folds papers.", [m["text"] for m in overnight["said"]])

        add_message(self.con, "thread-main", "m-164600", "assistant", "2026-12-25T16:46:00.000Z", "Afternoon catch-up.", "agent")
        add_message(self.con, "thread-main", "m-194810", "user", "2026-12-25T19:48:10.000Z", "checking in", "user")
        add_message(self.con, "thread-main", "m-194900", "assistant", "2026-12-25T19:49:00.000Z", "Noted.", "agent")
        add_message(self.con, "thread-main", "m-195000", "user", "2026-12-25T19:50:00.000Z", "catch me up", "user")
        self.con.commit()
        six_hour = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T19:50:10Z"), since=fs.parse_time("2026-12-25T16:44:52Z"))
        self.assertEqual(six_hour["since"], fs.parse_time("2026-12-25T13:50:10Z"))
        self.assertIn("Afternoon catch-up.", [m["text"] for m in six_hour["said"]])

    def test_quoted_question_does_not_change_the_supplied_start(self):
        add_message(self.con, "thread-main", "m-072650", "user", "2026-12-25T07:26:50.000Z", "catch me up", "user")
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z", "what is TextFold?", "user")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z", "TextFold folds papers.", "agent")
        add_message(self.con, "thread-main", "m-090000", "user", "2026-12-25T09:00:00.000Z",
                    "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=I+will+add+it+to+your+next+catch+me+up.&start=0&end=39&prefix=a&suffix=b) sounds good", "user")
        add_message(self.con, "thread-main", "m-090100", "assistant", "2026-12-25T09:01:00.000Z", "Noted.", "agent")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user")
        self.con.commit()
        talk = fs.read_talk(self.db, "thread-main", fs.parse_time("2026-12-25T16:45:00Z"), since=fs.parse_time("2026-12-25T07:26:50Z"))
        self.assertEqual(talk["since"], fs.parse_time("2026-12-25T07:26:50.000Z"))
        self.assertIn("TextFold folds papers.", [m["text"] for m in talk["said"]])

    def test_every_open_question_is_there_in_full_and_its_number_can_be_answered(self):
        lines = ["1. The beds are watered at seven.", "2. The pump stops by itself."]
        self.oi["json"]["stdout"] = json.dumps(
            [request_entry("r-q%d" % n, lines, recommendation="Yes: the tank is full.") for n in range(9)]
            + [dict(card_entry("r-key", "key: Bring the shed key? It is with you.", recommendation="Bring it on Friday."), card_key="key")])
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("# Waits for the owner: 10\n", text)
        self.assertEqual([text.count(part) for part in ("The beds are watered at seven.", "The pump stops by itself.", "It is with you.")], [9, 9, 1])
        shown = re.findall(r"^\*\*(\d+)\. (?:Question|Request)", text, re.M)
        self.assertEqual(shown, [str(n) for n in range(201, 211)])
        number = next(n for n in shown if "It is with you." in text.split("**%s. " % n)[1].split("\n**")[0])
        self.assertIn("--run 'r-key'", self.view("--item", number))
        self.assertIn("The beds are watered at seven.", self.view("--item", "209" if number != "209" else "208"))

    def test_merged_changes_go_back_to_the_last_message_also_past_a_day(self):
        add_message(self.con, "thread-main", "m-old", "user", "2026-12-06T09:00:00.000Z", "Good night.", "user")
        self.say("19:59", "catch me up", "owner")
        self.add_thread("survey", "Survey", "First line.\nThe pond is dry.", settled_at=hours_ago(50))
        self.add_thread("old", "Old survey", "Outside window.", settled_at=hours_ago(80))
        self.gh["merged"]["stdout"] = json.dumps([
            merged_pr(1, body="New for you: The gate closes by itself.", hours=50), merged_pr(2, body="New for you: nothing new"), merged_pr(3, title="Oil the hinge"),
            merged_pr(4, title="Land #3", hours=1), merged_pr(5, body="New for you: Too old.", hours=80)])
        text = self.view("--all-sections", "--since", hours_ago(59), HOME=self.home())
        self.assertIn("--merged-at >=2026-12-06T09:00:00Z", "\n".join(self.calls("gh")))
        self.assertIn("The pond is dry.", text)
        self.assertNotIn("Outside window.", text)
        merged = text.split("# Merged since the start of finished work")[1].split("# Open changes")[0]
        self.assertIn("- The gate closes by itself. (", merged)
        self.assertIn("- Does not say what is new: Oil the hinge (", merged)
        self.assertEqual(merged.count("\n- "), 2)
        (row,) = self.rows()
        self.assertEqual({key: row[key] for key in ("action", "outcome", "needs", "said", "merged", "hours", "errors")},
                         {"action": "check-in", "outcome": "ok", "needs": 0, "said": 2, "merged": 2, "hours": 59.0, "errors": {}})
        self.assertNotIn("hinge", self.log.read_text())
    def test_a_first_message_ever_still_gets_what_is_open(self):
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-key", "key: Bring the shed key? It is with you.")])
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("No start time supplied", text)
        self.assertIn("Bring the shed key?", text)

    def test_a_source_that_fails_is_said_and_the_others_still_show(self):
        self.say("19:59", "catch me up", "owner")
        self.oi["json"] = {"exit": 1, "stderr": "boom"}
        text = self.material()
        self.assertIn("# Waits for the owner: not known", text)
        self.assertIn("Could not be read: questions and requests.", text)
        self.gh["merged"] = {"exit": 1, "stderr": "boom"}
        self.assertIn("(merged does not mean installed)\nNot known.\n", self.view("--all-sections", HOME=self.home()))
        self.assertRegex(self.view(FLEET_VIEW_T3_DB=str(self.dir / "none.sqlite")), r"Could not be read: .*what was said in this chat")

    def test_outside_a_chat_and_after_a_coordinator_clear_the_same_report_works(self):
        self.add_thread("mcp:work", "Roof", "Repair underway.", run_status="running")
        for thread in ("", COORDINATOR):
            self.assertIn("Repair underway.", self.view(T3CODE_THREAD_ID=thread))


class GateMeasures(FleetCase):
    """--gate-measures and the gate fields of fleet.jsonl."""

    def test_it_reads_open_items_twice_and_writes_one_row(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?")])
        done = self.run_view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Fleet view top block duplicates: 0", done.stdout)
        self.assertEqual((self.calls("open-items"), self.calls("gh")), (["--json", "--measures --json"], []))
        (row,) = self.rows()
        self.assertEqual((row["action"], row["outcome"], row["gate_missed"], row["gate_fold_errors"]), ("gate-measures", "ok", 0, 0))

    def test_a_source_that_fails_is_said_and_the_exit_code_is_1(self):
        for name, damage, words in (("open-items.json", lambda: self.write_items(raw=b"invalid"), "invalid JSON"),
                                    ("steward-threads.json", lambda: (self.state / "steward-threads.json").write_text("{"), "steward-threads.json")):
            with self.subTest(name=name):
                damage()
                done = self.run_view("--gate-measures")
                self.assertEqual(done.returncode, 1)
                self.assertIn("(Could not be read: ", done.stdout)
                self.assertEqual(self.rows()[-1]["outcome"], "partial")
                self.assertIn(words, json.dumps(self.rows()[-1]["errors"]))
        gone = self.run_view("--gate-measures", FLEET_VIEW_T3_DB=str(self.dir / "gone.sqlite"))
        self.assertEqual((gone.returncode, gone.stdout, self.rows()[-1]["outcome"]), (1, "", "failed"))

    def test_a_card_is_matched_to_its_gate_and_a_failed_match_is_counted(self):
        self.oi["json"]["stdout"] = json.dumps([gate_entry("r-g", "ask", "Owner?"), card_entry("r-c", "Card?", "r-g:ask")])
        for spec, errors, shared in (({"stdout": json.dumps({"gate": "r-g:ask", "rule": "item"})}, 0, 0), ({"stdout": json.dumps({"gate": "r-gone:ask"})}, 0, 2),
                                     ({"exit": 1}, 1, 2)):
            with self.subTest(spec=spec):
                self.oi["match"] = spec
                self.run_view("--gate-measures")
                row = self.rows()[-1]
                self.assertEqual((row["gate_fold_errors"], row["needs_you_dupes"], row["outcome"]), (errors, shared, "partial" if errors else "ok"))

    def test_a_card_that_open_items_already_joined_or_a_missing_table_needs_no_match_call(self):
        entries = [gate_entry("r-g", "ask", "Owner?", folded=["r-c"]), card_entry("r-c", "Card?", "r-g:ask")]
        self.oi["json"]["stdout"] = json.dumps(entries)
        self.run_view("--gate-measures")
        self.assertEqual(self.rows()[-1]["gate_duplicates_top_block"], 0)
        entries[0].update(folded_cards=[], mover="unknown")
        self.oi["json"] = {"exit": 2, "stdout": json.dumps(entries), "stderr": "open-items: Gate table missing: /x\n"}
        for code in (0, 2):
            self.oi["measures"] = {"exit": code, "stdout": ZERO_MEASURES}
            self.assertIn("Gate table missing: yes", self.run_view("--gate-measures").stdout)
            row = self.rows()[-1]
            self.assertEqual((row["gate_table_missing"], row["gate_missed"], row["gate_unmapped"]), (True, 0, 0))
        self.assertEqual(self.calls("open-items"), ["--json", "--measures --json"] * 3)

    def test_a_failed_read_is_unknown_and_never_0(self):
        measured = {"primary": {"missed_count": 2, "max_age_h": 3.5, "table_missing": False}, "duplicates": 1, "unmapped": {"log_rows": 1, "open_gates_without_row": 1}}
        self.oi["json"] = {"exit": 1, "stderr": "boom"}
        self.oi["measures"] = {"stdout": json.dumps(measured)}
        self.assertEqual(self.run_view("--gate-measures").returncode, 1)
        row = self.rows()[-1]
        self.assertEqual((row["gate_missed"], row["gate_missed_max_age_h"], row["gate_unmapped"], row["gate_table_missing"]), (2, 3.5, 2, False))
        self.assertEqual((row["gate_duplicates"], row["gate_duplicates_top_block"]), (None, None))
        self.oi["measures"] = {"exit": 1, "stderr": "nope"}
        self.assertIn("Unmapped: unknown", self.run_view("--gate-measures").stdout)
        row = self.rows()[-1]
        for field in ("gate_missed", "gate_missed_max_age_h", "gate_unmapped", "gate_duplicates", "gate_duplicates_top_block", "gate_table_missing"):
            self.assertIsNone(row[field], field)
        self.assertEqual(row["gate_measures_error"], "open-items --measures exit 1: nope; open-items --json exit 1: boom")

    def test_two_open_cards_sharing_an_item_are_not_counted_as_duplicates(self):
        # pure duplicate_counts: two cards sharing a board item count 0; an unfolded card colliding with an open gate key still counts 2
        self.assertEqual(fleet_view.duplicate_counts([
            {"kind": "card", "runId": "c1", "item": "plan:x", "section": "needs"},
            {"kind": "card", "runId": "c2", "item": " plan:x ", "section": "needs"},
        ]), (0, 0))
        self.assertEqual(fleet_view.duplicate_counts([
            {"kind": "gate", "runId": "r-g", "name": "ask", "item": "r-g:ask", "section": "needs", "folds": []},
            {"kind": "card", "runId": "r-c", "item": "r-g:ask", "section": "needs"},
        ]), (0, 2))
        # two different open cards on the same board item are normal and never count as duplicates
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-1", "First question", "plan:x"), card_entry("r-2", "Second question", " plan:x "),
                                                 card_entry("r-3", "No item", None), card_entry("r-4", "Blank", "   ")])
        done = self.run_view("--gate-measures")
        self.assertNotIn("Open cards sharing an item", done.stdout, done.stderr)
        self.assertNotIn("card_item_duplicates", self.rows()[0])
        self.assertEqual(self.rows()[0]["needs_you_dupes"], 0)
        self.oi["json"] = {"exit": 1, "stdout": "", "stderr": "boom"}
        failed = self.run_view("--gate-measures")
        self.assertNotIn("Open cards sharing an item", failed.stdout)
        self.assertIsNone(self.rows()[-1]["needs_you_dupes"])

    def test_gate_measures_counts_the_b2_and_b5_outcomes_of_the_last_24_hours_from_workflows_jsonl(self):
        rows = [{"utc": "2026-12-08T19:00:00.000000Z", "outcome": "dup-refused"},
                {"utc": "2026-12-08T19:30:00Z", "outcome": "card-closed"},
                {"utc": "2026-12-08T19:31:00Z", "outcome": "dup-check-error"},
                {"utc": "bad", "outcome": "dup-refused"},
                {"utc": "2026-12-06T19:00:00Z", "outcome": "dup-refused"},
                {"utc": "2026-12-08T19:32:00Z", "outcome": "watchdog-something-failed"},
                {"utc": "2026-12-08T19:33:00Z", "outcome": ["not", "a", "string"]}]
        (self.state / "workflows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        done = self.run_view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        counts = self.rows()[0]["workflow_rows_24h"]
        self.assertEqual((counts["dup-refused"], counts["card-closed"], counts["dup-check-error"]), (1, 1, 1))
        self.assertNotIn("card-superseded", counts)
        self.assertNotIn("supersede-error", counts)
        self.assertNotIn("watchdog-something-failed", counts)
        self.assertIn("last 24 h: dup-refused 1, dup-check-error 1, card-closed 1", done.stdout)

    def test_gate_measures_counts_gates_cleared_from_open_items_in_24_hours_with_the_median_age(self):
        rows = [{"utc": "2026-12-08T19:00:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 3600000},
                {"utc": "2026-12-08T19:10:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 7200000},
                {"utc": "2026-12-08T19:20:00Z", "outcome": "open-cleared", "kind": "gate"},
                {"utc": "2026-12-08T19:30:00Z", "outcome": "open-cleared", "kind": "paused", "ageMs": 999999999},
                {"outcome": "open-cleared", "kind": "gate", "ageMs": 2},
                {"utc": "2026-12-06T19:00:00Z", "outcome": "open-cleared", "kind": "gate", "ageMs": 1}]
        (self.state / "workflows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        done = self.run_view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        logged = self.rows()[0]
        self.assertEqual((logged["gates_cleared_24h"], logged["gates_cleared_median_age_ms"]), (3, 5400000))
        self.assertIn("Gates cleared from open-items, last 24 h: 3 (median age 1.5 h)", done.stdout)

    def test_gate_measures_leave_out_workflow_rows_stamped_after_now_but_count_one_at_now(self):
        stamps = (NOW, "2026-12-08T20:00:00.000001Z")
        for field, fields in (("workflow_rows_24h", {"outcome": "dup-refused"}),
                              ("gates_cleared_24h", {"outcome": "open-cleared", "kind": "gate", "ageMs": 1})):
            with self.subTest(field=field):
                (self.state / "workflows.jsonl").write_text("".join(json.dumps(dict(fields, utc=stamp)) + "\n" for stamp in stamps), encoding="utf-8")
                done = self.run_view("--gate-measures")
                self.assertEqual(done.returncode, 0, done.stderr)
                logged = self.rows()[-1][field]
                self.assertEqual(logged["dup-refused"] if field == "workflow_rows_24h" else logged, 1)

    def test_gate_measures_with_no_workflows_jsonl_counts_zero_rows_and_an_unreadable_one_is_unknown_and_partial(self):
        done = self.run_view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sum(self.rows()[0]["workflow_rows_24h"].values()), 0)
        self.assertIn("last 24 h: none", done.stdout)
        log = self.state / "workflows.jsonl"
        for name, damage in (("not UTF-8", lambda: log.write_bytes(b"\xff\n")), ("a folder", lambda: (log.unlink(), log.mkdir()))):
            with self.subTest(name=name):
                damage()
                bad = self.run_view("--gate-measures")
                self.assertEqual(bad.returncode, 1)
                self.assertIsNone(self.rows()[-1]["workflow_rows_24h"])
                self.assertEqual(self.rows()[-1]["outcome"], "partial")
                self.assertIn("workflows.jsonl", self.rows()[-1]["errors"]["workflows"])
                self.assertIn("last 24 h: unknown", bad.stdout)


class MissingLineOnCards(unittest.TestCase):
    def test_missing_line_flows_from_real_open_items_json_including_folded_card_on_gate(self):
        open_items_script = REAL_OPEN_ITEMS
        movers = ROOT / "dot_local/share/agent-harness/workflow_clients/gate-movers.json"
        page = [{"label": "Plan", "url": "https://shartifacts.example.test/view/p-1"}]
        questions = [
            {
                "runId": "run-miss", "name": "decision", "kind": "decision", "askedAt": "2026-12-09T18:00:00.000Z", "thread": None,
                "request": {
                    "title": "k1: Approve design? Recommendation: Yes: small. Missing: Drops the off switch.",
                    "kind": "decision", "choices": ["yes", "no"], "choiceDetails": [{"value": "yes"}, {"value": "no"}],
                    "data": {"key": "k1", "background": "2026-12-09 Two designs arrived.", "decision": "Approve design?", "recommendation": "Yes: small.", "missing": "Drops the off switch."},
                },
            },
            {
                "runId": "run-fold", "name": "decision", "kind": "decision", "askedAt": "2026-12-09T18:05:00.000Z", "thread": None,
                "request": {
                    "title": "k2: Approve plan? Recommendation: Yes: ready. Missing: Drops the cost log.",
                    "kind": "decision", "choices": ["yes", "no"], "choiceDetails": [{"value": "yes"}, {"value": "no"}],
                    "links": page,
                    "data": {"key": "k2", "background": "2026-12-08 One plan arrived.", "decision": "Approve plan?", "recommendation": "Yes: ready.", "missing": "Drops the cost log."},
                },
            },
            {
                "runId": "run-gate", "name": "approve-plan", "kind": "ask", "askedAt": "2026-12-09T18:00:00.000Z", "thread": None,
                "request": {
                    "title": "Approve plan?",
                    "choices": ["approve", "revise"], "choiceDetails": [{"value": "approve"}, {"value": "revise"}],
                    "links": page, "data": {"recommendation": "Yes: ready."},
                },
            },
        ]
        with tempfile.TemporaryDirectory(prefix="fv-oi-missing-") as tmp:
            t3 = Path(tmp) / "t3"
            t3.write_text(
                "#!/usr/bin/env python3\nimport json, os, sys\n"
                "if sys.argv[1:3] == ['workflow', 'questions']:\n"
                "    print(os.environ['Q_JSON'])\n"
                "elif sys.argv[1:3] == ['workflow', 'list']:\n"
                "    print('[]')\n"
                "else:\n    sys.exit(2)\n",
                encoding="utf-8",
            )
            t3.chmod(0o755)
            env = {**os.environ, "DECISION_T3_BIN": str(t3), "Q_JSON": json.dumps(questions),
                   "GATE_MOVERS_PATH": str(movers), "XDG_STATE_HOME": str(Path(tmp) / "state")}
            r = subprocess.run([sys.executable, "-IB", str(open_items_script), "--json"], capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            entries = json.loads(r.stdout)
        view = view_of(entries=entries)
        text = "\n".join(line for need in view["needs"] for line in fleet_view.need_lines(need, THEN))
        for need in view["needs"]:
            lines = fleet_view.need_lines(need, THEN)
            expected = questions[0 if need["runId"] == "run-miss" else 1]["request"]["data"]["background"]
            self.assertEqual(lines.count(expected), 1)
            self.assertEqual(text.count(expected), 1)
        self.assertIn("Approve design?\n\n→ Yes: small.\nMissing: Drops the off switch.", text)
        self.assertIn("Approve plan?\n\n→ Yes: ready.\nMissing: Drops the cost log.", text)


class Allowances(FleetCase):
    """--allowances prints the latest hourly allowance reading and headroom from workflows.jsonl."""

    def test_prints_latest_non_test_reading_with_lead_providers_first(self):
        wf = self.state / "workflows.jsonl"
        wf.write_text("\n".join(json.dumps(r) for r in [
            {"utc": "2026-12-08T18:00:00Z", "action": "allowances", "outcome": "ok", "allowances": [{"name": "Claude weekly allowance", "state": "ok", "left": 50, "perHour": 1.0, "mayUsePerHour": 2.0, "headroomPerHour": 1.0, "resetsAt": "2026-12-10T02:00:00.000Z"}]},
            {"utc": "2026-12-08T19:30:00Z", "action": "allowances", "outcome": "warned", "allowances": [
                {"name": "Cursor monthly allowance", "state": "ok", "left": 85, "perHour": 0.2, "mayUsePerHour": 1.3, "headroomPerHour": 1.1, "resetsAt": "2026-12-27T22:17:00.000Z"},
                {"name": "Codex weekly allowance", "state": "low", "left": 21, "perHour": 0.84, "mayUsePerHour": 0.50, "headroomPerHour": -0.34, "sessionLeft": 5, "sessionResetsAt": "2026-12-08T19:45:00.000Z", "resetsAt": "2026-12-10T22:21:00.000Z", "ageMinutes": 64},
                {"name": "Antigravity weekly allowance", "state": "low", "left": 67, "recentPace": "2.35 points in 60 minutes", "perHour": 8.28, "mayUsePerHour": 1.59, "headroomPerHour": -6.69, "sessionLeft": 7, "sessionResetsAt": "2026-12-08T22:00:00.000Z", "resetsAt": "2026-12-10T22:04:00.000Z", "ageMinutes": 52},
                {"name": "Claude weekly allowance", "state": "ok", "left": 45, "recentPace": "1 point in 54 minutes (whole points)", "perHour": 1.10, "mayUsePerHour": 1.50, "headroomPerHour": 0.40, "sessionLeft": 82, "resetsAt": "2026-12-10T02:00:00.000Z", "ageMinutes": 0},
                {"name": "Antigravity weekly Claude and GPT allowance", "state": "not known", "why": "the reading is 2.5 hours old"},
            ]},
            {"utc": "2026-12-08T19:45:00Z", "action": "allowances", "test": True, "outcome": "warned", "allowances": [{"name": "Claude weekly allowance", "state": "low", "left": 1}]},
        ]) + "\n", encoding="utf-8")
        done = self.run_view("--allowances")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertIn("2026-12-08 19:30Z, 30m ago; job headroom first, in pts/h", lines[0])
        self.assertEqual([l.split(":")[0].strip() for l in lines[1:4]], [
            "Claude weekly allowance", "Antigravity weekly allowance", "Codex weekly allowance",
        ])
        self.assertIn("+0.40 (45% left, 1 point in 54 minutes (whole points), budget 1.50/h, resets 2026-12-10 02:00Z)", lines[1])
        self.assertIn("-6.69 (67% left, 2.35 points in 60 minutes, budget 1.59/h, 5h: 7% left, resets 2026-12-10 22:04Z, reading 82m old, low)", lines[2])
        self.assertIn("-0.34 (21% left, no 30–60 min reading, budget 0.50/h, resets 2026-12-10 22:21Z, reading 94m old, low)", lines[3])
        self.assertIn("not known (the reading is 2.5 hours old)", done.stdout)
        (row,) = self.rows()
        self.assertEqual((row["action"], row["outcome"], row["count"], row["reading_utc"]), ("allowances", "ok", 5, "2026-12-08T19:30:00Z"))

    def test_missing_or_switched_off_allowances(self):
        missing = self.run_view("--allowances")
        self.assertEqual((missing.returncode, missing.stdout), (1, ""))
        self.assertIn("no allowance reading", missing.stderr)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")
        (self.state / "workflows.jsonl").write_text(json.dumps({"utc": "2026-12-08T19:50:00Z", "action": "allowances", "outcome": "off", "detail": "STEWARD_WATCHDOG_ALLOWANCES=0"}) + "\n", encoding="utf-8")
        off = self.run_view("--allowances")
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertIn("switched off", off.stdout)


class InFlightCLI(FleetCase):
    def test_unconfirmed_start_stays_visible_until_the_remote_receipt_arrives(self):
        path = self.state.parent / "steward-checks/allowances/dispatch.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        start = dict(run="request", item="TEST-1", at=NOW, id="", link=dict(parent="caller", environmentId="there"))
        path.write_text(json.dumps(dict(starts=[start])))
        report = self.view()
        self.assertIn("TEST-1 has no confirmed start", report)
        self.assertIn("Check request request in caller and on there", report)
        self.assertIn("Only the original Coordinator", report)
        path.write_text(json.dumps(dict(starts=[dict(start, id="received")])))
        self.assertNotIn("no confirmed start", self.view())
    """End-to-end fleet-view check-in renders # In flight with all four buckets and degrades gracefully on pace-check failure."""

    def test_linked_question_waits_for_the_original_job_to_receive_the_answer(self):
        key = "linked-" + "a" * 32
        def result(host="host", sender="parent", run="run", **fields):
            payload = dict(remoteChild=dict(environmentId=host, threadId="job", runId=run, stoppedThere=True),
                           status="completed", completedAt=NOW) | fields
            row = dict(thread_id=sender, origin="app_owned", status=payload["status"], payload_json=json.dumps(payload))
            self.con.execute("INSERT INTO fixture_rows VALUES ('helper', ?)", (json.dumps(row),))
        for suffix in "abcd":
            result(result=f"Linked question {key[:-1]+suffix} from host job for parent. private text")
        answer = f"Answer {key} card Main: private answer"
        result("other", prompt=answer)
        result(sender="unrelated", prompt=answer)
        result(run=None, prompt=answer)
        result(status="cancelled", completedAt="2026-01-01T00:00:00Z")
        report = self.view()
        self.assertIn(f"Question from job job on host, passed to parent, since {NOW}. No answer sent yet.", report)
        self.assertNotIn("private text", report)
        self.assertEqual(self.rows()[-1]["linked_questions"], 4)
        refresh = self.view("--questions-only")
        self.assertEqual(refresh.count("No answer sent yet."), 4)
        self.assertNotIn("private text", refresh)
        batch = self.view("--batch", "3")
        self.assertIn("4 questions without cards", batch)
        self.assertNotIn("linked-", batch)
        self.assertNotIn("are waiting", batch)
        result(prompt=answer)
        result(sender=COORDINATOR, prompt=f"Answer {key[:-1]}b card Main: yes")
        result(prompt=f"Answer {key[:-1]}c card {'1'*32}: withdrawn")
        self.assertEqual(self.view().count("No answer sent yet."), 1)
        receipt = self.state / "held-questions/answered" / fs.question_id(("host", "job"), key[:-1]+"d", "parent")
        receipt.parent.mkdir(parents=True)
        receipt.touch()
        self.assertNotIn("No answer sent yet.", self.view())
        receipt.unlink()
        result(status="cancelled", completedAt="2027-01-01T00:00:00Z")
        self.assertNotIn("No answer sent yet.", self.view())

    def test_cli_renders_in_flight_and_never_marks_idle_open_chat_working(self):
        con = make_db(self.db)
        add_thread(con, "lead-run", "p-dot", "Build new thing (AGENT-736)", "codex", "2026-12-08T19:59:50Z", run_status="running")
        add_thread(con, "lead-idle", "p-dot", "Quiet open chat (AGENT-800)", "codex", "2026-12-08T19:00:00Z", run_status="completed", blockedOnThreadWait=True)
        con.commit()
        con.close()
        pc = self.dir / "fake-pace-check.py"
        pc.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({"
            "'paces': [{'plan': 'codex', 'left_pct': 60.0, 'hours_to_reset': 48.0, 'over_pace': True}],"
            "'held': [{'thread': 'lead-idle', 'plan': 'codex', 'held_since': '2026-12-08T19:50:00Z', 'messages': [{'seq': 1}]}]"
            "}))\n",
            encoding="utf-8",
        )
        pc.chmod(0o755)
        wa = self.state / "watchdog-alerted.json"
        wa.write_text(json.dumps({
            "handoffs": {"AGENT-404": {"handoff": "Waits for: count: 24h alerts, until 2026-12-29", "lead": ""}},
        }), encoding="utf-8")

        out = self.view(FLEET_VIEW_PACE_CHECK_BIN=str(pc), FLEET_VIEW_WATCHDOG_ALERTED=str(wa))
        self.assertIn("# In flight", out)
        self.assertIn("## Running now (1)", out)
        self.assertIn("AGENT-736", out)
        self.assertIn("## Held by allowance check (1)", out)
        self.assertIn("codex over pace", out)
        self.assertIn("## Resting (1)", out)
        self.assertIn("AGENT-404", out)
        # Quiet open chat with blockedOnThreadWait=True must NOT appear under Running now or # Working
        running_sec = out.split("## Running now")[1].split("## Waiting")[0]
        self.assertNotIn("AGENT-800", running_sec)
        self.assertNotIn("AGENT-800", out.split("# Working")[1].split("# ")[0] if "# Working" in out else "")

        # Failing pace-check degrades gracefully without crashing
        bad_pc = self.dir / "bad-pace-check.py"
        bad_pc.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(1)\n", encoding="utf-8")
        bad_pc.chmod(0o755)
        partial = self.run_view(FLEET_VIEW_PACE_CHECK_BIN=str(bad_pc))
        self.assertEqual(partial.returncode, 0, partial.stderr)
        self.assertIn("Could not be read: allowance holds.", partial.stdout)

    def test_cli_prints_result_endings_on_fresh_cached_and_ending_change(self):
        workflows = Path(self.dir / "home") / ".t3/workflows"
        workflows.mkdir(parents=True, exist_ok=True)
        (workflows / "decision.ts").write_text('const MAIN_THREAD_ID = "thread-main";', encoding="utf-8")

        con = make_db(self.db)
        add_thread(con, "lead-run", "p-dot", "Catch-up endings (AGENT-736)", "codex", "2026-12-08T19:59:50Z", run_status="running")
        add_thread(con, "lead-held", "p-dot", "Held subject (AGENT-715)", "codex", "2026-12-08T19:00:00Z", run_status="completed")
        con.commit()
        con.close()

        pc = self.dir / "ok-pace-check.py"
        pc.write_text(
            "#!/usr/bin/env python3\nimport json\nprint(json.dumps({"
            "'paces': [{'plan': 'codex', 'left_pct': 60.0, 'hours_to_reset': 48.0, 'over_pace': True}],"
            "'held': [{'thread': 'lead-held', 'plan': 'codex', 'held_since': '2026-12-08T19:50:00Z', 'messages': [{'seq': 1}]}]"
            "}))\n",
            encoding="utf-8",
        )
        pc.chmod(0o755)
        plane_cache = self.state / "plane-context-cache.json"
        plane_cache.write_text(json.dumps({
            "version": 1,
            "items": {
                "AGENT-736": {"key": "AGENT-736", "name": "Catch-up endings", "state_name": "In Progress", "description": ""},
                "AGENT-768": {"key": "AGENT-768", "name": "Decision subject", "state_name": "In Progress", "description": ""},
                "AGENT-715": {"key": "AGENT-715", "name": "Held subject", "state_name": "In Progress", "description": ""},
            },
        }), encoding="utf-8")
        unread_json = self.state / "unread-results.json"
        unread_json.write_text(json.dumps({
            "version": 1,
            "items": [
                {
                    "id": "m-901", "status": "unread", "updated_at": "2026-12-08T19:50:00Z",
                    "subject": "Catch-up endings",
                    "title": "Catch-up newer status (AGENT-736)", "request": "Status on AGENT-736",
                    "result": "Wired endings into fleet-view. " + "Notes. " * 190 + "Only after a restart.",
                    "board_keys": ["AGENT-736"], "links": ["https://example.test/new"],
                },
                {
                    "id": "m-900", "status": "unread", "updated_at": "2026-12-08T19:40:00Z",
                    "subject": "Catch-up endings",
                    "title": "Catch-up older check (AGENT-736)", "request": "Check AGENT-736 / AGENT-768",
                    "result": "Waiting on card for AGENT-768. " + "Notes. " * 100 + "Only before noon.",
                    "board_keys": ["AGENT-736", "AGENT-768"], "links": ["https://example.test/old"],
                },
                {
                    "id": "m-902", "status": "unread", "updated_at": "2026-12-08T19:30:00Z",
                    "subject": "Held subject",
                    "title": "Held work (AGENT-715)", "request": "Status on AGENT-715",
                    "result": "Paused by allowance check.", "board_keys": ["AGENT-715"], "links": [],
                },
                {
                    "id": "m-903", "status": "unread", "updated_at": "2026-12-08T19:25:00Z",
                    "subject": "Card notice",
                    "title": "Storage repair card notice", "request": "",
                    "result": "The first repair has its card: f01ded9988776655.", "board_keys": [], "links": [],
                },
                {
                    "id": "m-904", "status": "unread", "updated_at": "2026-12-08T19:20:00Z",
                    "subject": "Plain answer",
                    "title": "Why no phone alert", "request": "Why was there no alert?",
                    "result": "That chat is muted on your phone.", "board_keys": [], "links": [],
                },
            ],
        }), encoding="utf-8")
        folded_gate = dict(
            card_entry("ae598838deadbeef", "AGENT-768: Approve rollout?"),
            kind="gate", mover="owner",
            folded_cards=[{"runId": "f01ded9988776655", "question": "Approve rollout?"}],
        )
        self.oi["json"]["stdout"] = json.dumps([folded_gate])
        env = dict(
            HOME=str(self.dir / "home"),
            FLEET_VIEW_PACE_CHECK_BIN=str(pc),
            FLEET_VIEW_PLANE_CACHE=str(plane_cache),
        )

        def _subject_endings(text):
            sec = text.split("# Unread results and answers", 1)[1].split("\n# ", 1)[0]
            blocks = {}
            for chunk in sec.split("\n### "):
                if not chunk.strip() or chunk.lstrip().startswith("Clear with "):
                    continue
                head = chunk.splitlines()[0].lstrip("# ").strip()
                subj = head.split(" (", 1)[0].split(" — ", 1)[0].strip()
                blocks[subj] = re.findall(r"(?:^Ending(?: \([^)]+\))?: .*|^- .*\[m-\d+\].*— Ending: .*)", chunk, re.MULTILINE)
            return blocks

        fresh = self.view(**env)
        fe = _subject_endings(fresh)
        self.assertEqual(len(fe["Catch-up endings"]), 2, fe)
        self.assertTrue(fe["Catch-up endings"][0].startswith("Ending: next step (AGENT-736): lead running"), fe)
        self.assertIn("[m-900]", fe["Catch-up endings"][1])
        self.assertTrue(fe["Catch-up endings"][1].endswith("— Ending: decision for him — card #201 (ae598838)"), fe)
        self.assertEqual(len(fe["Held subject"]), 1, fe)
        self.assertTrue(fe["Held subject"][0].startswith("Ending: next step (AGENT-715): held by allowance check (codex over pace"), fe)
        self.assertEqual(fe["Card notice"], ["Ending: decision for him — card #201 (ae598838)"], fe)
        self.assertEqual(fe["Plain answer"], ["Ending: no board item"], fe)
        m_tag = re.search(r"=== (unread:AGENT-736)@([0-9a-f]+) ===", fresh)
        self.assertIsNotNone(m_tag, fresh)

        # Save memo via real fleet-view cache-put --batch, then verify [CACHED] hit keeps BOTH newest and older endings!
        put = inproc.run(
            SCRIPT, "cache-put", "--batch",
            input=f"=== {m_tag.group(1)}@{m_tag.group(2)} ===\nCatch-up endings wired on 8 December.\n",
            env=self.env(**env),
        )
        self.assertEqual(put.returncode, 0, put.stderr)
        cached = self.view(**env)
        ce = _subject_endings(cached)
        self.assertIn("[CACHED — check against full item", cached)
        self.assertEqual(len(ce["Catch-up endings"]), 2, ce)
        self.assertTrue(ce["Catch-up endings"][0].startswith("Ending: next step (AGENT-736): lead running"), ce)
        for visit in (fresh, cached):
            subject = visit.split("[m-901]", 1)[1].split("\n### ", 1)[0]
            current, earlier = subject.split("Earlier unread in this subject", 1)
            self.assertIn("Ending: next step (AGENT-736): lead running", current)
            self.assertNotIn("Only before noon.", current)
            self.assertIn("Only after a restart.", current)
            self.assertIn("https://example.test/new", current)
            self.assertNotIn("https://example.test/old", current)
            older_line = next(line for line in earlier.splitlines() if "[m-900]" in line)
            self.assertIn("Only before noon.", older_line)
            self.assertIn("https://example.test/old", older_line)
            self.assertNotIn("https://example.test/new", older_line)
            self.assertNotIn("Only after a restart.", older_line)
            self.assertTrue(older_line.rstrip().endswith("— Ending: decision for him — card #201 (ae598838)"))
        self.assertIn("#2 [m-900]", fe["Catch-up endings"][1])
        self.assertEqual(len(ce["Held subject"]), 1, ce)
        self.assertTrue(ce["Held subject"][0].startswith("Ending: next step (AGENT-715): held by allowance check (codex over pace"), ce)
        self.assertEqual(ce["Card notice"], ["Ending: decision for him — card #201 (ae598838)"], ce)
        self.assertEqual(ce["Plain answer"], ["Ending: no board item"], ce)

        # Pure ending-only change: replace AGENT-768's card with a new run ID (assigned fixed #2)
        # without touching plane-context-cache.json, SQLite, or unread-results.json -> MUST invalidate cached subject!
        new_gate = dict(folded_gate, runId="ae598839deadbeef", folds=["f01ded9988776655"])
        self.oi["json"]["stdout"] = json.dumps([
            card_entry("11111111deadbeef", "AGENT-999: Earlier unrelated card?"),
            new_gate,
        ])
        renumbered = self.view(**env)
        re_end = _subject_endings(renumbered)
        self.assertIn("### Catch-up endings (AGENT-736, AGENT-768) — 2 unread", renumbered)
        self.assertNotIn("[CACHED — check against full item", renumbered)
        self.assertEqual(len(re_end["Catch-up endings"]), 2, re_end)
        self.assertTrue(re_end["Catch-up endings"][0].startswith("Ending: next step (AGENT-736): lead running"), re_end)
        self.assertIn("[m-900]", re_end["Catch-up endings"][1])
        self.assertTrue(re_end["Catch-up endings"][1].endswith("— Ending: decision for him — card #203 (ae598839)"), re_end)
        self.assertEqual(len(re_end["Held subject"]), 1, re_end)
        self.assertTrue(re_end["Held subject"][0].startswith("Ending: next step (AGENT-715): held by allowance check (codex over pace"), re_end)
        self.assertEqual(re_end["Card notice"], ["Ending: decision for him — card #203 (ae598839)"], re_end)
        self.assertEqual(re_end["Plain answer"], ["Ending: no board item"], re_end)

        # Transition AGENT-736 to Done -> finished, nothing follows!
        self.db.unlink()
        con = make_db(self.db)
        add_thread(con, "lead-run", "p-dot", "Catch-up endings (AGENT-736)", "codex", "2026-12-08T19:59:50Z", run_status="completed")
        add_thread(con, "lead-held", "p-dot", "Held subject (AGENT-715)", "codex", "2026-12-08T19:00:00Z", run_status="completed")
        con.commit()
        con.close()
        plane_cache.write_text(json.dumps({
            "version": 1,
            "items": {
                "AGENT-736": {"key": "AGENT-736", "name": "Catch-up endings", "state_name": "Done", "description": ""},
                "AGENT-768": {"key": "AGENT-768", "name": "Decision subject", "state_name": "In Progress", "description": ""},
                "AGENT-715": {"key": "AGENT-715", "name": "Held subject", "state_name": "In Progress", "description": ""},
            },
        }), encoding="utf-8")
        changed = self.view(**env)
        ch_end = _subject_endings(changed)
        self.assertEqual(len(ch_end["Catch-up endings"]), 2, ch_end)
        self.assertEqual(ch_end["Catch-up endings"][0], "Ending: finished, nothing follows", ch_end)
        self.assertIn("[m-900]", ch_end["Catch-up endings"][1])
        self.assertTrue(ch_end["Catch-up endings"][1].endswith("— Ending: decision for him — card #203 (ae598839)"), ch_end)
        self.assertEqual(len(ch_end["Held subject"]), 1, ch_end)
        self.assertTrue(ch_end["Held subject"][0].startswith("Ending: next step (AGENT-715): held by allowance check (codex over pace"), ch_end)
        self.assertEqual(ch_end["Card notice"], ["Ending: decision for him — card #203 (ae598839)"], ch_end)
        self.assertEqual(ch_end["Plain answer"], ["Ending: no board item"], ch_end)

    def test_pure_resolve_need_owner_card_opened_and_memo_invalidation(self):
        titles = {"lead-1": "Homelab lead", "lead-2": "Backup lead", "raw-t": "mcp:unsettled-raw"}
        handoffs = {
            "AGENT-10": {"lead": "lead-1"},
            "AGENT-11": {"handoff": "Given to: lead-2."},
            "AGENT-12": {"handoff": "Given to: Ops steward."},
            "AGENT-13": {"handoff": "Given to: thread:abc123"},
            "AGENT-16": {"lead": "raw-t"},
        }
        plane = {
            "AGENT-14": {"description_html": "<p>Who does it: Research &amp; Design</p><p>Other line</p>"},
            "AGENT-15": {"description_html": "<p>Who does it: 12345678-1234-1234-1234-1234567890ab</p>"},
        }
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-10"}, handoffs, titles, plane), "Homelab lead")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "Plane: agent-10"}, handoffs, titles, plane), "Homelab lead")
        gate_need = fleet_view.need_of({
            "kind": "gate", "runId": "g-1", "name": "approve-plan", "item": "g-1:approve-plan",
            "question": "Approve?", "askedAt": "2026-12-07T14:00:00Z",
            "folded_cards": [{"runId": "c-1", "item": "Plane: agent-10", "question": "Approve?"}],
        })
        req_need = fleet_view.need_of({
            "kind": "card", "runId": "r-req", "name": "decision", "question": "Approve?",
            "askedAt": "2026-12-07T14:00:00Z", "intent": {"plane": "Plane: agent-10", "lines": ["Do X."]},
        })
        self.assertEqual(fleet_view.resolve_need_owner(req_need, handoffs, titles, plane), "Homelab lead")
        self.assertEqual(fleet_view.resolve_need_owner(gate_need, handoffs, titles, plane), "Homelab lead")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-11"}, handoffs, titles, plane), "Backup lead")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-12"}, handoffs, titles, plane), "Ops steward")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-13"}, handoffs, titles, plane), "not recorded")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-14"}, handoffs, titles, plane), "Research & Design")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-15"}, handoffs, titles, plane), "not recorded")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "AGENT-16"}, handoffs, titles, plane), "not recorded")
        self.assertEqual(fleet_view.resolve_need_owner({"item": "", "question": "Depends on AGENT-10?"}, handoffs, titles, plane), "not recorded")
        self.assertEqual(fleet_view.resolve_need_owner({"reply_to": "lead-1", "question": "Unlinked?"}, handoffs, titles, plane), "not recorded")

        open_need = {
            "n": 1, "kind": "question", "askedAt": "2026-12-07T14:00:00Z", "reply_to": None,
            "request": None, "question": "Switch pump?", "recommendation": "Yes.", "also": [],
            "links": [], "choices": [], "owner": "Homelab lead",
        }
        open_lines = fleet_view.need_lines(open_need, THEN)
        self.assertIn("Opened: 7 Dec", open_lines)
        self.assertIn("After your answer: Homelab lead", open_lines)

        undelivered_need = dict(open_need, reply_to="lead-1", owner="not recorded")
        undel_lines = fleet_view.need_lines(undelivered_need, THEN)
        self.assertFalse(any(l.startswith("Opened:") for l in undel_lines), undel_lines)
        self.assertIn("After your answer: not recorded", undel_lines)

        _, h1 = fleet_view.ic.build_need_memo_key_and_hash(open_need, [])
        _, h2 = fleet_view.ic.build_need_memo_key_and_hash(dict(open_need, owner="Backup lead"), [])
        _, h3 = fleet_view.ic.build_need_memo_key_and_hash(dict(open_need, askedAt="2026-12-08T14:00:00Z"), [])
        self.assertNotEqual(h1, h2)
        self.assertNotEqual(h1, h3)

    def test_cli_card_opened_and_after_your_answer_with_and_without_owner_context(self):
        self.db.unlink()
        con = make_db(self.db)
        add_thread(con, "lead-pump", "p-dot", "Pump repair lead (AGENT-801)", "codex", "2026-12-08T19:30:00Z", run_status="completed")
        con.commit()
        con.close()
        handoffs = self.state / "watchdog-alerted.json"
        handoffs.write_text(json.dumps({"handoffs": {"AGENT-801": {"lead": "lead-pump"}}}), encoding="utf-8")
        pc = self.dir / "ok-pace-check-small.py"
        pc.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'paces': [], 'held': []}))\n", encoding="utf-8")
        pc.chmod(0o755)
        self.oi["json"]["stdout"] = json.dumps([
            dict(card_entry("r-sm-1", "Switch pump schedule?", recommendation="Yes.", asked="2026-12-07T14:00:00Z"), item="AGENT-801"),
            card_entry("r-sm-2", "Depends on AGENT-801: buy spare filters?", recommendation="Yes.", asked="2026-12-08T10:00:00Z"),
        ])
        for ctx_flag in ("1", "0"):
            text = self.view(
                FLEET_VIEW_PACE_CHECK_BIN=str(pc),
                FLEET_VIEW_WATCHDOG_ALERTED=str(handoffs),
                FLEET_VIEW_OWNER_CONTEXT=ctx_flag,
            )
            c1 = text.split("**201. ", 1)[1].split("**202. ", 1)[0]
            c2 = text.split("**202. ", 1)[1].split("# Open changes", 1)[0]
            self.assertIn("Opened: 7 Dec", c1)
            self.assertIn("After your answer: Pump repair lead (AGENT-801)", c1)
            self.assertIn("Opened: 8 Dec", c2)
            self.assertIn("After your answer: not recorded", c2)

    def test_card_story_validation_fixed_numbers_and_cli_card_lookup(self):
        from datetime import datetime, timezone
        import shutil
        import card_story as cs

        valid = {
            "decision": "Switch the nightly backup window?",
            "what": "Nightly backup copies app data to S3.",
            "happened": "2026-12-30 The 2:25 am run collided with overnight tests.",
            "his_words": "he has not said anything on this, looked in Main chat and Plane",
            "today": "Backups still finish after 4:45 am.",
            "choices": ["yes", "no"],
        }
        self.assertIsNone(cs.story_problem(valid))
        # Missing fields named explicitly
        err_missing = cs.story_problem({"choices": ["yes"]})
        for f in ("what", "happened", "his_words", "today"):
            self.assertIn(f, err_missing)
        # #3388 generic filler refused, while a real factual sentence naming the cause is accepted
        filler_3388 = "2026-12-30 The review of change 3388 in cartwmic/dotfiles left one issue unresolved. The lead needs your decision before the change can go ahead."
        self.assertIn("generic filler", cs.story_problem(dict(valid, happened=filler_3388)))
        factual_with_phrase = "2026-12-30 The review left one issue unresolved: the backup script deletes older archives when two runs overlap."
        self.assertIsNone(cs.story_problem(dict(valid, happened=factual_with_phrase)))
        # Invalid calendar date, missing YYYY-MM-DD, date-only, dated-TBD, bare link, and ellipsis origin all refused
        self.assertIn("invalid calendar date", cs.story_problem(dict(valid, happened="2026-02-30 Impossible date.")))
        self.assertIn("YYYY-MM-DD", cs.story_problem(dict(valid, happened="Yesterday the backup failed.")))
        self.assertIn("describe what happened", cs.story_problem(dict(valid, happened="2026-12-30")))
        self.assertIn("describe what happened", cs.story_problem(dict(valid, happened="2026-12-30 TBD")))
        self.assertIn("owner's words", cs.story_problem(dict(valid, his_words="t3-citation://v1/env/t/m")))
        self.assertIn("owner's words", cs.story_problem(dict(valid, his_words="TBD t3-citation://v1/env/t/m")))
        self.assertIn("owner's words", cs.story_problem(dict(valid, his_words="he has not said anything on this")))
        self.assertIn("owner's words", cs.story_problem(dict(valid, his_words="Origin not found in the records, looked in ...")))
        self.assertIsNone(cs.story_problem(dict(valid, happened="2026-12-30 The release check for change 7 needs your decision because the backup failed.")))
        self.assertIsNone(cs.story_problem(dict(valid, his_words="Origin not found in the records, looked in Main chat and Plane.")))
        # Persistent fixed numbers start at 201+ for new questions, while existing legacy 1-19 stay until answered
        tmp_st = Path(tempfile.mkdtemp(prefix="card-nums-"))
        self.addCleanup(shutil.rmtree, tmp_st, True)
        n1 = cs.assign_card_numbers(tmp_st, ["run-a", "run-b"])
        self.assertEqual(n1, {"run-a": 201, "run-b": 202})
        n2 = cs.assign_card_numbers(tmp_st, ["run-b", "run-c"])
        self.assertEqual(n2, {"run-a": 201, "run-b": 202, "run-c": 203})
        # Legacy numbers 1-19 already on disk stay untouched while new runs start at 201+
        legacy_st = Path(tempfile.mkdtemp(prefix="card-legacy-"))
        self.addCleanup(shutil.rmtree, legacy_st, True)
        (legacy_st / "card-numbers.json").write_text(json.dumps({"next": 20, "by_run": {"run-old": 15}}), encoding="utf-8")
        n_leg = cs.assign_card_numbers(legacy_st, ["run-old", "run-new"])
        self.assertEqual(n_leg, {"run-old": 15, "run-new": 201})
        # Corrupt or 0-byte store files raise instead of being silently overwritten with {}
        corrupt_st = Path(tempfile.mkdtemp(prefix="card-corrupt-"))
        self.addCleanup(shutil.rmtree, corrupt_st, True)
        (corrupt_st / "card-paragraphs.json").write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            cs.save_card_story(corrupt_st, "run-x", "Real story")
        (corrupt_st / "card-numbers.json").write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            cs.assign_card_numbers(corrupt_st, ["run-x"])
        visible = "**Enable backups?**\n\nOne copy exists.\n\n- **Yes:** Copy\n- **No:** Wait\n- **Advice:** Copy\n\n[Full record](https://example.org/view/x)"
        for supplied, stored in [(visible, {}), (None, {"run-b": visible})]:
            card = dict(kind="card", runId="run-b", name="decision", askedAt="2026-12-25T10:00:00Z",
                        question="old question", background="private story", recommendation="old advice",
                        readerText=supplied, choices=[], links=[])
            entry = fleet_view.need_of(card, paragraphs=stored)
            entry["n"] = 209
            lines = fleet_view.need_lines(entry, datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc))
            self.assertEqual("\n".join(lines[1:]), visible)
        # Structured story on a card and gate keep live question visible, omit the old copy instruction, and suppress WRITE NEW
        story_text = "Nightly backup\n\nNightly backup copies app data to S3. 2026-12-30 Collided with tests. he has not said anything on this. Still finishes late."
        cs.save_card_story(tmp_st, "run-b", story_text)
        gate_row = {
            "kind": "gate", "runId": "run-gate", "name": "decision", "askedAt": "2026-12-25T10:00:00Z",
            "question": "Approve live gate rollout?", "recommendation": "Yes: safe.",
            "choices": [{"value": "yes", "description": "Enable"}, {"value": "no", "description": "Skip"}],
            "links": [], "folded_cards": [{"runId": "run-b", "question": "Folded question"}],
        }
        need = fleet_view.need_of(gate_row, paragraphs={"run-b": story_text})
        need["n"] = 2
        need["memo_tag"] = "key@hash"
        lines = "\n".join(fleet_view.need_lines(need, datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)))
        self.assertNotIn("[VERBATIM — copy word for word]", lines)
        self.assertNotIn("[WRITE NEW", lines)
        self.assertIn("Approve live gate rollout?", lines)
        self.assertIn("Nightly backup copies app data to S3.", lines)
        self.assertLess(lines.index("Approve live gate rollout?"), lines.index("Nightly backup copies app data to S3."))
        # undelivered_row preserves structured story
        undel = fleet_view.undelivered_row({
            "runId": "run-u", "key": "k-1", "title": "T", "endedAt": "2026-12-30T10:00:00Z",
            "asked": {"decision": "Do X?", "recommendation": "Yes.", "choices": ["yes"], "story": valid},
        })
        self.assertEqual(undel["story"], valid)
        # Real CLI test: fleet-view --card N renders enriched card (with owner, Missing, Also) and refuses retired numbers
        self.db.unlink()
        con = make_db(self.db)
        add_thread(con, "lead-801", "p-dot", "Pump repair lead (AGENT-801)", "codex", "2026-12-08T19:30:00Z", run_status="completed")
        con.commit()
        con.close()
        handoffs = self.state / "watchdog-alerted.json"
        handoffs.write_text(json.dumps({"handoffs": {"AGENT-801": {"lead": "lead-801"}}}), encoding="utf-8")
        cs.save_card_story(self.state, "run-2", story_text)
        cs.assign_card_numbers(self.state, ["run-1", "run-2"])
        cs.assign_card_numbers(self.state, ["run-2"])  # run-1 closed, run-2 keeps fixed number 202
        self.oi["json"]["stdout"] = json.dumps([
            dict(card_entry("run-2", "Switch the nightly backup window?", recommendation="Yes: safe.", asked="2026-12-25T10:00:00Z"),
                 card_key="backup-window", item="AGENT-801", missing="Need cost note", also_recommended=[{"text": "Also check logs"}]),
        ])
        pc = self.dir / "ok-pace-card-cli.py"
        pc.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'paces': [], 'held': []}))\n", encoding="utf-8")
        pc.chmod(0o755)
        extra_env = dict(
            FLEET_VIEW_PACE_CHECK_BIN=str(pc),
            FLEET_VIEW_WATCHDOG_ALERTED=str(handoffs),
            FLEET_VIEW_OWNER_CONTEXT="1",
            T3CODE_THREAD_ID="main-thread",
        )
        r_ok = self.run_view("--card", "202", **extra_env)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertIn("**202. Question", r_ok.stdout)
        self.assertNotIn("[VERBATIM — copy word for word]", r_ok.stdout)
        self.assertIn("After your answer: Pump repair lead (AGENT-801)", r_ok.stdout)
        self.assertIn("Missing: Need cost note", r_ok.stdout)
        self.assertIn("Also: Also check logs", r_ok.stdout)
        self.assertNotIn("Owner context (", r_ok.stdout)
        # --cards-json returns all numbered cards in one pass with identical rendered text
        r_batch = self.run_view("--cards-json", **extra_env)
        self.assertEqual(r_batch.returncode, 0, r_batch.stderr)
        batch_cards = json.loads(r_batch.stdout)["cards"]
        self.assertIn("202", batch_cards)
        self.assertIn("After your answer: Pump repair lead (AGENT-801)", batch_cards["202"])
        # replyThreadId fallback (3-astra-5) end-to-end through --card when card has no board item
        self.oi["json"]["stdout"] = json.dumps([
            dict(card_entry("run-2", "Switch the nightly backup window?", recommendation="Yes: safe.", asked="2026-12-25T10:00:00Z"),
                 item="", replyThreadId="lead-801"),
        ])
        r_reply_owner = self.run_view("--card", "202", **extra_env)
        self.assertEqual(r_reply_owner.returncode, 0, r_reply_owner.stderr)
        self.assertIn("After your answer: Pump repair lead (AGENT-801)", r_reply_owner.stdout)
        # open-items failure returns exit 1 error instead of "no open question" (1-astra-6)
        self.oi["json"]["exit"] = 1
        self.oi["json"]["stderr"] = "open-items unavailable"
        r_oi_err = self.run_view("--card", "202", **extra_env)
        self.assertEqual(r_oi_err.returncode, 1)
        self.assertIn("Could not read open questions", r_oi_err.stderr)
        self.oi["json"]["exit"] = 0
        self.oi["json"]["stderr"] = ""
        self.oi["json"]["stdout"] = json.dumps([
            dict(card_entry("run-2", "Switch the nightly backup window?", recommendation="Yes: safe.", asked="2026-12-25T10:00:00Z"),
                 card_key="backup-window", item="AGENT-801", missing="Need cost note", also_recommended=[{"text": "Also check logs"}]),
        ])
        r_retired = self.run_view("--card", "201", **extra_env)
        self.assertEqual(r_retired.returncode, 2)
        self.assertIn("no open question with fixed number 201", r_retired.stderr)
        # Also test --item 201 refuses retired number after check-in saves fixed number 202
        r_ci = self.run_view(**extra_env)
        self.assertEqual(r_ci.returncode, 0, r_ci.stderr)
        r_item1 = self.run_view("--item", "201", **extra_env)
        self.assertEqual(r_item1.returncode, 2)
        self.assertIn("no open item 201", r_item1.stderr)
        r_item2 = self.run_view("--item", "202", **extra_env)
        self.assertEqual(r_item2.returncode, 0, r_item2.stderr)
        self.assertIn("decision-answer send --run 'run-2'", r_item2.stdout)
        # Folded card lookup: run-2 folded into run-gate still resolves via --card 202 and --cards-json
        self.oi["json"]["stdout"] = json.dumps([
            dict(card_entry("run-gate", "Approve gate with folded card?", recommendation="Yes.", asked="2026-12-26T10:00:00Z"),
                 kind="gate", mover="owner", folds=["run-2"], folded_cards=[{"runId": "run-2", "question": "Switch the nightly backup window?"}]),
        ])
        r_folded = self.run_view("--card", "202", **extra_env)
        self.assertEqual(r_folded.returncode, 0, r_folded.stderr)
        self.assertIn("Approve gate with folded card?", r_folded.stdout)
        r_folded_batch = self.run_view("--cards-json", **extra_env)
        self.assertEqual(r_folded_batch.returncode, 0, r_folded_batch.stderr)
        self.assertIn("202", json.loads(r_folded_batch.stdout)["cards"])


if __name__ == "__main__":
    unittest.main()
