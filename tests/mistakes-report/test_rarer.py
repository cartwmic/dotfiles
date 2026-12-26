"""The section "Do failures get rarer?": counting on made-up rows in memory, and the installed command with the real plane-item against a stand-in Plane and a stand-in gh.

Run: python3 tests/mistakes-report/test_rarer.py
"""
import html as htmllib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[2]
REPORT = REPO / "dot_local/share/mistakes-report"
sys.path.insert(0, str(REPORT))
import mistakes_report as mr  # noqa: E402
import process_week as pw  # noqa: E402
import rarer  # noqa: E402

NOW = datetime(2026, 11, 15, 8, 0, 0, tzinfo=timezone.utc)
WINS = mr.windows(NOW)
HOME_REPO = rarer.REPO


def at(days):
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def refusals(rule, *days):
    return [{"ts": at(d), "action": "refuse", "rule": rule, "tool": "Bash"} for d in days]


def checks(rule, outcome, *days):
    return [{"utc": at(d), "action": "stop", "rule": rule, "outcome": outcome, "cost_usd": 0.01, "mode": "once"} for d in days]


def landing(number, days, **extra):
    return {"ts": at(days), "action": "land", "stage": "result", "outcome": "merged", "run": "r%d" % number, "change_id": "c%d" % number, "repo": HOME_REPO, "prs": [number], "duration_ms": 0, "merge_sha": "c" * 40, **extra}


def read(rows, pick_all):
    """pick_all(where, now, lines): one of the two readers, on rows in memory. rows: {file: its rows}; a string is a raw line."""
    def lines(machine, name, tail=None):
        if name not in rows:
            raise FileNotFoundError(name)
        return [r if isinstance(r, str) else json.dumps(r) for r in rows[name]]
    return pick_all([pw.Machine("omarchy", "")], NOW, lines)


def logs(**rows):
    """The logs of process_week by their key. Each one that is given also has old rows, and one of now, so that it covers both weeks."""
    old = {"guard": refusals("old-rule", 60, 0), "models": checks("old-check", "pass", 60, 0), "land": []}
    return read({pw.CLOCK: [{"utc": at(0)}], **{pw.LOGS[k][0]: old[k] + sorted(v, key=lambda r: r if isinstance(r, str) else r.get("ts") or r["utc"]) for k, v in rows.items()}}, pw.read_process)


def item(title, *comments, group="unstarted"):
    """comments: (days ago, text)."""
    return {"key": "WORK-9", "title": title, "group": group}, [{"id": "c", "created_at": at(d), "text": text} for d, text in comments]


def board(items, **rows):
    return rarer.board(items, logs(**{"guard": [], "models": [], **rows}), WINS, NOW)


def shown(b):
    """[(title, this week, the week before)], None for a number that is not there."""
    return [(f.title, c["this"]["value"], c["last"]["value"]) for f, c in b["ranked"]]


NO_AGENTS = {"table": [], "changes": 0, "differed": 0, "unknown": 0, "same": False, "gaps": []}


def page(b, why="", a=NO_AGENTS, added=pw.cell(3)):
    return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", rarer.render(b, why, a, added, ""))).split())


BUSY = ({"key": "WORK-8", "title": "busy", "group": "unstarted"}, item("busy", (20, "Counted by: guard r"))[1])


