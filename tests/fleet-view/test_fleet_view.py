"""fleet-view (dot_local/bin/executable_fleet-view): the owner's check-in on one phone screen, and the counts of --gate-measures.

The journeys run the real script against a private SQLite database, state folder and clock, with stand-ins for `gh` and, except in one test,
for open-items. The rules of the text are tested on records in memory.

Run directly: python3 tests/fleet-view/test_fleet_view.py
"""
import json
import os
import random
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from sqlite_fixture import add_message, add_step, add_thread, add_workflow, make_db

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
    db = {"threads": [], "closed_leads": [], "active_runs": [], "decisions_ended": [], "approved_intents": frozenset(), "last_messages": {}, **over.pop("db", {})}
    return {"db": db, "entries": [], "merged": [], "opened": [], "refused": [], "alerts": [], "notes": [], "paused_since": {}, "request_line": lambda sha: "",
            "errors": {}, **over}


def view_of(**over):
    return fleet_view.gather_view(data(**over), THEN)


def screen(view):
    """(lines of screen one, groups, how many lines each part shows)."""
    pick = fleet_view.fit(view)
    lines, _, groups = fleet_view.render(view, pick)
    return lines, groups, pick


def count_of(groups, key):
    return next(g["count"] for g in groups if g["key"] == key)