class BoardTest(unittest.TestCase):
    def test_each_failure_has_its_count_of_both_weeks_the_most_frequent_first(self):
        b = board([item("few", (20, "Counted by: guard few-rule")), item("many", (20, "Counted by: agent-check many-check")),
                   item("seen", (20, "Counted by: seen"), (1, "Seen again: here"), (2, "Seen again: there"), (3, "It was seen again."), (9, "Seen again: before"))],
                  guard=refusals("few-rule", 1, 8, 9), models=checks("many-check", "refused", 1, 2, 3, 8) + checks("many-check", "pass", 1))
        self.assertEqual(shown(b), [("many", 3, 1), ("seen", 2, 1), ("few", 1, 2)])
        self.assertIn("many 3 1 seen 2 1 few 1 2", page(b))

    def test_high_harm_comes_before_a_higher_count(self):
        b = board([item("often", (20, "Counted by: guard often")), item("harm", (20, "Counted by: guard harm. Harm: high"))], guard=refusals("often", 1, 2, 3, 8) + refusals("harm", 1, 8))
        self.assertEqual(shown(b), [("harm", 1, 1), ("often", 3, 1)])

    def test_the_newest_line_says_how_it_is_counted_in_whatever_order_the_comments_come(self):
        b = board([item("a", (5, "Why it changed.\nCounted by: guard new-rule"), (20, "Counted by: seen. Harm: high"))], guard=refusals("new-rule", 1, 8))
        self.assertEqual((shown(b), b["ranked"][0][0].harm), ([("a", 1, 1)], False))

    def test_a_failure_with_no_line_is_not_counted_yet_and_never_zero(self):
        b = board([item("quiet", (20, "Counted by: seen")), item("new", (1, "I will say how later"))])
        self.assertEqual(shown(b), [("new", None, None), ("quiet", None, None)])
        self.assertIn("new not counted yet not counted yet", page(b))

    def test_a_number_that_a_source_cannot_give_is_not_measured(self):
        rule, seen = item("rule", (20, "Counted by: guard r")), item("seen", (20, "Counted by: seen"))
        seen[1].append({"id": "x", "created_at": "never", "text": "Seen again: x"})
        self.assertEqual(shown(board([rule])), [("rule", None, None)])                                        # no log names the rule: perhaps it is misspelled
        self.assertEqual(shown(board([rule], guard=refusals("r", 1, 8) + ["{cut off"])), [("rule", 1, 1)])
        self.assertEqual(shown(rarer.board([rule], logs(models=[]), WINS, NOW)), [("rule", None, None)])
        b = board([seen, (item("gone")[0], None), item("typo", (1, "Counted by: gaurd r"))])
        self.assertEqual(sorted(shown(b)), [("gone", None, None), ("seen", None, None), ("typo", None, None)])
        text = page(b)
        self.assertIn("An item could not be read, so this page does not say which failure comes next.", text)
        self.assertIn("gone not measured: its item on the board could not be read", text)
        self.assertIn("Comments or lines on the board that could not be read: 2.", text)

    def test_a_finished_failure_that_happens_again_came_back(self):
        def finished(title, *more):
            return item(title, (90, "Counted by: guard r"), *more, group="completed")
        done = "What the owner now has, checked against their words: a check"
        b = board([finished("recent", (20, done)), finished("long ago", (29, done)), finished("by hand")], guard=refusals("r", 1, 2))
        self.assertEqual((shown(b), [f.title for f, _ in b["back"]], b["undated"]), ([("long ago", 2, None), ("recent", 2, None)], ["recent", "long ago"], ["by hand"]))
        self.assertIn("“recent” came back: 2 times this week after it was finished on 26 Oct.", page(b))
        self.assertEqual(board([finished("recent", (20, done))], guard=refusals("r", 9))["back"], [])
        b = board([finished("two days ago", (2, done))], guard=refusals("r", 3, 4))
        self.assertEqual((b["back"], b["ranked"]), ([], []), "it happened before it was finished")

    def test_the_first_that_nobody_has_happened_this_week(self):
        quiet, busy = item("quiet", (20, "Counted by: guard q. Harm: high")), item("busy", (20, "Counted by: guard r"))
        rows = {"guard": refusals("q", 9) + refusals("r", 1, 2)}
        b = board([quiet, busy], **rows)
        self.assertEqual((shown(b), b["todo"]), ([("busy", 2, None), ("quiet", 0, 1)], ["The first that nobody has: “busy” (WORK-9), 2 times this week."]))
        self.assertIn("The first that nobody has: “busy” (WORK-9), 2 times this week.", page(b))
        b = board([({**quiet[0], "group": "started"}, quiet[1]), busy], **rows)
        self.assertEqual(b["todo"], ["“quiet” (WORK-9, high harm) is in work, and no “Given to:” line says since when.", "The first that nobody has: “busy” (WORK-9), 2 times this week."])
        self.assertIn("Nothing to repair", page(board([quiet], **rows)))
        done = item("done", (90, "Counted by: guard r"), (20, "What the owner now has, checked against their words: x"), group="completed")
        self.assertEqual(board([quiet, done], **rows)["todo"], ["The first that nobody has: “done” (WORK-9), 2 times this week."], "a finished one that came back can win")

    def work(self, *comments, before=(), this=()):
        """The sentence for an item in work and whether it can be finished. before, this: days ago of its refusals."""
        b = board([item("mine", (60, "Counted by: guard q"), *comments, group="started"), BUSY], guard=refusals("q", 70, *before, *this) + refusals("r", 1))
        self.assertEqual(b["todo"][1:], ["The first that nobody has: “busy” (WORK-8), once this week."], "named whatever the other one does")
        return b["todo"][0], b["fell"].get("WORK-9")

    def test_an_item_in_work_shows_both_counts_and_can_be_finished_when_it_got_rarer(self):
        given, case = (20, "Given to: a"), (12, "Has a case: x")
        self.assertEqual(self.work(given, case, before=(21, 22, 23), this=(1,)), ("“mine” (WORK-9) was given out on 26 Oct: 3 times in the week before, once this week. It can be finished.", [3, 1]))
        for more in ({"before": (21,), "this": (1,)}, {"this": (1,)}):
            self.assertEqual(self.work(given, case, **more)[1], None, more)
        self.assertEqual(self.work(given, case)[1], None, "a rare one that was quiet in both weeks: nothing shows that it is repaired")
        self.assertEqual(self.work(given, case, before=(21,))[1], [1, 0])
        self.assertIn("no “Has a case:” line since then", self.work(given, before=(21, 22))[0])
        self.assertIn("no “Given to:” line", self.work(case)[0])
        self.assertEqual(self.work(given, (3, "Has a case: x"), before=(21, 22, 23), this=(1,))[1], None, "live for three days only")

    def test_a_failure_that_nobody_counted_yet_is_not_measured(self):
        cells = lambda *lines: [(c["this"]["value"], c["last"]["value"]) for _, c in board([item("a", (3, "Counted by: seen"), *lines)])["ranked"]]  # noqa: E731
        self.assertEqual(cells(), [(None, None)], "put on the board, and no “Seen again:” yet")
        self.assertEqual(cells((2, "Seen again (2): x")), [(2, None)], "the counting began this week")
        self.assertEqual(cells((9, "Seen again: x")), [(0, 1)])

    def test_what_could_not_be_read_is_not_called_missing(self):
        broken = {"id": "c", "created_at": None, "text": "Given to: a"}
        child, comments = item("mine", (20, "Counted by: guard r"), group="started")
        self.assertIn("is in work. 1 of its comments or lines could not be read.", board([(child, [*comments, broken])])["todo"][0])
        gone = board([({"key": "WORK-9", "title": "gone", "group": "cancelled"}, None)])
        self.assertEqual((shown(gone), gone["unknown"]), ([("gone", None, None)], ["gone"]))

    def test_a_cancelled_failure_stays_on_the_page(self):
        left = board([item("hidden", (20, "Counted by: guard r"), group="cancelled"), item("no failure", group="cancelled")], guard=refusals("r", 1))
        self.assertEqual((shown(left), left["todo"]), ([("hidden", 1, None)], ["The first that nobody has: “hidden” (WORK-9), once this week."]))

    def test_one_that_the_owner_closed_comes_back_only_when_it_happens_more_often(self):
        closed = item("rare", (40, "Counted by: guard r"), (3, "What the owner now has, checked against their words: enough\nClosed by the owner: let it be"), group="completed")
        back = lambda *days: [f.title for f, _ in board([closed], guard=refusals("r", *days))["back"]]  # noqa: E731
        self.assertEqual((back(4, 5, 1), back(4, 1, 2)), ([], ["rare"]))

    def test_the_state_is_the_step_of_each_repair_and_not_its_counts(self):
        counted, given = (60, "Counted by: guard r"), (20, "Given to: a")
        state = lambda n, *lines, group="started", before=(21, 22, 23, 24): board([item("mine", counted, *lines, group=group)], guard=refusals("r", *[1] * n, *before))["state"]  # noqa: E731
        self.assertEqual(state(1, given), state(3, given))
        self.assertEqual(state(1, given), {"WORK-9": "no case", "nobody has": None})
        step = lambda *a, **k: state(*a, **k)["WORK-9"]  # noqa: E731
        self.assertEqual([step(1), step(1, given, (6, "Has a case: x")), step(1, given, (8, "Has a case: x")), step(9, given, (8, "Has a case: x"))], ["no date", "live", "can be finished", "not rarer"])
        self.assertEqual(state(1, given, (8, "Has a case: x"), before=())["WORK-9"], "no week to compare", "the counting began with the repair")
        self.assertEqual(board([item("mine", given, (8, "Has a case: x"), group="started")])["state"]["WORK-9"], "not measured", "nobody said how it is counted")
        self.assertEqual(state(1, group="unstarted"), {"nobody has": "WORK-9"})
        unread = board([({"key": "WORK-9", "title": "a", "group": "started"}, None)])["state"]
        self.assertEqual(unread, {"WORK-9": "?", "nobody has": "?"})
        some = board([item("open", counted), ({"key": "WORK-8", "title": "b", "group": "completed"}, None)], guard=refusals("r", 1, 2))
        self.assertEqual((some["todo"], "does not say which failure comes next" in page(some), "Nothing to repair" in page(some)), ([], True, False))

    def test_a_week_that_is_not_measured_is_not_a_quiet_one(self):
        b = board([item("mine", (60, "Counted by: agent-check q"), (20, "Given to: a"), (12, "Has a case: x"), group="started")], models=checks("q", "refused", 21, 22))
        self.assertIn("not measured this week. It cannot be finished yet", b["todo"][0])

    def test_one_that_came_back_cannot_be_finished_with_what_was_measured_before(self):
        old = ((40, "Given to: a"), (35, "Has a case: x"), (20, "What the owner now has, checked against their words: x\nHappened 1 times in the week it was finished."))
        self.assertEqual(self.work(*old, (3, "Given to: b"), before=(41, 42, 43), this=(4, 5))[1], None)
        reopened = item("mine", (60, "Counted by: guard q. Harm: high"), *old, group="started")
        b = board([reopened, BUSY], guard=refusals("q", 70, 1) + refusals("r", 1, 2))
        self.assertEqual(b["todo"], ["The first that nobody has: “mine” (WORK-9), once this week, high harm."], "reopened, and not given to anybody")
        self.assertEqual(self.work(*old, (20, "Given to: b"), before=(21, 22, 23), this=(1,))[1], None, "the case of the repair before")
        self.assertEqual(self.work(*old, (18, "Given to: b"), (8, "Has a case: x"), before=(18.5, 19, 19.5), this=(1,))[1], [3, 1])

    def test_a_count_that_began_with_the_repair_is_no_drop_until_a_new_line_gives_it_a_week(self):
        def fell(*more, this=(1,)):
            b = board([item("mine", (30, "Counted by: guard q\nGiven to: a"), (29, "Has a case: x"), *more, group="started")], guard=refusals("q", 29, 13, 14, *this))
            return b["fell"], b["todo"][0]
        self.assertEqual(fell()[0], {})
        self.assertIn("not measured in the week before, once this week. It cannot be finished yet", fell()[1])
        self.assertEqual(fell((12, "Given to: a"), (11, "Has a case: x"))[0], {"WORK-9": [2, 1]})
        self.assertEqual(fell(this=())[0], {}, "it did not happen this week, and the week before was not measured")
        self.assertEqual(fell((12, "Given to: a\nHas a case: x"))[0], {"WORK-9": [2, 1]}, "both lines in one comment")
        self.assertIn("could not be read", board([({"key": "WORK-9", "title": "a", "group": "started"}, None)])["todo"][0])

    def test_one_comment_can_say_that_it_happened_several_times(self):
        self.assertEqual(shown(board([item("one comment", (1, "Counted by: seen. Harm: high\nSeen again (3): in one day"))])), [("one comment", 3, None)])
        b = board([item("new", (1, "Counted by: seen"), (1, "Seen again (3): in one day"), (2, "Seen again: once"), (9, "Seen again (5): before"))])
        self.assertEqual(shown(b), [("new", 4, 5)])


class NotMovedTest(unittest.TestCase):
    def lines(self, this, last, group="unstarted", extra=()):
        b = board([item("Agents wait in a loop", (20, "Counted by: guard r"), group=group), *extra], guard=refusals("r", 30, *[1] * this, *[8] * last))
        return rarer.first_lines(b, NO_AGENTS)

    def test_a_top_failure_that_is_not_rarer_is_named_first(self):
        self.assertEqual(self.lines(3, 2), ["The most frequent failure has not moved for a week: “Agents wait in a loop” happened 3 times this week and 2 times the week before, and nobody is working on it."])
        self.assertEqual(len(self.lines(2, 2)), 1)

    def test_nothing_is_said_when_it_got_rarer_or_did_not_happen(self):
        self.assertEqual([self.lines(1, 2), self.lines(0, 0)], [[], []])

    def test_a_rare_one_with_high_harm_at_the_top_does_not_hide_it(self):
        rare = lambda *days: item("rare", (20, "Counted by: seen. Harm: high"), *[(d, "Seen again: x") for d in days])  # noqa: E731
        self.assertIn("The most frequent failure has not moved for a week: “Agents wait", self.lines(3, 2, extra=[rare(1)])[0])
        self.assertIn("The failure at the top of the list has not moved for a week: “rare”", self.lines(2, 5, extra=[rare(1, 8)])[0])

    def test_of_two_equally_frequent_ones_the_one_that_stayed_level_is_named(self):
        b = board([item("a fell", (20, "Counted by: guard r")), item("b stayed", (20, "Counted by: guard q"))], guard=refusals("r", 30, 1, 8, 9) + refusals("q", 30, 2, 8))
        self.assertIn("“b stayed”", rarer.first_lines(b, NO_AGENTS)[0])

    def test_a_repair_that_takes_long_does_not_hide_it(self):
        self.assertTrue(self.lines(3, 2, "started")[0].endswith("2 times the week before, and its repair is not finished."))

    def test_one_that_was_only_reopened_has_nobody_working_on_it(self):
        back = item("mine", (60, "Counted by: guard r"), (40, "Given to: a"), (20, "What the owner now has, checked against their words: x"), group="started")
        b = board([back], guard=refusals("r", 70, 1, 2, 8))
        self.assertTrue(rarer.first_lines(b, NO_AGENTS)[0].endswith("and nobody is working on it."))

    def test_a_failure_that_is_new_this_week_is_not_called_unmoved(self):
        self.assertEqual(self.lines(3, 0), [])

    def test_a_failure_with_no_count_does_not_hide_it(self):
        self.assertEqual(len(self.lines(3, 2, extra=[item("no count", (3, "Counted by: guard nothing. Harm: high"))])), 1)

    def test_a_week_that_was_not_measured_is_not_compared(self):
        b = board([item("new rule", (20, "Counted by: guard r"))], guard=refusals("r", 1, 2))
        self.assertEqual((shown(b), rarer.first_lines(b, NO_AGENTS)), ([("new rule", 2, None)], []))