class Text(unittest.TestCase):
    """The rules of the text, on records in memory."""

    def test_a_phone_breaks_a_line_at_spaces_and_a_long_word_at_the_edge(self):
        for line, count in (("", 1), ("x" * 40, 1), ("x" * 41, 2), ("word " * 8, 1), ("word " * 8 + "x", 2), ("x" * 39 + " " + "y" * 81, 4), ("one  ", 1)):
            with self.subTest(line=line):
                self.assertEqual(fleet_view.phone_lines([line]), count)

    def test_every_line_break_survives_markdown(self):
        self.assertEqual(fleet_view.markdown(["**A: 1**", "- one", "", "**B: 0**"]), "**A: 1**  \n- one\n\n**B: 0**\n")

    def test_a_merged_change_is_new_nothing_new_or_without_a_plain_line(self):
        cases = {
            "New for you: The pump stops when the tank is empty.": "new",
            "Words first.\n\nnew for you:  The pump stops.  \nMore words": "new",
            "New for you: nothing new": "nothing",
            "New for you: Nothing new.": "nothing",
            "": "no line",
            "New for you:": "no line",
            "New for you: See `pump.py` in src/pump.": "not plain",
            "New for you: You can now stop the pump.": "not plain",  # merged is not installed
            "New for you: " + "The pump stops " * 9: "not plain",  # over 120 characters
        }
        for body, sort in cases.items():
            with self.subTest(body=body):
                found = fleet_view.sort_merged([merged_pr(1, body=body)])
                self.assertEqual({key: value for key, value in ((k, len(v) if isinstance(v, list) else v) for k, v in found.items()) if value},
                                 {"new": {"new": 1}, "nothing": {"nothing": 1}, "no line": {"unplain": 1, "no_line": 1}, "not plain": {"unplain": 1}}[sort])

    def test_a_test_merge_of_the_merge_step_is_no_finished_change(self):
        view = view_of(merged=[merged_pr(1, title="Land #7 as tested"), merged_pr(2)])
        self.assertEqual((view["finished"], view["no_line"], count_of(view["groups"], "tests"), count_of(view["groups"], "finished")), (1, 1, 1, 1))

    def test_only_an_approved_request_is_next_and_it_starts_with_being_built(self):
        lines = {SHA_A: "1. The garden is watered at seven.", SHA_B: "The pump stops `now`.", SHA_C: "Nobody approved this."}
        opened = [open_pr(1, intent=SHA_A), open_pr(2, title="feat(pump): stop", intent=SHA_B), open_pr(3, intent=SHA_C), open_pr(4)]
        found = fleet_view.sort_opened(opened, {SHA_A, SHA_B}, lines.get, THEN)
        self.assertEqual([line["text"] for line in found["next"]], ["Being built: The garden is watered at seven."])
        self.assertEqual(len(found["next_unplain"]), 1)
        self.assertEqual(len(found["building"]), 2)

    def test_a_request_approved_again_or_built_in_two_parts_is_one_line(self):
        opened = [open_pr(1, intent=SHA_A), open_pr(2, intent=SHA_A), open_pr(3, intent=SHA_B)]
        (line,) = fleet_view.sort_opened(opened, {SHA_A, SHA_B}, lambda sha: "The garden is watered at seven.", THEN)["next"]
        self.assertEqual((line["n"], [re.findall(r"garden #(\d)", i) for i in line["items"]]), (1, [["1", "2", "3"]]))

    def test_next_puts_what_is_ready_first_and_then_what_moved_last(self):
        lines = {SHA_A: "The old one is a draft.", SHA_B: "The fresh one is a draft.", SHA_C: "This one is ready."}
        opened = [open_pr(1, intent=SHA_A, hours=9), open_pr(2, intent=SHA_B, hours=1), open_pr(3, intent=SHA_C, hours=20, draft=False)]
        found = fleet_view.sort_opened(opened, set(lines), lines.get, THEN)["next"]
        self.assertEqual([line["text"] for line in found], ["Being built: " + lines[sha] for sha in (SHA_C, SHA_B, SHA_A)])

    def test_a_ready_change_is_stuck_after_24_hours_and_a_draft_never(self):
        for draft, hours, stuck in ((False, 24, 0), (False, 25, 1), (True, 99, 0)):
            with self.subTest(draft=draft, hours=hours):
                view = view_of(opened=[open_pr(1, title="Stop the pump at night", draft=draft, hours=hours)])
                self.assertEqual([line["text"] for line in view["parts"]["stuck"]],
                                 ["“Stop the pump at night” is ready but has not moved for 25 hours."] * stuck)
        self.assertEqual(len(view_of(opened=[open_pr(1, title="fix(pump): stop", draft=False, hours=25)])["unplain"]["stuck"]), 1)

    def test_a_lead_is_stuck_after_4_silent_hours_unless_it_wrote_why(self):
        cases = {
            "silent 5 h": (lead("t", hours=5), "Stopped.", "silent"),
            "silent 4 h": (lead("t", hours=4), "Stopped.", "working"),
            "a reason": (lead("t", hours=9), "Stopped.\nIdle: waits for the new pump", "held"),
            "the word inside a sentence is no reason": (lead("t", hours=9), "I am Idle: yes", "silent"),
            "a helper still works": (lead("t", hours=9, pendingBackgroundTasks=[{"kind": "agent"}]), "Stopped.", "working"),
            "silent 50 h": (lead("t", hours=50), "Stopped.", "silent"),
            "a reason, 50 h ago": (lead("t", hours=50), "Idle: waits for spring", "held"),
        }
        for name, (thread, message, place) in cases.items():
            with self.subTest(name=name):
                found = fleet_view.sort_threads({"threads": [thread], "last_messages": {"t": message}}, THEN)
                self.assertEqual([key for key, value in found.items() if value], [place])

    def test_work_that_stopped_over_a_day_ago_stays_stuck_and_is_counted(self):
        cases = {(5,): ["One task stopped 5 hours ago and did not say why."], (24,): ["One task stopped 24 hours ago and did not say why."],
                 (300,): ["One task stopped 12 days ago and did not say why."],
                 (5, 9): ["2 tasks stopped and did not say why, the first 9 hours ago."],
                 (50, 300): ["2 tasks stopped and did not say why, all over a day ago."],
                 (5, 300, 9, 50): ["4 tasks stopped and did not say why, 2 of them over a day ago."]}
        for hours, lines in cases.items():
            with self.subTest(hours=hours):
                view = view_of(db={"threads": [lead("t%d" % h, hours=h) for h in hours]})
                self.assertEqual([line["text"] for line in view["parts"]["stuck"]], lines)
                self.assertEqual(sum(line["n"] for line in view["parts"]["stuck"]), len(hours))
        self.assertEqual(view["parts"]["stuck"][0]["items"],
                         ["Lead t5, quiet for 5 hours", "Lead t9, quiet for 9 hours", "Lead t50, quiet for 2 days", "Lead t300, quiet for 12 days"])

    def test_a_gate_or_job_is_stuck_past_its_limit_and_counted_as_waiting_before(self):
        paused = [{"runId": "r-p", "workflow": "change", "title": "change pump", "status": "paused", "startedAt": hours_ago(20)}]
        cases = {
            "an agent for 4 h": ([gate_entry("r", "ask", "Q?", mover="agent", asked=hours_ago(4))], [], {}, "waiting"),
            "an agent for 5 h": ([gate_entry("r", "ask", "Q?", mover="agent", asked=hours_ago(5))], [], {}, "One agent has not answered for 5 hours."),
            "an agent, no time": ([gate_entry("r", "ask", "Q?", mover="agent", asked=None)], [], {}, "One agent has not answered."),
            "a job for 20 h": ([], paused, {}, "One paused job still waits after 20 hours."),
            "a job first seen 12 h ago": ([], paused, keyed(item("paused-run", "r-p:x", "r-p", hours_ago(12))), "waiting"),
        }
        for name, (entries, runs, since, expected) in cases.items():
            with self.subTest(name=name):
                view = view_of(entries=entries, db={"active_runs": runs}, paused_since=since)
                self.assertEqual([line["text"] for line in view["parts"]["stuck"]] or ["waiting"], [expected])
                self.assertEqual(count_of(view["groups"], "waiting"), expected == "waiting")
                self.assertEqual(view["needs"], [])

    def test_a_question_nobody_is_named_for_or_that_could_not_reach_you_needs_you(self):
        lost = lost_question("r-lost", decision="Buy a new hose? The old one leaks.", recommendation="Yes: it is cheap.", choices=["yes", "no"])
        ended = [lost, {**lost, "runId": "r-chat", "outcome": "off"}, {**lost, "runId": "r-ok", "outcome": "answered"}]
        view = view_of(entries=[gate_entry("r-g", "ask", "Which hose?", mover="unknown")], db={"decisions_ended": ended})
        self.assertEqual([(need["runId"], need["text"], need["rec"]) for need in view["needs"]],
                         [("r-lost", "Buy a new hose?", "Yes: it is cheap."), ("r-g", "Which hose?", "")])
        self.assertEqual((view["parts"]["stuck"], count_of(view["groups"], "chat"), count_of(view["groups"], "answered")), ([], 1, 1))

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
                self.assertEqual((len(view["needs"]), view["parts"]["stuck"]), (1, []))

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
        self.assertEqual(fleet_view.strip_card_key("Payroll: approve rollback?"), "Payroll: approve rollback?")
        self.assertNotEqual(fleet_view.need_of(folded_colon)["text"], "approve rollback?")
        folded_plain = gate_entry("r-fp", "plan", "approve-plan-r5 `x`", folded=[{"runId": "r-c3", "question": "Catch me up on a phone: approve rollback?"}])
        self.assertEqual(fleet_view.need_of(folded_plain)["text"], "Catch me up on a phone: approve rollback?")

    def test_a_request_that_does_not_read_is_still_counted(self):
        for question in ("land-intent-%s: Approve this intent? {bad" % SHA_C, "land-intent-%s: Approve this intent? {}" % SHA_C,
                         "land-intent-%s: Approve this intent? {\"lines\": [], \"examples\": 3}" % SHA_C):
            with self.subTest(question=question[-30:]):
                need = fleet_view.need_of(card_entry("r", question))
                self.assertEqual((need["kind"], need["text"]), ("request", ""))
                self.assertTrue(fleet_view.need_lines(dict(need, n=1), THEN))

    def test_the_hidden_ones_are_one_line_per_kind_and_keep_their_numbers(self):
        plain = card_entry("r-1", "k: Start the pump?", recommendation="Yes: it is dry.")
        entries = [gate_entry("r-9", "plan", "x"), request_entry("r-2", ["`code`"]), request_entry("r-3", ["`code`"]),
                   card_entry("r-4", "k: `code`?", recommendation="Yes: it is dry."), card_entry("r-5", "k: `code`?"), plain]
        lines, _, _ = screen(view_of(entries=entries))
        self.assertEqual(lines[:6], ["**Needs you: 6**", "1. Start the pump?", "→ Yes: it is dry.", "2–4. 3 questions, 1 with a recommendation",
                                     "5–6. 2 requests, no recommendation yet", ""])

    def test_any_check_in_fits_the_screen_and_its_numbers_add_up(self):
        dice = random.Random(517)

        def words(limit):
            text = ""
            while len(text) < limit:
                text += dice.choice(("pump", "garden", "watering", "a", "extraordinarily", "of", "tank")) + " "
            return text.strip().capitalize() + "."

        def some(make, most):
            return [make(n) for n in range(dice.randrange(most))]

        for turn in range(300):
            most = dice.choice((2, 5, 40))
            texts = {("%x" % n) * 64: words(dice.randrange(1, 125)) for n in range(1, 16)}
            entries = some(lambda n: card_entry("c%d" % n, "k: " + words(dice.randrange(1, 130)), recommendation=dice.choice((None, words(dice.randrange(1, 130))))), most)
            entries += some(lambda n: request_entry("q%d" % n, [words(dice.randrange(1, 130))], dice.choice((None, "Yes: it is cheap."))), most)
            entries += some(lambda n: gate_entry("g%d" % n, "plan", words(50), mover=dice.choice(("owner", None, "agent", "unknown")),
                                                 asked=dice.choice((None, hours_ago(1), hours_ago(90)))), most)
            merged = some(lambda n: merged_pr(n, title=dice.choice(("Land #3", "fix: x")), body=dice.choice(
                ("", "New for you: nothing new", "New for you: " + words(dice.randrange(1, 130))))), most)
            opened = some(lambda n: open_pr(n, title=dice.choice(("fix: x", words(dice.randrange(1, 130)))), intent=dice.choice((None, *texts)),
                                            draft=dice.random() < 0.5, hours=dice.randrange(60)), most)
            threads = some(lambda n: lead("t%d" % n, hours=dice.randrange(90)), most)
            lost = some(lambda n: lost_question("l%d" % n, decision=words(dice.randrange(1, 130))), most)
            errors = {key: "why" for key in fleet_view.UNREAD if dice.random() < 0.3}
            view = view_of(entries=entries, merged=merged, opened=opened, errors=errors, request_line=texts.get,
                           db={"threads": threads, "decisions_ended": lost, "approved_intents": set(list(texts)[:10])})
            pick = fleet_view.fit(view)
            lines, needs, groups = fleet_view.render(view, pick)
            with self.subTest(turn=turn):
                self.assertLessEqual(fleet_view.phone_lines(lines), 30, "\n".join(lines))
                self.assertEqual([need["n"] for need in needs], list(range(1, len(needs) + 1)))
                hidden = sum(int(b or a) - int(a) + 1 for a, b in re.findall(r"^(\d+)(?:–(\d+))?\. \d+ (?:question|request|alert)s?,", "\n".join(lines), re.M))
                self.assertEqual(pick["needs"] + hidden, len(needs))
                shown = {key: sum(line["n"] for line in view["parts"][key][: pick[key]]) for key, *_ in fleet_view.PARTS}
                left_out = int(re.search(r"^Not shown: (?:at least )?(\d+)", lines[-1])[1])
                self.assertEqual(left_out, sum(g["count"] for g in groups))
                # every record is in one place: a need, a line that is shown, or the one number (an approved request joins its pull requests)
                joined = sum(max(0, len(re.findall(r"\]\(", i)) - 1) for line in view["parts"]["next"] for i in line["items"])
                joined += sum(len(re.findall(r"\]\(", i)) - 1 for i in view["unplain"]["next"])
                self.assertEqual(len(needs) + sum(shown.values()) + left_out + joined, len(entries) + len(merged) + len(opened) + len(threads) + len(lost))

    def test_a_count_whose_source_failed_is_never_a_plain_number(self):
        cases = {"open_items": ("Needs you: not known", "Stuck: at least 0"), "gate_table": ("Needs you: not known", "Stuck: at least 0"),
                 "merged": ("New for you, merged in 24 h: not known",), "opened": ("Stuck: at least 0", "Next: not known"),
                 "threads": ("Needs you: at least 0", "Stuck: at least 0", "Next: not known"), "some_threads": ("Stuck: at least 0",)}
        for key in fleet_view.UNREAD:
            with self.subTest(source=key):
                text = "\n".join(screen(view_of(errors={key: "why"}))[0])
                self.assertIn("Could not be read: %s." % fleet_view.UNREAD[key][0], text)
                self.assertIn("Not shown: at least 0.", text)
                for heading in cases.get(key, ()):
                    self.assertIn("**%s**" % heading, text)
                self.assertEqual(text.count("not known") + text.count("at least"), len(cases.get(key, ())) + 1)

    def test_a_name_means_one_item_one_group_or_nothing(self):
        view = view_of(entries=[card_entry("r-1", "k: Go?"), card_entry("r-2", "k: Stop?")], merged=[merged_pr(n) for n in range(5)],
                       notes=["A note."])
        _, needs, groups = fleet_view.render(view, fleet_view.fit(view))
        shot = {"needs": needs, "groups": groups}
        for words, expected in (("2", ("item", ["r-2"])), ("1-2", ("item", ["r-1", "r-2"])), ("1–2", ("item", ["r-1", "r-2"])), ("5", ("finished", [])),
                                ("notes", ("notes", [])), ("Notes from the coordinator.", ("notes", [])), ("stuck", ("stuck", [])), ("nothing new", ("nothing-new", [])),
                                ("9", None), ("2-1", None), ("changes", None), ("nonsense", None), ("", None)):
            with self.subTest(words=words):
                found = fleet_view.resolve(shot, words)
                self.assertEqual(found and (found[0], [need["runId"] for need in found[1]]), expected)

    def test_an_answer_command_survives_a_quote_in_a_name(self):
        need = {"runId": "it's", "name": "a b", "reply_to": None}
        self.assertIn("--run 'it'\\''s' --wait 'a b' --id ans-it's-<n>", fleet_view.answer_lines(need, {"utc": NOW})[-1])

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
                rows = fleet_view.summary_entries([gate_entry("r-g", "ask", "Q?", mover=mover), card], {"r-c": "r-g:ask"}, [], {}, THEN)
                self.assertEqual([row["section"] for row in rows], places)
        rows = fleet_view.summary_entries([gate_entry("r-g", "ask", "Q?"), card], {"r-c": "r-gone:ask"}, [], {}, THEN)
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
                    GATE_MOVERS_PATH=str(self.dir / "gate-movers.json"), **extra)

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

    def approve(self, sha, first_line):
        self.add_run("d-" + sha[:4], "decision", "request", status="completed", ended_at="2026-12-01T10:00:00Z",
                     result={"key": "land-intent-%s" % sha, "outcome": "answered", "choice": "approve"})
        (self.dir / "intents").mkdir(exist_ok=True)
        (self.dir / "intents" / (sha + ".json")).write_text(json.dumps({"lines": [first_line]}), encoding="utf-8")

    def write_items(self, rows=None, raw=None):
        """open-items.json: the v1 document holding `rows` (items by key), or `raw` (bytes) exactly as given."""
        if raw is None:
            raw = json.dumps({"version": 1, "updatedAt": NOW, "items": rows}).encode()
        (self.state / "open-items.json").write_bytes(raw)