class CaseCameBackTest(unittest.TestCase):
    def finished(self, *days, more=()):
        return board([item("It lost a file", (90, "Counted by: guard r"), (30, "Has a case: lost-file"), (20, "What the owner now has, checked against their words: x\nHappened 3 times in the week it was finished."), *more, group="completed")],
                     guard=refusals("r", 60, *days))

    def test_more_often_than_it_was_finished_with_comes_back_to_the_owner_and_to_a_repair(self):
        b = self.finished(1, 1, 2, 2)
        self.assertEqual((b["returned"], [f.title for f, _ in b["back"]], len(b["todo"])), (["It lost a file"], ["It lost a file"], 1))
        self.assertEqual(rarer.first_lines(b, NO_AGENTS)[-1:], ["Failures that have a case and came back: 1 (“It lost a file”). The owner decides whether this goes on."])
        self.assertIn("Failures that have a case and came back: 1 (“It lost a file”). The owner decides whether this goes on.", page(b))

    def test_one_that_stays_low_did_not_come_back_and_keeps_its_count_on_the_page(self):
        b = self.finished(1, 1, 2, 8)
        self.assertEqual((b["returned"], b["back"], b["todo"]), ([], [], []))
        self.assertIn("It lost a file finished 3 1", page(b))

    def test_an_open_one_did_not_come_back(self):
        self.assertEqual(board([item("a", (90, "Counted by: guard r"), (30, "Has a case: x"))], guard=refusals("r", 60, 1))["returned"], [])

    def test_an_unknown_count_is_not_a_zero(self):
        b = board([item("It lost a file", (90, "Counted by: guard r"), (30, "Has a case: lost-file"), group="completed")])
        self.assertIn("Failures that have a case and came back: not measured. Not known for “It lost a file”.", page(b))


def run(agent, version, day, **outcomes):
    """One run of an agent's cases: case name -> outcome. Its key is that of the version."""
    return [{"utc": at(day), "workflow": "agent-cases", "action": "case", "agent": agent, "case": c.replace("_", "-"), "control": False, "model": "made-up", "version": version, "key": "k-%s" % version, "outcome": o}
            for c, o in outcomes.items()]


def agents(*runs, raw=()):
    rows = sorted((r for rows in runs for r in rows), key=lambda r: r["utc"])
    return rarer.agents(read({pw.CLOCK: [{"utc": at(90), "workflow": "hourly"}, *rows, *raw]}, rarer.read_cases), WINS)


class AgentsTest(unittest.TestCase):
    def test_right_of_answered_in_the_newest_version_of_this_week_and_before(self):
        a = agents(run("lead", "v1", 30, a="wrong", b="wrong"), run("lead", "v2", 9, a="right", b="wrong", c="no-answer"),
                   run("lead", "v3", 3, a="wrong", b="wrong"), run("lead", "v4", 1, a="right", b="right", c="no-answer", d="no-grade"), run("scout", "v1", 9, a="right"))
        self.assertEqual(a["table"], [("lead", "2 of 2; 1 with no answer; 1 not graded", "1 of 2; 1 with no answer"), ("scout", "not run this week", "1 of 1; 0 with no answer")])
        self.assertIn("lead 2 of 2; 1 with no answer; 1 not graded 1 of 2; 1 with no answer", page(None, "Not set up.", a))

    def test_no_rows_a_missing_log_and_a_wrong_row_are_three_things(self):
        self.assertIn("No cases run yet.", page(None, "", agents()))
        text = page(None, "", rarer.agents(read({}, rarer.read_cases), WINS))
        self.assertIn("Not measured: the agents' case log is missing.", text)
        self.assertIn("Changes to agents with cases since the start: not measured.", text)
        good = run("lead", "v1", 1, a="right")
        wrong = [{**good[0], "outcome": "maybe"}, {**good[0], "agent": None}, {**good[0], "key": 5}, '{"workflow": "agent-cases", "act']
        self.assertIn("1 of 1; 0 with no answer not run before this week Each figure is of the newest version that was run in that time. Not in these figures: 4 rows of the agents' case log could not be read.",
                      page(None, "", agents(good, raw=wrong)))
        self.assertIn("Not measured: 4 rows", page(None, "", agents(raw=wrong)))

    def test_five_changes_that_made_no_difference_come_back_to_the_owner(self):
        same = [run("lead" if n % 2 else "scout", "v%d" % n, 40 - n, a="right", b="wrong") for n in range(1, 8)]        # 3 changes to each agent at most: 5 in all
        a = agents(*same)
        self.assertEqual((a["changes"], a["differed"], a["same"]), (5, 0, True))
        self.assertEqual(rarer.first_lines(None, a), ["The newest 5 changes to agents made no difference to any case. The owner decides whether this goes on."])
        self.assertIn("since the start: 5, each pull request once; in 0 of them a case came out differently. The newest 5 all came out the same. The owner decides", page(None, "", a))
        self.assertFalse(agents(*same[:-1])["same"])
        a = agents(*same, run("lead", "v8", 1, a="wrong", b="wrong"))
        self.assertEqual((a["changes"], a["differed"], a["same"], rarer.first_lines(None, a)), (6, 1, False, []))

    def test_a_case_that_is_right_more_often_made_a_difference(self):
        def three(version, day, *outcomes):
            return [r for o in outcomes for r in run("lead", version, day, a=o)]
        a = agents(three("v1", 9, "wrong", "wrong", "right"), three("v2", 8, "right", "right", "right"))
        self.assertEqual((a["changes"], a["differed"]), (1, 1))
        self.assertEqual(agents(three("v1", 9, "wrong", "right"), three("v2", 8, "right", "wrong"))["differed"], 0)

    def test_imported_building_rows_are_skipped_on_the_page(self):
        building = [{**r, "why": "building"} for r in run("building-alone", "v1", 1, a="right") + run("building-alone", "v2", 1, a="wrong")]
        a = agents(run("lead", "v1", 1, a="right"), building)
        self.assertEqual([row[0] for row in a["table"]], ["lead"])
        self.assertEqual(a["changes"], 0)

    def test_the_drafts_of_one_pull_request_are_one_change(self):
        def pr(n, *versions):
            return [{**r, "pr": n, "old": version == "base"} for version, day, b in versions for r in run("lead", version, day, a="right", b=b)]
        drafts = pr(7, ("base", 30, "wrong"), ("d1", 29, "wrong"), ("d2", 28, "wrong"), ("d3", 27, "wrong"), ("d4", 26, "wrong"), ("d5", 25, "wrong"), ("d6", 24, "wrong"))
        a = agents(drafts)
        self.assertEqual((a["changes"], a["differed"], a["same"]), (1, 0, False))
        a = agents(drafts, pr(8, ("e1", 20, "wrong"), ("e2", 18, "right")), pr(9, ("f1", 19, "wrong")))                # two at the same time: 9 ended first and left it wrong, 8 ended with it right
        self.assertEqual((a["changes"], a["differed"]), (3, 1))

    def test_a_pull_request_that_changes_two_agents_is_one_change(self):
        def two(n, day, lead):
            return [{**r, "pr": n} for r in run("lead", "v%d" % n, day, a=lead) + run("scout", "v%d" % n, day, a="right")]
        a = agents(two(1, 30, "right"), two(2, 29, "right"), two(3, 28, "wrong"))
        self.assertEqual((a["changes"], a["differed"], a["unknown"]), (2, 1, 0))

    def test_each_model_is_compared_with_itself(self):
        def both(version, day, times):
            return [{**r, "model": m, "key": m + version} for m, o, n in (("x", "wrong", times), ("y", "right", 3)) for _ in range(n) for r in run("reviewer", version, day, a=o)]
        self.assertEqual(agents(both("v1", 9, 3), both("v2", 8, 6))["differed"], 0)

    def test_the_old_text_is_before_even_when_its_answers_come_last(self):
        first, new = run("lead", "v0", 30, a="wrong"), run("lead", "v2", 20, a="right")
        old = [{**r, "old": True} for r in run("lead", "v1", 19, a="wrong")]
        a = agents(first, *[[{**r, "pr": 7} for r in rows] for rows in (new, old)])
        self.assertEqual((a["changes"], a["differed"]), (1, 1))

    def test_a_last_draft_with_no_answer_does_not_get_the_answer_of_the_draft_before(self):
        drafts = [{**r, "pr": 7} for r in run("lead", "d1", 9, a="right", b="right") + run("lead", "d2", 8, a="no-answer", b="right")]
        a = agents(run("lead", "v1", 20, a="wrong", b="right"), drafts)
        self.assertEqual((a["changes"], a["differed"]), (1, 0))

    def test_rows_that_do_not_name_the_old_text_take_the_first_one_as_before(self):
        a = agents([{**r, "pr": 7} for r in run("lead", "v1", 9, a="wrong") + run("lead", "v2", 8, a="right")])
        self.assertEqual((a["changes"], a["differed"]), (1, 1))

    def test_another_model_for_an_agent_is_a_change(self):
        def on(model, version, day, a):
            return [{**r, "model": model, "key": model} for r in run("lead", version, day, a=a)]
        a = agents(on("x", "v1", 9, "wrong"), on("y", "v1b", 8, "right"), on("x", "v1c", 7, "right"))
        self.assertEqual((a["changes"], a["differed"]), (2, 1))

    def test_what_is_a_change(self):
        first = run("lead", "v1", 9, a="right")
        same_key = [{**r, "key": "k-v1"} for r in run("lead", "v2", 8, a="right")]
        self.assertEqual(agents(first, same_key)["changes"], 0)
        self.assertEqual(agents(first, run("lead", "v2", 8, a="no-answer"))["changes"], 0)
        a = agents(first, run("lead", "v2", 8, a="no-answer", b="right"))
        self.assertEqual((a["changes"], a["differed"], a["unknown"]), (1, 0, 1))