class CheckIn(FleetCase):
    def busy_day(self):
        """More of everything than one screen holds."""
        self.oi["json"]["stdout"] = json.dumps(
            [card_entry("r-pump", "pump: Start the pump tonight? It is dry.", recommendation="Yes: the tank is full.", asked="2026-12-08T09:00:00Z"),
             card_entry("r-shed", "shed: Paint the shed green? It is grey.", recommendation="No: wait for spring.", asked="2026-12-08T10:00:00Z")]
            + [request_entry("r-q%d" % n, ["The beds are watered at seven."]) for n in range(5)]
            + [gate_entry("r-agent", "ask", "Which hose?", mover="agent", asked="2026-12-08T10:00:00Z")])
        self.gh["merged"]["stdout"] = json.dumps(
            [merged_pr(1, body="New for you: The gate closes by itself after ten minutes."), merged_pr(2, body="New for you: nothing new")] + [merged_pr(n) for n in (3, 4, 5)])
        self.gh["opened"]["stdout"] = json.dumps([open_pr(6, intent=SHA_A, draft=False), open_pr(7), open_pr(8, title="Clean the pond filter", draft=False, hours=50)])
        self.approve(SHA_A, "1. The garden is watered before the sun is up.")
        self.add_thread("mcp:lead-a", "Garden lead", "Planting.", run_status="running")
        self.add_thread("mcp:lead-b", "Shed lead", "Stopped.", updated_at="2026-12-08T14:00:00Z")
        self.add_thread("mcp:lead-c", "Pond lead", "Idle: waits for fish", updated_at="2026-12-08T14:00:00Z")
        self.add_thread("mcp:lead-done", "Fence lead", "Done.", settled_at="2026-12-08T10:00:00Z")
        self.add_run("r-job", "change", "hose", status="running")
        self.state_md.write_text("# Coordinator State\n\n## Unsent FYIs\n- The plumber came.\n- The bill is paid.\n", encoding="utf-8")

    SCREEN = """\
**Needs you: 7**
1. Start the pump tonight?
→ Yes: the tank is full.
2. Paint the shed green?
→ No: wait for spring.
3–7. 5 requests, no recommendation yet

**New for you, merged in 24 h: 4**
- The gate closes by itself after ten minutes.
- 3 finished changes do not say plainly what is new for you.

**Stuck: 3**
- One task stopped 6 hours ago and did not say why.
- One agent has not answered for 10 hours.
- “Clean the pond filter” is ready but has not moved for 2 days.

**Next: 1**
- Being built: The garden is watered before the sun is up.

Not shown: 11, 3 with no plain description. Say “more”.
"""

    def test_the_whole_answer_is_read_without_scrolling(self):
        self.busy_day()
        done = self.run_view()
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout.replace("  \n", "\n"), self.SCREEN)
        self.assertLessEqual(fleet_view.phone_lines(done.stdout.splitlines()), 30)
        (row,) = self.rows()
        self.assertEqual({key: row[key] for key in ("action", "outcome", "thread", "needs", "needs_no_recommendation", "new", "stuck", "next", "finished",
                                                    "finished_no_line", "left_out", "left_out_no_plain", "leads_outside_hq", "errors")},
                         {"action": "check-in", "outcome": "ok", "thread": "thread-main", "needs": 7, "needs_no_recommendation": 5, "new": 4, "stuck": 3, "next": 1,
                          "finished": 5, "finished_no_line": 3, "left_out": 11, "left_out_no_plain": 3, "leads_outside_hq": 0, "errors": {}})
        self.assertEqual(row["lines"], fleet_view.phone_lines(done.stdout.splitlines()))
        self.assertNotIn("plumber", self.log.read_text())

    def test_more_says_what_the_one_number_is_made_of_and_the_parts_add_up(self):
        self.busy_day()
        self.view()
        text = self.view("--more")
        parts = [int(n) for n in re.findall(r"^- (\d+) ", text, re.M)]
        self.assertEqual((sum(parts), len(parts)), (11, 8), text)
        self.assertIn("**Waiting for you, the other 5**\n3. The beds are watered at seven.\n", text)
        self.assertIn("- 3 finished changes with no plain description yet\n", text)
        self.assertEqual({key: self.rows()[-1][key] for key in ("action", "name", "check_in")}, {"action": "more", "name": None, "check_in": self.rows()[0]["id"]})

    def test_an_item_in_full_says_what_each_answer_and_link_means(self):
        card = {"kind": "card", "runId": "r-1", "question": "Where does the pump go?", "askedAt": hours_ago(2), "links": [{"label": "The pump plan", "url": "https://example.org/plan"}],
                "choices": [{"value": "a", "description": "Move it to the pond"}, "b", {"value": "other", "description": "None of these", "requireReason": True}]}
        need = {**fleet_view.need_of(card), "n": 1}
        self.assertEqual(fleet_view.need_lines(need, THEN)[-6:], ["The pump plan: https://example.org/plan", "", "Answers:", "- a: Move it to the pond", "- b",
                                                                  "- other: None of these (needs a reason)"])

    def test_a_request_in_full_names_its_repository_what_it_reserves_and_an_old_plan_record(self):
        request = {"repo": "someone/garden", "lines": ["1. Water the beds."], "exclusions": [], "exceptions": ["spend", "work-machine"]}
        old = card_entry("r", "land-intent-%s: Approve this intent? %s" % (SHA_C, json.dumps(request)),
                         recommendation="Check the numbered lines and exclusions against the original request.\n\nPlan:\n- Delete the old hose.")
        lines = fleet_view.need_lines({**fleet_view.need_of(old), "n": 1}, THEN)
        self.assertEqual(lines[1:9], ["1. Water the beds.", "", "Repository: someone/garden", "Needs your yes for: spend, work-machine", "", "→ No recommendation yet.",
                                      "Also: Plan:", "- Delete the old hose."])

    def test_naming_a_line_or_a_number_shows_all_of_it(self):
        self.busy_day()
        self.view()
        self.assertEqual(self.view("--more", "closed"), "**1 thread closed**\n- [Fence lead](t3-thread://v2/env-test/mcp:lead-done)\n")
        self.assertIn("- [Pond lead](t3-thread://v2/env-test/mcp:lead-c): waits for fish\n", self.view("--more", "waiting", "on", "purpose"))
        self.assertEqual(self.view("--more", "stuck").count("\n- "), 3)
        self.assertEqual(self.view("--more", "3"), "**3. Request, 2 hours old**\n1. The beds are watered at seven.\n\nNot included:\n- No new pipes.\n\n"
                                                   "Examples:\n- The beds are wet at seven.\n\n→ No recommendation yet.\n\nAnswers:\n- yes\n- no (needs a reason)\n")
        self.assertEqual(self.view("--more", "1-2").count("Answers:"), 2)
        bad = self.run_view("--more", "nonsense")
        self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertIn("  closed           1 thread closed\n", bad.stderr)
        self.assertEqual([row.get("name") for row in self.rows()[1:]], ["closed", "held", "stuck", "item", "item", None])

    def test_a_number_means_the_list_that_was_shown_also_after_a_new_question(self):
        self.busy_day()
        self.view()
        new = card_entry("r-new", "new: Call the plumber?", recommendation="Yes: it leaks.", asked="2026-12-01T09:00:00Z")
        self.oi["json"]["stdout"] = json.dumps([new] + json.loads(self.oi["json"]["stdout"]))
        self.assertIn("1. Call the plumber?", self.view(T3CODE_THREAD_ID="thread-other"))
        text = self.view("--item", "1")
        self.assertIn("**1. Question, 11 hours old**\nStart the pump tonight? It is dry.\n\n→ Yes: the tank is full.\n", text)
        self.assertIn("From the check-in of 20:00.", text)
        self.assertEqual(self.rows()[-1]["item"], "r-pump")
        self.assertIn("    decision-answer send --run 'r-pump' --wait 'decision' --id ans-r-pump-<n> --choice '<choice>'\n", text)
        self.assertIn("--run 'r-new' ", self.view("--item", "1", T3CODE_THREAD_ID="thread-other"))
        for n in ("0", "8"):
            self.assertEqual(self.run_view("--item", n).returncode, 2)

    def test_a_change_that_does_not_say_what_is_new_is_counted(self):
        self.gh["merged"]["stdout"] = json.dumps([merged_pr(1), merged_pr(2, body="New for you: nothing new")])
        self.assertIn("Not shown: 2, 1 with no plain description.", self.view())
        self.assertEqual((self.rows()[0]["finished"], self.rows()[0]["finished_no_line"]), (2, 1))

    def test_finished_changes_without_a_plain_sentence_are_never_shown_as_nothing_new(self):
        for merged, number, line in ([merged_pr(1)], 1, "One finished change does not say"), ([merged_pr(n) for n in range(54)], 54, "54 finished changes do not say"):
            self.gh["merged"]["stdout"] = json.dumps(merged)
            self.assertIn("**New for you, merged in 24 h: %d**\n- %s plainly what is new for you.\n\n" % (number, line), self.view())
            self.assertEqual(self.view("--more", "new").count("\n- "), number)

    def test_a_quiet_day_says_so(self):
        self.assertEqual(self.view(), "**Needs you: 0**\n\n**New for you, merged in 24 h: 0**\n\n**Stuck: 0**\n\n**Next: 0**\n\nNot shown: 0.\n")
        self.assertEqual(self.view("--more"), "That was all.\n")
        self.assertEqual(self.run_view("--item", "1").returncode, 2)

    def test_github_that_does_not_answer_is_said_and_never_counted_as_nothing(self):
        self.busy_day()
        good = dict(self.gh)
        for name, spec in (("no network", {"exit": 1, "stderr": "error connecting to api.github.com"}), ("no JSON", {"stdout": "oops"}),
                           ("no list", {"stdout": "{}"}), ("too many to be all of them", {"stdout": json.dumps([merged_pr(1)] * 1000)})):
            with self.subTest(name=name):
                self.gh = {**good, "merged": spec}
                text = self.view()
                self.assertIn("**New for you, merged in 24 h: not known**", text)
                self.assertIn("Could not be read: finished changes.\nNot shown: at least ", text)
                row = self.rows()[-1]
                self.assertEqual((row["outcome"], row["new"], row["finished"], row["finished_no_line"], list(row["errors"])), ("partial", None, None, None, ["merged"]))
                self.assertEqual(self.view("--more", "new"), "**New for you, merged in 24 h: not known**\nNothing.\nCould not be read: finished changes.\n")
                self.assertTrue(self.view("--more").endswith("\nCould not be read: finished changes.\n"))
        self.gh = {**good, "opened": {"exit": 1, "stderr": "no"}}
        text = self.view()
        self.assertIn("**Next: not known**", text)
        self.assertIn("Could not be read: changes being built.", text)

    def test_github_is_asked_for_every_change_of_the_last_day(self):
        self.view()
        self.assertEqual(sorted(self.calls("gh")), [
            "search prs --owner @me --limit 1000 --merged --merged-at >=2026-12-07T20:00:00Z --json number,title,repository,body,closedAt",
            "search prs --owner @me --limit 1000 --state open --archived=false --json number,title,repository,body,isDraft,updatedAt"])

    def test_every_source_that_fails_is_said_and_the_others_still_show(self):
        self.busy_day()
        (self.dir / "actions.jsonl").mkdir()
        (self.state / "workflows.jsonl").mkdir()
        (self.state / "steward-threads.json").write_text("{", encoding="utf-8")
        self.write_items(raw=b"\xff")
        self.state_md.unlink()
        text = self.view()
        self.assertIn("1. Start the pump tonight?", text)
        self.assertIn("Could not be read: which threads are the standing agents', refused merges, alerts, notes from the Coordinator, how long jobs were paused.",
                      text)
        self.assertLessEqual(fleet_view.phone_lines(text.splitlines()), 30)
        self.assertEqual(sorted(self.rows()[-1]["errors"]), ["actions", "notes", "paused_since", "standing", "workflows"])
        self.oi["json"] = {"exit": 1, "stderr": "boom"}
        text = self.view(FLEET_VIEW_T3_DB=str(self.dir / "gone.sqlite"))
        for words in ("**Needs you: not known**", "**Stuck: at least 1**", "**Next: not known**", "questions and requests, threads and jobs"):
            self.assertIn(words, text)
        self.assertIsNone(self.rows()[-1]["needs"])

    def test_a_missing_gate_table_is_said_and_its_gates_need_you(self):
        self.oi["json"] = {"exit": 2, "stdout": json.dumps([gate_entry("r-g", "ask", "Which hose?", mover="unknown")]), "stderr": "open-items: Gate table missing: /x\n"}
        text = self.view()
        self.assertTrue(text.startswith("**Needs you: not known**\n1. 1 question, no recommendation yet\n"), text)
        self.assertIn("**Stuck: at least 0**", text)
        self.assertIn("Could not be read: who must answer each question.", text)
        self.assertEqual(self.rows()[0]["errors"], {"gate_table": "missing: /x"})

    def test_a_state_file_without_the_heading_for_notes_is_said(self):
        self.state_md.write_text("# Coordinator State\n\n- The plumber came.\n", encoding="utf-8")
        self.assertIn("Could not be read: notes from the Coordinator.", self.view())

    def test_the_notes_are_those_of_the_check_in_that_was_shown(self):
        self.busy_day()
        self.view()
        self.state_md.write_text(self.state_md.read_text() + "- A late note.\n", encoding="utf-8")
        self.assertEqual(self.view("--more", "notes"), "**2 notes from the Coordinator**\n- The plumber came.\n- The bill is paid.\n")

    def test_a_check_in_that_cannot_be_saved_is_not_shown(self):
        self.busy_day()
        (self.state / "check-ins").write_text("in the way", encoding="utf-8")
        done = self.run_view()
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("nothing was printed", done.stderr)
        self.assertEqual(self.rows()[-1]["outcome"], "failed")

    def test_the_saved_check_in_is_for_the_owner_only_and_more_needs_one(self):
        for args in (("--more",), ("--item", "1")):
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
        self.view()
        self.assertEqual((self.rows()[0]["stuck"], self.rows()[0]["leads_outside_hq"]), (1, 1))

    def test_bad_arguments_exit_2_and_read_nothing(self):
        for args, error in ((("--nope",), "unrecognized arguments"), (("--more", "--gate-measures"), "argument --gate-measures: not allowed with argument --more")):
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
        self.assertIn("1. Start the pump tonight?\n→ Yes: the tank is full.\n", text)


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
        return self.view("--catch-up", HOME=self.home())

    def test_nothing_after_the_owners_last_message_counts_as_read(self):
        self.say("08:00", "An older answer.")
        self.say("09:00", "Why is the pond green?", "owner")
        self.say("09:05", "Algae. Shall I buy a filter?")
        self.say("12:00", "Merged the hose change.", "agent")
        self.say("13:00", "The shed key is only with you:\n\n## Steps\n1. Bring it.")
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("last message before this question: 8 December 09:00, 11 hours ago.", text)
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
        text = self.material()
        self.assertIn("8 December 10:00", text)
        for gone in ("Water the beds", "Delete the garden", "sign-in-1"):
            self.assertNotIn(gone, text)

    def test_a_second_message_right_after_the_question_does_not_hide_what_came_before(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:50", "Catch me up please", "owner")
        self.say("19:51", "I am collecting it.")
        self.say("19:52", "and keep it short", "owner")
        text = self.material()
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_asking_twice_within_minutes_is_one_question(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:50", "catch me up", "owner")
        self.say("19:51", "Here is the list.")
        self.say("19:54", "catch me up should also cover the well", "owner")
        text = self.material()
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_an_addition_before_any_answer_is_part_of_the_question_however_late(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("10:00", "The well is dry.")
        self.say("19:00", "catch me up", "owner")
        self.say("19:40", "include the corrections too", "owner")
        text = self.material()
        self.assertIn("8 December 09:00", text)
        self.assertIn("> The well is dry.", text)

    def test_two_questions_hours_apart_repeat_the_answer_to_the_first(self):
        self.say("09:00", "Water the beds.", "owner")
        self.say("12:00", "catch me up", "owner")
        self.say("12:01", "The well is dry.")
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("8 December 12:00", text)
        self.assertIn("> The well is dry.", text)
        self.assertNotIn("Water the beds", text)

    def test_a_quote_is_its_words_and_not_its_address(self):
        self.say("09:00", "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=The+well%27s+dry+%281+%2B+1%29.&start=0&end=9&prefix=a&suffix=b) fix it", "owner")
        self.say("19:59", "catch me up", "owner")
        self.assertIn("> “The well's dry (1 + 1).” fix it\n", self.material())

    def test_unreacted_direct_question_survives_going_to_bed_and_repeated_catchups_until_reaction(self):
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z",
                    "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=10.+TextFold%2C+which+folds+long+texts.&start=0&end=39&prefix=a&suffix=b) what it's this?", "user", run_id="r-3514")
        add_message(self.con, "thread-main", "m-080549", "user", "2026-12-25T08:05:49.843Z", "going to bed", "user", run_id="r-3515")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z",
                    "TextFold is a free tool from your reading list. Advice: skip it.", "agent", run_id="r-3514")
        add_message(self.con, "thread-main", "m-160148", "assistant", "2026-12-25T16:01:48.673Z",
                    "Good morning. TextFold needs your choice.", "agent", run_id="r-3530")
        add_message(self.con, "thread-main", "m-164452", "user", "2026-12-25T16:44:52.637Z", "catch me up", "user", run_id="r-3531")

        first = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T16:45:00Z")
        self.assertIn("25 December 08:05", first)
        self.assertIn("# Direct questions from the owner not yet reacted to", first)
        self.assertIn("> “10. TextFold, which folds long texts.” what it's this?", first)
        self.assertIn("> TextFold is a free tool from your reading list. Advice: skip it.", first)
        unreacted = first.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertNotIn("Good morning. TextFold needs your choice.", unreacted)

        add_message(self.con, "thread-main", "m-164521", "assistant", "2026-12-25T16:45:21.727Z",
                    "Twelve questions need yes to all, and TextFold needs your choice.", "agent", run_id="r-3531")
        add_message(self.con, "thread-main", "m-173000", "user", "2026-12-25T17:30:00.000Z", "catch me up", "user", run_id="r-3532")
        second = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T17:30:10Z")
        unreacted2 = second.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertIn("what it's this?", unreacted2)
        self.assertIn("TextFold is a free tool from your reading list.", unreacted2)

        add_message(self.con, "thread-main", "m-181707", "user", "2026-12-25T18:17:07.864Z",
                    "[Assistant quote](t3-citation://v1/e/t/m-164521?text=Block+private+links%3F&start=0&end=20&prefix=a&suffix=b) yes block\n"
                    "yes unless commented on above\nit has a climate button", "user", run_id="r-3533")
        add_message(self.con, "thread-main", "m-190000", "user", "2026-12-25T19:00:00.000Z", "catch me up", "user", run_id="r-3534")
        third = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T19:00:10Z")
        unreacted3 = third.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertIn("what it's this?", unreacted3)
        self.assertIn("TextFold is a free tool from your reading list.", unreacted3)
        self.assertIn("going to bed", unreacted3)
        self.assertIn("Owner wrote after this, 25 December 18:17:", unreacted3)
        self.assertIn("yes unless commented on above", unreacted3)

        add_message(self.con, "thread-main", "m-190500", "user", "2026-12-25T19:05:00.000Z",
                    "[Assistant quote](t3-citation://v1/e/t/m-080808?text=Advice%3A+skip+it.&start=0&end=16&prefix=a&suffix=b) ok skip", "user", run_id="r-3535")
        add_message(self.con, "thread-main", "m-191000", "user", "2026-12-25T19:10:00.000Z", "catch me up", "user", run_id="r-3536")
        fourth = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T19:10:10Z")
        self.assertNotIn("# Direct questions from the owner not yet reacted to", fourth)
        last_log = json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((last_log["questions"], last_log["questions_unanswered"], last_log["questions_dropped_quote"], last_log["questions_dropped_card"]),
                         (0, 0, 1, 0))

    def test_direct_question_auto_drops_only_for_matching_card_answered_after_question(self):
        add_message(self.con, "thread-main", "m-080544", "user", "2026-12-25T08:05:44.409Z",
                    "[Assistant quote](t3-citation://v1/e/t/m%253A0?text=Install+TextFold+for+papers%3F&start=0&end=28&prefix=a&suffix=b)\nwhat it's this?",
                    "user", run_id="r-1")
        add_message(self.con, "thread-main", "m-080600", "user", "2026-12-25T08:06:00.000Z",
                    "Where did TextFold come from?", "user", run_id="r-2")
        add_message(self.con, "thread-main", "m-080630", "user", "2026-12-25T08:06:30.000Z",
                    "Approve this intent? Does it touch work?", "user", run_id="r-2b")
        add_message(self.con, "thread-main", "m-080808", "assistant", "2026-12-25T08:08:08.212Z",
                    "TextFold is a free tool from your reading list. Advice: skip it.", "agent", run_id="r-1")
        add_message(self.con, "thread-main", "m-080900", "assistant", "2026-12-25T08:09:00.000Z",
                    "You saved it from a blog post.", "agent", run_id="r-2")
        add_workflow(self.con, "run-tf", "decision", "decision textfold-20261225-1", "completed",
                     "2026-12-25T07:00:00.000Z", ended_at="2026-12-25T18:20:05.000Z",
                     asked={"key": "textfold-20261225-1", "decision": "Install TextFold for papers?", "recommendation": "Skip."},
                     result={"outcome": "answered", "key": "textfold-20261225-1", "choice": "skip"})
        add_workflow(self.con, "run-intent", "decision", "decision land-intent", "completed",
                     "2026-12-25T07:00:00.000Z", ended_at="2026-12-25T18:20:05.000Z",
                     asked={"key": "land-intent-" + SHA_A, "decision": "Approve this intent? Other change.", "recommendation": "Yes."},
                     result={"outcome": "answered", "key": "land-intent-" + SHA_A, "choice": "approve"})
        add_step(self.con, "run-tf", "decision", "ask", "2026-12-25T18:20:00.000Z")
        add_message(self.con, "thread-main", "m-182002", "user", "2026-12-25T18:20:02.000Z",
                    "Install TextFold for papers? Wait, did that really skip it?", "user", run_id="r-3")
        add_message(self.con, "thread-main", "m-190000", "user", "2026-12-25T19:00:00.000Z", "catch me up", "user", run_id="r-4")
        text = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T19:00:10Z")
        unreacted = text.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertNotIn("what it's this?", unreacted)
        self.assertIn("Where did TextFold come from?", unreacted)
        self.assertIn("Approve this intent? Does it touch work?", unreacted)
        self.assertIn("Wait, did that really skip it?", unreacted)
        last_log = json.loads(self.log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((last_log["questions"], last_log["questions_unanswered"], last_log["questions_dropped_card"]), (3, 2, 1))

    def test_partial_quote_of_multi_topic_or_multi_question_or_progress_reply_keeps_exchange(self):
        add_message(self.con, "thread-main", "m-q", "user", "2026-12-25T08:05:44.000Z",
                    "Will the camera run cooler? Is moving it planned?", "user", run_id="r-multi")
        add_message(self.con, "thread-main", "m-ans", "assistant", "2026-12-25T08:08:08.000Z",
                    "The camera runs cooler with higher fans.\n\nMoving it is not planned.", "agent", run_id="r-multi")
        add_message(self.con, "thread-main", "m-react", "user", "2026-12-25T09:00:00.000Z",
                    "[Assistant quote](t3-citation://v1/e/t/m-ans?text=Moving+it+is+not+planned.&start=0&end=25&prefix=a&suffix=b) ok",
                    "user", run_id="r-react")
        add_message(self.con, "thread-main", "m-prog-q", "user", "2026-12-25T09:10:00.000Z",
                    "Does the test pass?", "user", run_id="r-prog")
        add_message(self.con, "thread-main", "m-prog-1", "assistant", "2026-12-25T09:10:15.000Z",
                    "I am testing it now.", "agent", run_id="r-prog")
        add_message(self.con, "thread-main", "m-prog-react", "user", "2026-12-25T09:10:30.000Z",
                    "[Assistant quote](t3-citation://v1/e/t/m-prog-1?text=I+am+testing+it+now.&start=0&end=20&prefix=a&suffix=b) thanks",
                    "user", run_id="r-prog-react")
        add_message(self.con, "thread-main", "m-prog-2", "assistant", "2026-12-25T09:11:00.000Z",
                    "Yes, all tests passed.", "agent", run_id="r-prog")
        add_message(self.con, "thread-main", "m-cu", "user", "2026-12-25T10:00:00.000Z", "catch me up", "user", run_id="r-cu")
        text = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T10:00:10Z")
        unreacted = text.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertIn("Will the camera run cooler? Is moving it planned?", unreacted)
        self.assertIn("Does the test pass?", unreacted)
        self.assertIn("Yes, all tests passed.", unreacted)

    def test_unanswered_dictated_and_later_turn_corrected_answers_are_preserved(self):
        add_message(self.con, "thread-main", "m-pump", "user", "2026-12-25T09:00:00.000Z", "is this the best long term and scalable design", "user", run_id="r-pump")
        add_message(self.con, "thread-main", "m-ctx", "user", "2026-12-25T09:00:30.000Z", "more context please", "user", run_id="r-ctx")
        add_message(self.con, "thread-main", "m-link", "user", "2026-12-25T09:00:45.000Z", "https://example.test/watch?v=1", "user", run_id="r-link")
        add_message(self.con, "thread-main", "m-more", "user", "2026-12-25T09:01:00.000Z", "More than one pump stopped?", "user", run_id="r-more")
        add_message(self.con, "thread-main", "m-prog", "assistant", "2026-12-25T09:01:10.000Z", "Initial check says both pumps are fine.", "agent", run_id="r-more")
        add_message(self.con, "thread-main", "m-wake", "user", "2026-12-25T09:06:00.000Z", "From coordinator: north pump stopped.", "agent", run_id="r-wake")
        add_message(self.con, "thread-main", "m-corr", "assistant", "2026-12-25T09:06:10.000Z", "Correction: north pump stopped due to low voltage.", "agent", run_id="r-wake")
        add_message(self.con, "thread-main", "m-cu1", "user", "2026-12-25T09:10:00.000Z", "catch me up", "user", run_id="r-cu1")
        add_message(self.con, "thread-main", "m-cu1-ans", "assistant", "2026-12-25T09:10:15.000Z", "Here is your catch-up list.", "agent", run_id="r-cu1")
        add_message(self.con, "thread-main", "m-other", "user", "2026-12-25T09:15:00.000Z", "Looks good on the garden.", "user", run_id="r-other")
        add_message(self.con, "thread-main", "m-cu2", "user", "2026-12-25T09:20:00.000Z", "catch me up", "user", run_id="r-cu2")
        text = self.view("--catch-up", HOME=self.home(), FLEET_VIEW_NOW="2026-12-25T09:20:10Z")
        unreacted = text.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertIn("> is this the best long term and scalable design\n\nNot answered yet.", unreacted)
        self.assertIn("> more context please\n\nNot answered yet.", unreacted)
        self.assertNotIn("Asked, 25 December 09:00:\n> https://example.test/watch?v=1", unreacted)
        self.assertNotIn("Here is your catch-up list.", unreacted)
        self.assertIn("More than one pump stopped?", unreacted)
        self.assertIn("Later reply, 25 December 09:06:\n> Correction: north pump stopped due to low voltage.", unreacted)

    def test_unanswered_direct_question_is_flagged_until_answered_and_reacted_to(self):
        self.say("09:00", "Why did the pump stop?", "owner")
        self.say("19:50", "catch me up", "owner")
        self.say("19:52", "and keep it short", "owner")
        text = self.material()
        unreacted = text.split("# Direct questions from the owner not yet reacted to")[1].split("# Said in this chat")[0]
        self.assertIn("> Why did the pump stop?", unreacted)
        self.assertIn("Not answered yet.", unreacted)

    def test_every_open_question_is_there_in_full_and_its_number_can_be_answered(self):
        lines = ["1. The beds are watered at seven.", "2. The pump stops by itself."]
        self.oi["json"]["stdout"] = json.dumps(
            [request_entry("r-q%d" % n, lines, recommendation="Yes: the tank is full.") for n in range(9)]
            + [card_entry("r-key", "key: Bring the shed key? It is with you.", recommendation="Bring it on Friday.")])
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("# Waits for the owner: 10\n", text)
        self.assertEqual([text.count(part) for part in ("The beds are watered at seven.", "The pump stops by itself.", "It is with you.")], [9, 9, 1])
        shown = re.findall(r"^\*\*(\d+)\. (?:Question|Request)", text, re.M)
        self.assertEqual(shown, [str(n) for n in range(1, 11)])
        number = next(n for n in shown if "It is with you." in text.split("**%s. " % n)[1].split("\n**")[0])
        self.assertIn("--run 'r-key'", self.view("--item", number))
        self.assertIn("The beds are watered at seven.", self.view("--more", "9" if number != "9" else "8"))

    def test_merged_changes_go_back_to_the_last_message_also_past_a_day(self):
        add_message(self.con, "thread-main", "m-old", "user", "2026-12-06T09:00:00.000Z", "Good night.", "user")
        self.say("19:59", "catch me up", "owner")
        self.gh["merged"]["stdout"] = json.dumps([
            merged_pr(1, body="New for you: The gate closes by itself.", hours=50), merged_pr(2, body="New for you: nothing new"), merged_pr(3, title="Oil the hinge"),
            merged_pr(4, title="Land #3", hours=1), merged_pr(5, body="New for you: Too old.", hours=80)])
        text = self.material()
        self.assertIn("--merged-at >=2026-12-06T09:00:00Z", "\n".join(self.calls("gh")))
        merged = text.split("# Merged since then")[1]
        self.assertIn("- The gate closes by itself. (", merged)
        self.assertIn("- Does not say what is new: Oil the hinge (", merged)
        self.assertEqual(merged.count("\n- "), 2)
        (row,) = self.rows()
        self.assertEqual({key: row[key] for key in ("action", "outcome", "needs", "said", "merged", "hours", "errors")},
                         {"action": "catch-up", "outcome": "ok", "needs": 0, "said": 2, "merged": 2, "hours": 59.0, "errors": {}})
        self.assertNotIn("hinge", self.log.read_text())
        more = self.view("--more")  # still about the last day
        self.assertIn("- 1 finished change with no plain description yet\n", more)
        self.assertNotIn("new thing", more)

    def test_a_first_message_ever_still_gets_what_is_open(self):
        self.oi["json"]["stdout"] = json.dumps([card_entry("r-key", "key: Bring the shed key? It is with you.")])
        self.say("19:59", "catch me up", "owner")
        text = self.material()
        self.assertIn("last message before this question: none found.", text)
        self.assertIn("Bring the shed key?", text)

    def test_a_source_that_fails_is_said_and_the_others_still_show(self):
        self.say("19:59", "catch me up", "owner")
        self.oi["json"] = {"exit": 1, "stderr": "boom"}
        text = self.material()
        self.assertIn("# Waits for the owner: not known", text)
        self.assertIn("Could not be read: questions and requests.", text)
        self.gh["merged"] = {"exit": 1, "stderr": "boom"}
        self.assertIn("(merged does not mean installed)\nNot known.\n", self.material())
        self.assertRegex(self.view("--catch-up", FLEET_VIEW_T3_DB=str(self.dir / "none.sqlite")), r"Could not be read: .*what was said in this chat")

    def test_outside_a_chat_it_refuses(self):
        done = self.run_view("--catch-up", T3CODE_THREAD_ID="")
        self.assertEqual((done.returncode, done.stdout), (1, ""))
        self.assertIn("reads the chat that asked", done.stderr)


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
                {"utc": "2026-12-08T19:31:00Z", "outcome": "gate-park-refused"},
                {"utc": "bad", "outcome": "dup-refused"},
                {"utc": "2026-12-06T19:00:00Z", "outcome": "dup-refused"},
                {"utc": "2026-12-08T19:32:00Z", "outcome": "watchdog-something-failed"},
                {"utc": "2026-12-08T19:33:00Z", "outcome": ["not", "a", "string"]}]
        (self.state / "workflows.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        done = self.run_view("--gate-measures")
        self.assertEqual(done.returncode, 0, done.stderr)
        counts = self.rows()[0]["workflow_rows_24h"]
        self.assertEqual((counts["dup-refused"], counts["card-closed"], counts["gate-park-refused"]), (1, 1, 1))
        self.assertNotIn("card-superseded", counts)
        self.assertNotIn("supersede-error", counts)
        self.assertNotIn("watchdog-something-failed", counts)
        self.assertIn("last 24 h: gate-park-refused 1, dup-refused 1, card-closed 1", done.stdout)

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
    def test_missing_line_renders_on_screen_one_screen_two_and_detail_without_breaking_plain_rec(self):
        with_missing = {**card_entry("r-1", "k1: Approve the plan? Recommendation: Yes: keeps it small. Missing: Drops the off switch.",
                                     recommendation="Yes: keeps it small."), "missing": "Drops the off switch."}
        clean = card_entry("r-2", "k2: Merge the change? Recommendation: Yes: tests pass.", recommendation="Yes: tests pass.")
        view = view_of(entries=[with_missing, clean])
        lines, needs, _ = fleet_view.render(view, fleet_view.fit(view))
        text = "\n".join(lines)
        self.assertIn("1. Approve the plan?\n→ Yes: keeps it small.\nMissing: Drops the off switch.", text)
        self.assertIn("2. Merge the change?\n→ Yes: tests pass.", text)
        self.assertEqual(text.count("Missing:"), 1, "clean card renders nothing extra")
        detail_missing = "\n".join(fleet_view.need_lines(needs[0], THEN))
        self.assertIn("Missing: Drops the off switch.", detail_missing)
        self.assertNotIn("Missing:", "\n".join(fleet_view.need_lines(needs[1], THEN)))
        shot = {"needs": needs, "shown": 0, "groups": []}
        s2 = "\n".join(fleet_view.screen_two(shot, THEN))
        self.assertIn("Missing: Drops the off switch.", s2)
        self.assertEqual(s2.count("Missing:"), 1)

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
                    "data": {"key": "k1", "decision": "Approve design?", "recommendation": "Yes: small.", "missing": "Drops the off switch."},
                },
            },
            {
                "runId": "run-fold", "name": "decision", "kind": "decision", "askedAt": "2026-12-09T18:05:00.000Z", "thread": None,
                "request": {
                    "title": "k2: Approve plan? Recommendation: Yes: ready. Missing: Drops the cost log.",
                    "kind": "decision", "choices": ["yes", "no"], "choiceDetails": [{"value": "yes"}, {"value": "no"}],
                    "links": page,
                    "data": {"key": "k2", "decision": "Approve plan?", "recommendation": "Yes: ready.", "missing": "Drops the cost log."},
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
        lines, _, _ = fleet_view.render(view, fleet_view.fit(view))
        text = "\n".join(lines)
        self.assertIn("Approve design?\n→ Yes: small.\nMissing: Drops the off switch.", text)
        self.assertIn("Approve plan?\n→ Yes: ready.\nMissing: Drops the cost log.", text)


class Allowances(FleetCase):
    """--allowances prints the latest hourly allowance reading and headroom from workflows.jsonl."""

    def test_prints_latest_non_test_reading_with_lead_providers_first(self):
        wf = self.state / "workflows.jsonl"
        wf.write_text("\n".join(json.dumps(r) for r in [
            {"utc": "2026-12-08T18:00:00Z", "action": "allowances", "outcome": "ok", "allowances": [{"name": "Claude weekly allowance", "state": "ok", "left": 50, "perHour": 1.0, "mayUsePerHour": 2.0, "headroomPerHour": 1.0, "resetsAt": "2026-12-10T02:00:00.000Z"}]},
            {"utc": "2026-12-08T19:30:00Z", "action": "allowances", "outcome": "warned", "allowances": [
                {"name": "Cursor monthly allowance", "state": "ok", "left": 85, "perHour": 0.2, "mayUsePerHour": 1.3, "headroomPerHour": 1.1, "resetsAt": "2026-12-27T22:17:00.000Z"},
                {"name": "Codex weekly allowance", "state": "low", "left": 21, "perHour": 0.84, "mayUsePerHour": 0.50, "headroomPerHour": -0.34, "sessionLeft": 5, "sessionResetsAt": "2026-12-08T19:45:00.000Z", "resetsAt": "2026-12-10T22:21:00.000Z", "ageMinutes": 64},
                {"name": "Antigravity weekly allowance", "state": "low", "left": 67, "perHour": 8.28, "mayUsePerHour": 1.59, "headroomPerHour": -6.69, "sessionLeft": 7, "sessionResetsAt": "2026-12-08T22:00:00.000Z", "resetsAt": "2026-12-10T22:04:00.000Z", "ageMinutes": 52},
                {"name": "Claude weekly allowance", "state": "ok", "left": 45, "perHour": 1.10, "mayUsePerHour": 1.50, "headroomPerHour": 0.40, "sessionLeft": 82, "resetsAt": "2026-12-10T02:00:00.000Z", "ageMinutes": 0},
                {"name": "Antigravity weekly Claude and GPT allowance", "state": "not known", "why": "the reading is 2.5 hours old"},
            ]},
            {"utc": "2026-12-08T19:45:00Z", "action": "allowances", "test": True, "outcome": "warned", "allowances": [{"name": "Claude weekly allowance", "state": "low", "left": 1}]},
        ]) + "\n", encoding="utf-8")
        done = self.run_view("--allowances")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = done.stdout.splitlines()
        self.assertIn("2026-12-08 19:30Z, 30m ago", lines[0])
        self.assertEqual([l.split(":")[0].strip() for l in lines[1:4]], [
            "Claude weekly allowance", "Antigravity weekly allowance", "Codex weekly allowance",
        ])
        self.assertIn("headroom +0.40 pts/h (45% left, uses 1.10/h, may use 1.50/h, resets 2026-12-10 02:00Z)", lines[1])
        self.assertIn("headroom -6.69 pts/h (67% left, uses 8.28/h, may use 1.59/h, 5h: 7% left, resets 2026-12-10 22:04Z, reading 82m old, low)", lines[2])
        self.assertIn("headroom -0.34 pts/h (21% left, uses 0.84/h, may use 0.50/h, resets 2026-12-10 22:21Z, reading 94m old, low)", lines[3])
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


if __name__ == "__main__":
    unittest.main()