class FakeGitHub:
    """prs: {number: (title, body, lines deleted, files)}."""

    def __init__(self, prs):
        self.prs, self.asked = prs, []

    def __call__(self, cmd):
        if cmd[1] == "pr":
            return [{"number": n, "title": t, "body": b, "deletions": d} for n, (t, b, d, _) in sorted(self.prs.items(), reverse=True)]
        n = int(re.search(r"pulls/(\d+)/files", cmd[-1])[1])
        self.asked.append(n)
        return [[{"filename": f, "status": s} for f, s in self.prs[n][3]]]


def tests_only(title="t"):
    return (title, "", 0, [("tests/a/test_x.py", "added"), ("tests/README.md", "modified")])


class AddedTestsTest(unittest.TestCase):
    def count(self, prs, extra=(), ask=None):
        self.github = FakeGitHub(prs)
        rows = [landing(n, 50 - n) for n in prs] + list(extra)
        return rarer.added_tests(logs(land=rows)["land"], NOW, ask or self.github)

    def test_only_changes_that_add_tests_are_in_the_row(self):
        prs = {1: tests_only(), 2: tests_only(), 3: ("code", "", 0, [("tests/a.py", "added"), ("src/a.py", "modified")]), 4: ("cut", "", 2, [("tests/a.py", "modified")]),
               5: ("moved", "", 0, [("tests/a.py", "renamed")]), 6: tests_only(), 8: ("text", "", 0, [("tests/README.md", "modified")]), 7: ("other", "", 0, [("tests-old/a.py", "added")])}
        cell, since, fault = self.count(prs)
        self.assertEqual((cell["value"], since, fault), (3, "27 Sep", ""))
        self.assertIn("none named as the cause of a fault: 3 10 in a row are needed before the owner is asked.", page(None, "", added=cell))

    def test_a_reverted_one_ends_the_row(self):
        for title, body in (("Revert #2", ""), ('Revert "two"', ""), ("Revert the second", "Reverts %s#2" % HOME_REPO)):
            prs = {1: tests_only("one"), 2: tests_only("two"), 3: tests_only("three"), 4: (title, body, 9, [])}
            self.assertEqual(self.count(prs)[0]["value"], 1, title)
        for title, body in (("Revert #2 of another place", "Reverts other/repo#3"), ("Not a revert of #3", ""), ('Revert "Revert "three""', "")):
            prs = {2: tests_only("two"), 3: tests_only("three"), 4: (title, body, 9, [])}
            self.assertEqual(self.count(prs)[0]["value"], 1 if "#2" in title else 2, title)

    def test_a_change_that_is_made_again_after_its_revert_is_not_the_reverted_one(self):
        self.assertEqual(self.count({1: tests_only("two"), 2: ('Revert "two"', "", 9, []), 3: tests_only("two")})[0]["value"], 1)

    def test_one_that_caused_a_fault_ends_the_row(self):
        three = {1: tests_only(), 2: tests_only(), 3: tests_only()}
        self.assertEqual(self.count({**three, 4: ("fix", "Words.\r\nCaused by: #2, it hid a fault. A reviewer had named it: no\r\n", 1, [])})[0]["value"], 1)
        self.assertEqual(self.count({**three, 4: ("fix", "Caused by: other/repo#2, a fault", 1, [])})[0]["value"], 3)
        logged = {**landing(8, 1), "repo": "o/app", "action": "caused-by", "stage": "after-merge", "outcome": "fault", "pr": 8, "cause": HOME_REPO + "#2", "named": None}
        self.assertEqual(self.count(three, [logged])[0]["value"], 1)                       # a repair in another repository

    def test_ten_are_enough_to_ask_and_no_more_are_read(self):
        cell = self.count({n: tests_only() for n in range(1, 15)})[0]
        self.assertEqual((cell["value"], len(self.github.asked)), (10, 10))
        self.assertIn("at least 10 10 in a row are needed", page(None, "", added=cell))

    def test_it_is_not_measured_when_a_source_cannot_be_read(self):
        def broken(cmd):
            raise rarer.Unread("gh exited 1: made-up reason")
        cell, _, fault = self.count({1: tests_only()}, ask=broken)
        self.assertEqual((cell["value"], cell["gap"], "made-up reason" in fault), (None, "GitHub could not be read", True))
        self.assertNotIn("made-up reason", page(None, "", added=cell))
        self.assertEqual(self.count({1: tests_only()}, ask=lambda cmd: [])[0]["gap"], "GitHub could not be read")
        self.assertIn("is missing", rarer.added_tests(logs(guard=[])["land"], NOW, broken)[0]["gap"])


class ReadBoardTest(unittest.TestCase):
    CHILDREN = [{"key": "WORK-%d" % n, "title": "t%d" % n, "group": g} for n, g in ((1, "completed"), (2, "cancelled"), (3, "unstarted"), (4, "started"))]

    def read(self, answers):
        """answers: {key: the errors that come before its answer}."""
        asked, pauses = [], []

        def ask(cmd):
            asked.append(cmd[2])
            if answers.get(cmd[2]):
                raise answers[cmd[2]].pop(0)
            return {"children": self.CHILDREN} if cmd[2] == "WORK-0" else {"comments": []}
        items, faults = rarer.read_board("WORK-0", ask, pauses.append)
        return [(c["key"], comments) for c, comments in items], len(faults), asked, len(pauses)

    def test_a_busy_board_is_asked_again_and_one_bad_item_leaves_the_rest(self):
        busy = lambda n: [rarer.Unread("plane-item exited 1: GET /x answered 429") for _ in range(n)]  # noqa: E731
        items, faults, asked, pauses = self.read({"WORK-3": busy(1), "WORK-4": [rarer.Unread("answered 500")]})
        self.assertEqual((items, faults, pauses), ([("WORK-3", []), ("WORK-4", None), ("WORK-2", []), ("WORK-1", [])], 1, 1))        # the closed ones last, the newest first
        self.assertEqual(asked, ["WORK-0", "WORK-3", "WORK-3", "WORK-4", "WORK-2", "WORK-1"])
        self.assertEqual(self.read({"WORK-3": busy(99)})[3], rarer.PAUSES)

    def test_a_slow_board_does_not_hold_the_page(self):
        clock = iter([0, 10, rarer.BOARD_SECONDS + 1])
        items, faults = rarer.read_board("WORK-0", lambda cmd: {"children": self.CHILDREN} if cmd[2] == "WORK-0" else {"comments": []}, None, lambda: next(clock))
        self.assertEqual(([(c["key"], comments) for c, comments in items], len(faults)), ([("WORK-3", []), ("WORK-4", None), ("WORK-2", None), ("WORK-1", None)], 1))

    def test_nothing_more_is_asked_after_a_call_that_hung(self):
        hung = rarer.Unread("plane-item: TimeoutExpired")
        hung.__cause__ = subprocess.TimeoutExpired("plane-item", 60)
        items, _, asked, _ = self.read({"WORK-3": [hung]})
        self.assertEqual((items, asked), ([("WORK-3", None), ("WORK-4", None), ("WORK-2", None), ("WORK-1", None)], ["WORK-0", "WORK-3"]))


class Plane(http.server.BaseHTTPRequestHandler):
    """The parts of Plane's API that plane-item uses. Project WORK: item 1 is the parent."""
    STATES = [{"id": "todo", "name": "Todo", "group": "unstarted"}, {"id": "doing", "name": "In Progress", "group": "started"}, {"id": "done", "name": "Done", "group": "completed"}]

    def log_message(self, *args):
        pass

    def answer(self):
        if "/api/artifacts" in self.path:          # the page server, which only has to take the page
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            return self.send({"id": "page", "revisions": [{"version": 1}]})
        if "/work-items/WORK-" in self.path:
            number = int(self.path.rstrip("/").split("-")[-1])
            item = next(i for i in self.server.items if i["sequence_id"] == number)
            return self.send(dict(item, project="p"))
        path, size = urlparse(self.path).path.split("/projects/")[1].strip("/").split("/"), int(self.headers.get("Content-Length") or 0)
        body, items, comments = json.loads(self.rfile.read(size) or b"{}"), self.server.items, self.server.comments
        if path == [""]:
            out = [{"id": "p", "identifier": "WORK"}]
        elif path[1] == "states":
            out = self.STATES
        elif len(path) == 2:
            out = items
        elif self.command == "POST":
            comments[path[2]].append({"id": "new", "created_at": datetime.now(timezone.utc).isoformat(), **body})
            out = {}
        elif self.command == "PATCH":
            next(i for i in items if i["id"] == path[2]).update(body)
            out = {}
        else:
            out = comments[path[2]]
        self.send(out)

    def send(self, out):
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_PATCH = do_PUT = answer


@unittest.skipUnless(sys.platform.startswith("linux"), "the report is installed on Linux only")
class CommandTest(unittest.TestCase):
    """The installed command under a scratch home, with the real plane-item."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.now = Path(tmp.name), datetime.now(timezone.utc)
        self.state, self.bin, share = self.home / ".local/state", self.home / ".local/bin", self.home / ".local/share"
        self.bin.mkdir(parents=True)
        for name in ("mistakes-report", "plane-item"):
            shutil.copy(REPO / "dot_local/bin" / ("executable_" + name), self.bin / name)
            (self.bin / name).chmod(0o755)
        self.report = share / "mistakes-report"
        shutil.copytree(REPORT, self.report, ignore=shutil.ignore_patterns("__pycache__"))
        reader = share / "agent-harness/workflow_clients/fleet_sources.py"
        reader.parent.mkdir(parents=True)
        shutil.copy(REPO / "dot_local/share/agent-harness/workflow_clients/fleet_sources.py", reader)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Plane)
        self.server.items, self.server.comments = [{"id": "i1", "sequence_id": 1, "name": "parent", "state": "todo", "parent": None}], {"i1": []}
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.env = {"HOME": str(self.home), "PATH": "%s:%s" % (self.bin, os.environ["PATH"]), "STEWARD_HOSTNAME": "omarchy", "PLANE_API_KEY": "made-up", "PLANE_BASE_URL": "http://127.0.0.1:%d" % self.server.server_port}

    def ago(self, days):
        return (self.now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def failure(self, n, title, *comments):
        self.server.items.append({"id": "i%d" % n, "sequence_id": n, "name": title, "state": "todo", "parent": "i1"})
        self.server.comments["i%d" % n] = [{"id": "c%d" % i, "created_at": self.ago(d), "comment_html": "<p>%s</p>" % text} for i, (d, text) in enumerate(comments)]

    def write(self, name, rows):
        (self.state / name).parent.mkdir(parents=True, exist_ok=True)
        (self.state / name).write_text("".join(json.dumps(r) + "\n" for r in rows))

    def gh(self, script):
        (self.bin / "gh").write_text("#!/bin/sh\n" + script)
        (self.bin / "gh").chmod(0o755)

    def told(self):
        """What the published run prints for the daily job."""
        (self.report / "settings.json").write_text(json.dumps({"enabled": True, "board": "WORK-1"}))
        done = subprocess.run(["sh", str(self.bin / "mistakes-report")], env={**self.env, "SHARTIFACTS_URL": self.env["PLANE_BASE_URL"]}, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        lines = done.stdout.splitlines()
        return [l[6:] for l in lines if l.startswith("todo: ")], json.loads(next(l[7:] for l in lines if l.startswith("state: ")))

    def test_a_published_page_prints_what_to_do_and_the_step_of_each_repair(self):
        self.gh("echo '[]'\n")
        self.write("agent-harness/guard.jsonl", [{"ts": self.ago(d), "action": "refuse", "rule": "poll", "tool": "Bash"} for d in (30, 22, 21, 1)])
        self.failure(2, "Agents wait", (40, "Counted by: guard poll"), (20, "Given to: a"), (6.9, "Has a case: x"))
        self.server.items[-1]["state"] = "doing"
        todo, state = self.told()
        self.assertEqual((state, "the next repair can start" in todo[0]), ({"WORK-2": "live", "nobody has": None}, True))
        self.server.comments["i2"][-1]["created_at"] = self.ago(7.1)
        todo, state = self.told()                    # by hand or not: the page says it each time, and the job compares with its last message
        self.assertEqual((state["WORK-2"], "It can be finished" in todo[0]), ("can be finished", True))
        self.assertEqual(self.told(), (todo, state))

    def run_command(self, key="WORK-1"):
        (self.report / "settings.json").write_text(json.dumps({"enabled": True, "board": key}))
        done = subprocess.run(["sh", str(self.bin / "mistakes-report"), "--no-publish"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        text = (self.state / "mistakes-report/page.html").read_text()
        return " ".join(htmllib.unescape(re.sub(r"<[^>]+>", " ", text[text.index("<body>"):])).split()), json.loads((self.state / "mistakes-report/runs.jsonl").read_text().splitlines()[-1])

    def test_the_page_with_every_source(self):
        self.failure(2, "Agents <wait> in a loop", (40, "Counted by: guard poll"), (20, "Has a case: secret-case-name"))
        self.failure(3, "Fixed & gone", (40, "Counted by: seen<br>More words."), (1, "Seen again: secret words"))
        finish = [str(self.bin / "plane-item"), "transition", "WORK-3", "--state", "Done", "--owner-has", "a check"]
        self.assertIn("does not say that it can be finished", subprocess.run(finish, env=self.env, capture_output=True, text=True, timeout=60).stderr)
        self.server.comments["i3"].append({"id": "d", "created_at": self.ago(1), "comment_html": "<p>Has a case: x</p>"})
        self.write("mistakes-report/runs.jsonl", [{"published": True, "at": self.ago(0), "failures": {"fell": {"WORK-3": [4, 0]}}}])
        done = subprocess.run(finish, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.server.comments["i3"].append({"id": "e", "created_at": datetime.now(timezone.utc).isoformat(), "comment_html": "<p>Seen again: secret words</p>"})
        self.write("agent-harness/guard.jsonl", [{"ts": self.ago(d), "action": "refuse", "rule": "poll", "tool": "Bash"} for d in (30, 9, 2, 1)])
        self.write("coordinator/actions.jsonl", [{**landing(5, 0), "ts": self.ago(1)}])
        self.write(pw.CLOCK, [{**r, "utc": self.ago(9 - n)} for n in range(1, 8) for r in run("lead", "v%d" % n, 0, a="right")] + [{"utc": self.ago(0), "workflow": "hourly"}])
        self.gh('case "$1" in pr) echo \'[{"number": 5, "title": "t", "body": "", "deletions": 0}]\';; *) echo \'[[{"filename": "tests/a.py", "status": "added"}]]\';; esac\n')
        text, record = self.run_command()
        self.assertTrue(text.startswith("The most frequent failure has not moved for a week: “Agents <wait> in a loop” happened 2 times this week and once the week before, and nobody is working on it. "
                                        "The newest 5 changes to agents made no difference to any case. The owner decides whether this goes on. "
                                        "Failures that have a case and came back: 1 (“Fixed & gone”). The owner decides whether this goes on. Every day"), text[:600])
        self.assertLess(text.index("Do failures get rarer?"), text.index("How the process did"))
        for words in ("Agents <wait> in a loop 2 1 ", "“Fixed & gone” came back: once this week after it was finished on ", "The first that nobody has: “Agents <wait> in a loop” (WORK-2), 2 times this week.", "lead 1 of 1; 0 with no answer 1 of 1; 0 with no answer", "the cause of a fault: 1 10 in a row are needed", "since the start: 6, each pull request once; in 0 of them"):
            self.assertIn(words, text)
        self.assertNotIn("secret", text)
        failures = record["failures"]
        self.assertEqual((failures["board"], failures["open"], failures["came_back"], failures["agent_changes"], failures["added_tests"], failures["todo"], failures["faults"]), ("read", 2, 1, 6, 1, ["The first that nobody has: “Agents <wait> in a loop” (WORK-2), 2 times this week."], []))
        self.assertEqual((len(failures["first_lines"]), failures["agents"][0][0]), (3, "lead"), "the log says what the page said")

    def test_a_board_and_a_github_that_cannot_be_read_do_not_stop_the_page(self):
        self.write("coordinator/actions.jsonl", [{**landing(5, 0), "ts": self.ago(1)}])
        self.gh("echo made-up reason >&2; exit 1\n")
        text, record = self.run_command("NONE-1")
        self.assertIn("Failures on the board Not measured: the board could not be read.", text)
        self.assertIn("the cause of a fault: not measured: GitHub could not be read 10 in a row", text)
        self.assertIn("3. Tool calls that fail the same way", text)
        self.assertNotIn("made-up reason", text)
        self.assertEqual((record["failures"]["board"], len(record["failures"]["faults"])), ("not read", 2))

    def test_an_empty_key_is_not_set_up_and_never_zero(self):
        text, record = self.run_command("")
        self.assertIn("Failures on the board Not set up.", text)
        self.assertIn("Failures that have a case and came back: Not set up.", text)
        self.assertEqual(record["failures"]["board"], "not set up")

    def test_a_fault_in_the_section_leaves_the_rest_of_the_page(self):
        with open(self.report / "rarer.py", "a") as fh:
            fh.write("\ndef render(*args):\n    raise ZeroDivisionError('boom')\n")
        text, record = self.run_command()
        self.assertIn("Do failures get rarer? This section could not be made this week.", text)
        self.assertIn("How the process did", text)
        self.assertEqual(record["failures_error"], "ZeroDivisionError: boom")


if __name__ == "__main__":
    unittest.main()
