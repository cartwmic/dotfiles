"""The "How the process did" section on small made-up logs. Counting and proposals run on rows in memory; CommandTest runs the installed command on real files.

Run: python3 tests/mistakes-report/test_process_week.py
"""
import html as htmllib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REPORT = REPO / "dot_local/share/mistakes-report"
sys.path.insert(0, str(REPORT))
import mistakes_report as mr  # noqa: E402
import process_week as pw  # noqa: E402

NOW = datetime(2026, 11, 15, 8, 0, 0, tzinfo=timezone.utc)
SECRET = "sk-made-up-secret"


def at(days, minutes=0):
    return (NOW - timedelta(days=days) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def land(ts, stage, outcome, run, number, **extra):
    return {"ts": ts, "action": "land", "stage": stage, "outcome": outcome, "run": run, "change_id": run, "repo": "o/app", "prs": [number],
            "duration_ms": 0, "reason": SECRET, **({"merge_sha": "c" * 40} if stage == "result" and outcome in ("merged", "approved") else {}), **extra}


def override(ts, run, number, **extra):
    """The owner merged it past the review: the row carries the owner's card and reason."""
    return {**land(ts, "result", "approved", run, number), "action": "owner-override", "card": "made-up-card", **extra}


def review(ts, outcome, run, number, round_=None, stage="review", **extra):
    """A row of the review command, as dot_t3/workflows/review.ts writes it (log() and steps())."""
    row = {"ts": ts, "change_id": run, "action": "review", "stage": stage, "outcome": outcome, "duration_ms": 0, "run": run, "repo": "o/app", "pr": number}
    if outcome in ("recorded", "incomplete") and stage == "review":
        row.update(reviewer="astra", model="made-up-model", head="a" * 40, round=round_, kind="full", covers=[], findings=2, skipped=[] if outcome == "recorded" else ["line-1"], fits=True)
    elif outcome == "unchanged":
        row.update(reviewer="astra", head="a" * 40, round=round_, covers=[1], fits=True, reason=SECRET)
    elif stage == "hint" and outcome in ("checked", "abstain"):
        row.update(model="made-up-model", positive=False, cost_usd=0)
    elif stage == "result":
        row.update(reason=SECRET)
    else:
        row.update(step={"review": "record-astra", "hint": "hint-lines"}.get(stage, stage), **({"reason": SECRET} if outcome == "refused" else {}))
    return {**row, **extra}


def new_round(day, run, number, round_, seats=3):
    """One finished run of the review command: it starts at `day`, asks the small model, and three reviewers answer over 20 minutes."""
    return [review(at(day, 1), "ok", run, number, stage="load", duration_ms=60000), review(at(day, 2), "checked", run, number, stage="hint", duration_ms=120000, cost_usd=0.02),
            review(at(day, 2), "ok", run, number, stage="hint"), *(r for i in range(seats) for r in (review(at(day, 10 + i), "ok", run, number), review(at(day, 10 + i), "recorded", run, number, round_, duration_ms=(10 + i) * 60000))),
            review(at(day, 20), "reviewed", run, number, stage="result", duration_ms=20 * 60000), review(at(day, 20), "ok", run, number, stage="finish")]


def new_land(day, run, number, outcome="merged", **extra):
    """One run of the new land: it does not review."""
    return [land(at(day, 1), "load", "ok", run, number, step="load", duration_ms=60000), land(at(day, 5), "compose", "ok", run, number, step="full-ci"),
            land(at(day, 10), "result", outcome, run, number, duration_ms=600000, **extra)]


def repair(day, number, outcome, **extra):
    """What land logs of one repair after its merge (dot_t3/workflows/land.ts, "caused-by"). The words of the line are in no row."""
    return {**land(at(day), "after-merge", outcome, "m%d" % number, number, pr=number, **extra), "action": "caused-by"}


def refuse(ts, rule, action="refuse", tool="Bash"):
    return {"ts": ts, "action": action, "rule": rule, "tool": tool, "reason": SECRET, "command": SECRET, "why": SECRET, "matched": SECRET}


def check(ts, action, rule, outcome, cost=0.01, mode="once"):
    return {"utc": ts, "action": action, "rule": rule, "outcome": outcome, "cost_usd": cost, "mode": mode, "error": SECRET}


def sample(ts, rule, sampled, rate):
    return {"ts": ts, "action": "utility-sample", "rule": rule, "sampled": sampled, "upheld_rate": rate, "cost_usd": 0.002, "window_days": 7, "unmatched": 2, "errors": 0}


def public(ts, outcome):
    return {"utc": ts, "outcome": outcome, "skip_reason": SECRET}


def full_logs():
    """PR 7: refused in review, then merged 90 minutes after its first try began, two rounds. PR 8: one try, one round, 30 minutes. PR 9: merged last week."""
    return {
        "land": [land(at(30), "load", "ok", "r0", 1),
                 land(at(9, 10), "load", "ok", "r9", 9), land(at(9, 11), "review", "written", "r9", 9, pr=9), land(at(9, 20), "result", "merged", "r9", 9),
                 land(at(3, 2), "load", "ok", "r1", 7, duration_ms=120000), land(at(3, 5), "review", "written", "r1", 7, pr=7),
                 land(at(3, 6), "review", "written", "r1", 7, pr=7), land(at(3, 8), "result", "refused", "r1", 7, failed_stage="review"),
                 land(at(3, 60), "flag", "checked", "r2", 7, pr=7, cost_usd=0.5), land(at(3, 70), "review", "written", "r2", 7, pr=7),
                 {**land(at(3, 71), "review", "confirmed-new", "r2", 7, pr=7, id="F1"), "action": "flag-ruling"},
                 {**land(at(3, 72), "review", "dismissed", "r2", 7, pr=7, id="F1"), "action": "flag-ruling"},
                 land(at(3, 90), "result", "merged", "r2", 7),
                 land(at(2), "load", "ok", "r3", 8), land(at(2, 5), "review", "written", "r3", 8, pr=8), land(at(2, 30), "result", "merged", "r3", 8)],
        "guard": [refuse(at(40), "stash"), refuse(at(35), "apply"), refuse(at(9), "apply"), refuse(at(2), "apply"), refuse(at(2), "apply", "override"),
                  refuse(at(2), "comment-sync", "deny"), refuse(at(2), "comment-sync", "allow"), refuse(at(1), "brand-new-rule"), refuse(at(1), "broke", "error"),
                  refuse(at(2), "unverified-assertion:abc123", tool="agent-check")],
        "models": [check(at(40), "stop", "unverified-assertion", "pass"), check(at(10), "stop", "unverified-assertion", "pass"), check(at(2), "stop", "unverified-assertion", "refused", 0.25),
                   check(at(2), "stop", "quantitative-show-work", "pass", 0), check(at(2), "stop", "all", "pass-retry", 0),
                   check(at(40), "stop", "unlinked-report", "pass"), check(at(1), "stop", "unlinked-report", "skipped-off", 0, "off"),
                   check(at(2), "quiet", "quiet-judge", "handoff"), check(at(2), "mode", "unlinked-report", "mode-updated", 0)],
        "samples": [sample(at(1), "unverified-assertion", 40, 0.25), sample(at(1), "quantitative-show-work", 5, 0.2)],
        "public": [public(at(9), "pass"), public(at(2), "refused"), public(at(2), "skipped"), public(at(1), "failed")]}


def with_ids(rows):
    """The same rows with run and change ids in the form that T3 gives them."""
    return [{**r, **{k: "%032x" % int.from_bytes(r[k].encode(), "big") for k in ("run", "change_id")}} for r in rows]


# The fields that README.md, "Two machines", lists for the landing log. A copy of it may hold no other.
COPIED = ("ts", "action", "stage", "outcome", "run", "change_id", "repo", "prs", "pr", "duration_ms", "merge_sha", "card", "failed_stage", "id", "round", "cost_usd", "positive")


def cut_down(rows):
    """These rows as a cut-down copy holds them: the reason of an override is only said to be there."""
    return [{**{k: r[k] for k in COPIED if k in r}, **({"reason": "given"} if r["action"] == "owner-override" else {})} for r in with_ids(rows)]


def write_logs(root, logs, clock=None):
    """clock: the time of the last row of the hourly workflow log, or None for no such file."""
    files = {pw.LOGS[key][0]: rows for key, rows in logs.items()}
    if clock:
        files[pw.CLOCK] = [{"utc": clock, "workflow": "hourly"}]
    for name, rows in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))


def review_log(*rows):
    got = [(NOW - timedelta(days=d), kind, item, n, None) for d, kind, item, n in rows]
    return pw.Log(pw.REVIEW, [pw.Part(pw.REVIEW[1], "both machines", clock=NOW, rows=got, keys=list(range(len(got))), first=min(got)[0], last=max(got)[0])])


REVIEW = review_log((10, "escape", "app#3", 1), (4, "round", "app#8", 1), (2, "escape", "app#5", 2), (1, "round", "app#6", 1))


def section(logs, review=REVIEW, now=NOW, copy=None, copy_clock=at(0), copy_made=at(0)):
    """logs: this machine's rows, by key of LOGS; a string is a raw line. copy: the copy of omarchy's; None builds the page as omarchy itself does, from one machine.
    copy_clock: the last row of its hourly log. copy_made: when its landing log was copied. No file is read."""
    where, held, clocks = [pw.Machine("omarchy", "")], {"omarchy": logs}, {"omarchy": at(0, -10)}
    if copy is not None:
        where, held = [pw.Machine("the pod", ""), pw.Machine("omarchy", "", True)], {"the pod": logs, "omarchy": copy}
        clocks = {"the pod": at(0, -10), "omarchy": copy_clock}

    def lines(machine, name, tail=None):
        if name == pw.CLOCK:
            return [json.dumps({"utc": clocks[machine.name]}) + "\n"] if clocks[machine.name] else []
        key = next(k for k, source in pw.LOGS.items() if source[0] == name)
        if key not in held[machine.name]:
            raise FileNotFoundError(name)
        return [r if isinstance(r, str) else json.dumps(r) + "\n" for r in held[machine.name][key]]

    wins = mr.windows(now)
    p = pw.build(pw.read_process(where, now, lines, lambda machine, name: pw.when(copy_made)), review, wins, now)
    return p, pw.render(p)


def change(p, label):
    return next(weeks for name, _, weeks in p["changes"] if name == label)


def rail(p, name):
    return next(r for r in p["guardrails"] if r["name"] == name)


def counts(p, name):
    """This week's (refused, flagged only, let through)."""
    return tuple(rail(p, name)[k] and rail(p, name)[k]["this"]["value"] for k in ("caught", "flagged", "passed"))


def proposed(p):
    return [name for name, _ in p["proposed"]]


def why_not(p, name):
    return next((line.split(": ", 1)[1] for line in p["thin"] if name in line.split(": ")[0].split(", ")), None)


class ChangesTest(unittest.TestCase):
    def setUp(self):
        self.p, self.html = section(full_logs())

    def test_merges_rounds_and_time_to_merge(self):
        self.assertEqual([change(self.p, "PRs merged by land")[w]["value"] for w in ("this", "last")], [2, 1])
        # PR 7: two tries wrote reviews (two reviewers in one try are one round). PR 8: one try and one round in the review log.
        self.assertEqual(change(self.p, "Review rounds per merged PR")["this"]["value"], "2")
        self.assertEqual(change(self.p, "Review rounds per merged PR")["last"]["value"], "1")
        self.assertEqual(change(self.p, "Time to merge")["this"]["value"], "1 h 0 min")       # median of 90 and 30 minutes, from the start of the first try
        self.assertEqual(change(self.p, "Time to merge")["last"]["value"], "10 min")

    def test_an_override_is_its_own_count_and_part_of_the_time_to_merge(self):
        logs = full_logs()
        logs["land"] += [land(at(1), "load", "ok", "r5", 11), override(at(1, 40), "o1", 11)]
        p, _ = section(logs)
        self.assertEqual([change(p, label)["this"]["value"] for label in ("PRs merged by land", "PRs merged by the owner's override", "Time to merge")], [2, 1, "40 min"])
        self.assertEqual(change(self.p, "PRs merged by the owner's override")["this"], pw.cell(0))

    def test_refusals_by_stage(self):
        self.assertEqual(change(self.p, "Tries at landing that were refused")["this"]["value"], 1)
        self.assertEqual([change(self.p, "— " + pw.STAGES["review"])[w]["value"] for w in ("this", "last")], [1, 0])

    def test_a_merged_pr_with_no_review_in_the_logs_is_named_not_counted_as_zero(self):
        logs = full_logs()
        logs["land"] += [land(at(1), "load", "ok", "r5", 11), land(at(1, 1), "result", "merged", "r5", 11)]
        got = change(section(logs)[0], "Review rounds per merged PR")["this"]
        self.assertEqual((got["value"], got["note"]), ("2", "2 of 3 PRs; the logs do not have the others"))


class RepairsTest(unittest.TestCase):
    """The faults that merged repairs name in their `Caused by:` line."""

    LABELS = ("Faults that got past review", "— a reviewer had named it", "Repairs that do not say which change caused the fault")
    OLD = [land(at(30), "load", "ok", "r0", 1)]
    ROWS = [*OLD, repair(20, 29, "not-recent"), repair(12, 30, "fault", cause="o/app#2", named=True), repair(9, 31, "missing"),
            repair(3, 40, "fault", cause="o/app#20", named=True), repair(3, 41, "fault", cause="o/app#20", named=False), repair(2, 42, "fault", cause="other/tool#5", named=False),
            repair(2, 43, "not-recent"), repair(1, 44, "missing"), repair(1, 45, "missing"), land(at(0.5), "load", "ok", "r9", 50)]

    def rows(self, land_rows, **more):
        p, html = section({"land": land_rows}, **more)
        self.assertEqual(p["bad"], [])
        self.assertNotIn(SECRET, html)
        return {week: [change(p, label)[week] for label in self.LABELS] for week in ("this", "last")}

    def test_hourly_claude_use_and_serious_repairs_leave_gaps_visible(self):
        rows = [review(at(day), "reading", "v%d" % day, 7, stage="selection",
                       claude_at=at(day), claude_left=left, claude_reset=at(reset))
                for day, left, reset in [(5, 62, 3), (4, 50, 3), (2, 95, 0), (1, 83, 0)]]
        p, _ = section({"land": [*self.ROWS, *rows, repair(1, 46, "fault", cause="o/app#20", serious=True)]})
        self.assertEqual(change(p, "Claude allowance points per hour")["this"]["value"], "0.50")
        self.assertTrue(change(p, "Claude allowance points per hour")["last"]["gap"])
        self.assertEqual(change(p, "Serious faults found after merge")["this"], pw.cell(1, note="not known for 3 of them"))

    def test_faults_named_ones_and_gaps_for_both_weeks(self):
        self.assertEqual(self.rows(self.ROWS), {"this": [pw.cell(3), pw.cell(1), pw.cell(2)], "last": [pw.cell(1)] * 3})

    def test_what_a_line_does_not_say_is_not_a_no(self):
        silent = repair(2, 40, "fault", cause="o/app#20")
        rows = [*self.OLD, repair(20, 1, "not-recent"), silent]
        self.assertEqual(self.rows(rows)["this"], [pw.cell(1), pw.cell(gap="not known for 1 of 1"), pw.cell(0)])
        self.assertEqual(self.rows([*rows, repair(1, 41, "fault", cause="o/app#3", named=True)])["this"][1], pw.cell(1, note="not known for 1 of them"))

    def test_a_week_before_land_recorded_repairs_is_not_measured(self):
        got = self.rows([*self.OLD, repair(2, 40, "fault", cause="o/app#20", named=True)])
        self.assertEqual(got["last"], [pw.cell(gap="the record of repairs starts on 13 Nov")] * 3)
        self.assertEqual(got["this"], [pw.cell(n, note="since 13 Nov, when this log starts") for n in (1, 1, 0)])

    def test_a_quiet_week_is_a_real_zero_and_a_week_with_a_lost_row_is_not(self):
        quiet = [*self.OLD, repair(20, 1, "not-recent"), land(at(1), "load", "ok", "r1", 1)]
        self.assertEqual(self.rows(quiet)["this"], [pw.cell(0)] * 3)
        p, _ = section({"land": [*quiet, "{cut off"]})
        self.assertEqual([change(p, label)["this"]["gap"] for label in self.LABELS], ["nothing found, but 1 row of the record of repairs could not be read"] * 3)

    def test_logs_without_these_rows_are_not_measured_and_never_zero(self):
        """As on the pod while the daily copy of omarchy's landing log leaves them out."""
        merged = [*self.OLD, land(at(9), "result", "merged", "r1", 7), land(at(1), "result", "merged", "r2", 8)]
        alone, none = "the record of repairs has no rows for this", "the record of repairs has no rows for this on the pod; the record of repairs has no rows for this on omarchy"
        for got, why in ((self.rows(merged), alone), (self.rows([], copy={"land": merged}), none)):
            self.assertEqual(got, {week: [pw.cell(gap=why)] * 3 for week in ("this", "last")})
        self.assertEqual(self.rows(self.ROWS, copy={"land": merged})["this"][0], pw.cell(3, note="the pod only"))

    def test_a_row_that_does_not_say_what_it_counts_for_is_skipped(self):
        good = repair(1, 40, "fault", cause="o/app#20", named=True)
        for row in ({**good, "cause": None}, {**good, "cause": "#20"}, {**good, "cause": SECRET}, {**good, "named": "yes"}, {**good, "pr": None}, {**good, "outcome": "ok"}, {**repair(1, 40, "missing"), "cause": "o/app#20"}):
            self.assertEqual(section({"land": [*self.OLD, row]})[0]["bad"], ["the landing log: 1"], row)


class NewMergeToolTest(unittest.TestCase):
    """Since #2122 reviews are a command of their own. Rows as that branch writes them."""

    OLD = [land(at(30), "load", "ok", "r0", 1)]                                  # the landing log is older than both weeks

    def rounds_and_time(self, rows):
        p, html = section({"land": [*self.OLD, *rows]})
        self.assertEqual(p["bad"], [])
        self.assertNotIn(SECRET, html)
        return p, change(p, "Review rounds per merged PR")["this"]["value"], change(p, "Time to merge")["this"]["value"]

    def test_three_rounds_and_a_merge(self):
        rows = [*new_round(3, "v1", 7, 1), *new_round(2.5, "v2", 7, 2), *new_round(2.25, "v3", 7, 3), *new_land(2, "l1", 7)]
        p, rounds, minutes = self.rounds_and_time(rows)
        self.assertEqual((rounds, minutes), ("3", "24 h 10 min"))                    # three reviewers in a round are one round; from the start of the first review
        self.assertEqual(change(p, "PRs merged by land")["this"], pw.cell(1))
        self.assertEqual(change(p, "Tries at landing that were refused")["this"], pw.cell(0))

    def test_first_looks_keep_their_time_but_do_not_add_whole_rounds(self):
        rows = [*new_round(3, "v1", 7, 1), review(at(2.6), "incomplete", "v2", 7, 2, look="first"),
                review(at(2.5), "recorded", "v2", 7, 2, look="first"), *new_round(2.25, "v2", 7, 3), *new_land(2, "l1", 7)]
        _, rounds, minutes = self.rounds_and_time(rows)
        self.assertEqual((rounds, minutes), ("2", "24 h 10 min"))

    def test_only_a_new_review_is_a_round(self):
        steps = [review(at(3), "ok", "v1", 7), review(at(3), "refused", "v1", 7), review(at(3), "unchanged", "v1", 7, 1), review(at(3), "reviewed", "v1", 7, stage="result")]
        p, rounds, _ = self.rounds_and_time([*steps, *new_land(2, "l1", 7)])
        self.assertEqual((rounds, change(p, "Review rounds per merged PR")["this"]["gap"]), (None, "the logs do not have it for any of the 1 merged PRs"))
        p, rounds, _ = self.rounds_and_time([*steps, review(at(2.5), "incomplete", "v2", 7, 2), *new_land(2, "l1", 7), review(at(1), "recorded", "v3", 7, 3)])
        self.assertEqual(rounds, "1")                                                # an unfinished one counts, one after the merge does not

    def test_a_merge_that_was_sent_and_never_confirmed_is_named(self):
        """land writes `sending` just before it merges. T3 can stop after that, so the log may never say what became of it."""
        def sent(day, run, number):
            return [land(at(day, 1), "load", "started", run, number), land(at(day, 9), "merge", "sending", run, number, pr=number, pins=[{"pr": number, "title": SECRET}], override=None)]
        done = [*sent(3, "l1", 7), land(at(3, 60), "result", "merged", "l1", 7)]                # one run with both; T3 was down for a while in between
        cut = [*sent(2, "l2", 8), land(at(2, 20), "result", "refused", "l2", 8, failed_stage="merge")]
        gone = sent(1, "l3", 9)                                                                # cancelled: no last row at all
        note = "for %s a merge was sent, by land or by override, and no final row says that it went through"
        p, _, minutes = self.rounds_and_time([*done, *cut, *gone])
        self.assertEqual((change(p, "PRs merged by land")["this"], minutes), (pw.cell(1, note=note % "2 more PRs"), "8 min"))
        self.assertEqual(change(p, "PRs merged by land")["last"], pw.cell(0))
        self.assertEqual(change(p, "Tries at landing that were refused")["this"]["value"], 1)
        p = self.rounds_and_time([*done, *cut, *gone, *new_land(0.5, "l4", 8)])[0]                # a later run merged it
        self.assertEqual(change(p, "PRs merged by land")["this"], pw.cell(2, note=note % "1 more PR"))

    def test_the_note_is_true_when_github_confirmed_and_stays_when_a_row_is_cut_off(self):
        note = "for 1 more PR a merge was sent, by land or by override, and no final row says that it went through"
        sent = [*self.OLD, land(at(1, 5), "merge", "sending", "l1", 7), land(at(1, 6), "merge", "ok", "l1", 7, step="merge")]      # GitHub confirmed; the run ended before its last row
        self.assertEqual(change(section({"land": sent})[0], "PRs merged by land")["this"], pw.cell(0, note=note))
        p, html = section({"land": [*sent, '{"ts": "2026-11-1']})
        self.assertEqual(change(p, "PRs merged by land")["this"], pw.cell(gap="nothing found, but 1 row of the landing log could not be read", note=note))
        self.assertIn("could not be read; " + note, html)

    def test_no_pr_merged_is_said_only_when_the_count_is_a_clean_zero(self):
        lost, week = "for 1 more PR a merge was sent", (NOW - timedelta(days=7), NOW)
        for merged, values, sent, want in (({}, {}, "", pw.cell("no PR merged")), ({}, {}, lost, pw.cell(gap=lost)), ({7: week[0]}, {7: 2}, lost, pw.cell("2", note=lost)), ({7: week[0]}, {7: 2}, "", pw.cell("2")),
                                           ({7: week[0]}, {}, lost, pw.cell(gap="the logs do not have it for any of the 1 merged PRs; " + lost))):
            self.assertEqual(pw.median_cell(merged, values, week, "{:g}".format, sent), want)
        sent = [*self.OLD, land(at(1, 5), "merge", "sending", "l1", 7), land(at(1, 6), "merge", "ok", "l1", 7, step="merge")]
        p = section({"land": sent})[0]
        reason = change(p, "PRs merged by land")["this"]["note"]
        for label in ("Review rounds per merged PR", "Time to merge"):
            self.assertEqual((change(p, label)["this"], change(p, label)["last"]), (pw.cell(gap=reason), pw.cell("no PR merged")))

    def test_a_landing_row_that_counts_for_nothing_is_skipped(self):
        """No PR: it counts for none and dates none. No duration: when it began is unknown, not "at its end"."""
        batch = {**land(at(1), "review", "written", "l1", 7), "prs": [7, 8]}
        for row, ok in ((land(at(1), "review", "written", "l1", 7, prs=None), False), (land(at(1), "review", "written", "l1", 7, prs=[]), False), (land(at(1), "load", "ok", "l1", 7, prs=None), False), (land(at(1), "flag", "checked", "l1", 7, prs=None), False),
                        (land(at(1), "review", "written", "l1", 7, prs=None, pr=7), True), (batch, True), (land(at(1), "result", "refused", "l1", 7, prs=None), True),
                        ({**review(at(1), "recorded", "v1", None, 1), "prs": [7]}, False),                                      # its PR is in pr, and only there
                        *((land(at(1), stage, outcome, "l1", 7, prs=None, pr=7), False) for stage, outcome in (("merge", "sending"), ("result", "merged"))),       # what is merged is in prs, and only there
                        (override(at(1), "l1", 7, prs=None, pr=7), False),
                        (land(at(1), "load", "ok", "l1", 7, duration_ms=None), False), (review(at(1), "ok", "v1", 7, duration_ms=None), False), (review(at(1), "ok", "v1", 7), True)):
            got = pw.Part("a log", "omarchy")
            pw.parse([json.dumps(row)], pw.pick_land, got, NOW)
            self.assertEqual((len(got.rows), len(got.bad)), (1, 0) if ok else (0, 1), row)
        p = section({"land": [land(at(3), "review", "written", "old", 7, prs=None), *new_round(2, "v1", 7, 1), *new_land(1, "l1", 7)]})[0]
        rounds = change(p, "Review rounds per merged PR")["this"]
        self.assertEqual((p["bad"], rounds["value"], "1 row of the landing log could not be read" in rounds["note"]), (["the landing log: 1"], "1", True))

    def test_every_row_the_tools_write_is_known_and_any_other_is_skipped(self):
        """The step rows of land (before and since #2122) and of the review command."""
        steps = {"load": "started", "flag": "abstain", "review": "reused cache-miss", "adjudication": "", "compose": "tested", "merge": "", "cleanup": "deleted failed", "land": "", "after-merge": ""}
        known = [land(at(1), stage, outcome, "l1", 7) for stage, more in steps.items() for outcome in ("ok", "refused", *more.split())]
        known += [review(at(1), outcome, "v1", 7, stage=stage) for stage in ("load", "hint", "review", "finish") for outcome in ("ok", "refused")]
        self.assertEqual(section({"land": [*self.OLD, *known]})[0]["bad"], [])
        sent = land(at(1), "merge", "sending", "l1", 7)
        odd = [{**sent, "prs": None}, {**sent, "prs": []}, {**sent, "outcome": "sendign"}, {**sent, "stage": "marge"}, {**sent, "stage": None}, {**sent, "action": "owner-override"},
               review(at(1), "okay", "v1", 7), review(at(1), "ok", "v1", 7, stage="made-up")]
        for row in odd:
            p = section({"land": [*self.OLD, row, land(at(0.5), "load", "ok", "l2", 8)]})[0]
            self.assertEqual((p["bad"], change(p, "PRs merged by land")["this"]["gap"]), (["the landing log: 1"], "nothing found, but 1 row of the landing log could not be read"), row)

    def test_the_check_for_reviews_that_go_in_circles_is_known_and_changes_no_number(self):
        rows = [*new_round(3, "v1", 7, 1), *new_round(2.5, "v2", 7, 2), *new_land(2, "l1", 7)]
        circles = [review(at(2.4), outcome, "v2", 7, stage="circles", **({} if outcome in pw.STEP else {"round": 2, "reason": SECRET})) for outcome in ("ok", "refused", "progress", "churn", "uncertain")]
        circles += [review(at(2.4), outcome, "v2", 7, stage="agent-cases") for outcome in ("ok", "refused", "started", "nothing")]
        circles += [review(at(2.4), outcome, "v2", 7, stage="selection", step="review-panel") for outcome in pw.STEP]
        p, html = section({"land": [*self.OLD, *rows, *circles]})
        self.assertEqual((p["bad"], html), ([], section({"land": [*self.OLD, *rows]})[1]))

    def test_every_step_that_the_review_writes_is_known(self):
        """A new one made hundreds of rows of the landing log unreadable for the page, on 24 December 2026."""
        source = (Path(__file__).resolve().parents[2] / "dot_t3/workflows/review.ts").read_text()
        stages = set(re.findall(r'attempt\([^,]*, *"([a-z-]+)"', source))
        self.assertLessEqual({"load", "review", "notice"}, stages)
        self.assertEqual({s for s in stages if not set(pw.STEP) <= set(pw.LANDED.get("review/" + s, ()))}, set())

    def test_a_reviewer_that_is_asked_again_is_still_one_round(self):
        """What it said is saved first, so one round gets `incomplete` and then `recorded` from the same reviewer."""
        asked = [review(at(3, 5), "incomplete", "v1", 7, 1), review(at(3, 6), "ok", "v1", 7, step="check-astra-again"), review(at(3, 6), "recorded", "v1", 7, 1), review(at(3, 6), "ok", "v1", 7, step="record-astra-again")]
        self.assertEqual(self.rounds_and_time([*asked, *new_land(2, "l1", 7)])[1], "1")

    def test_a_cancelled_review_that_is_run_again_is_one_round(self):
        stopped = [review(at(3, 1), "ok", "v1", 7, stage="load", duration_ms=60000), review(at(3, 15), "cancelled", "v1", 7, stage="result", duration_ms=15 * 60000)]
        first = [review(at(3, 9), "ok", "v1", 7), review(at(3, 9), "recorded", "v1", 7, 1, duration_ms=540000)]
        for before in (stopped, [stopped[0], *first, stopped[1]]):                   # cancelled before any reviewer finished, and after the first of three did
            again = new_round(2.5, "v2", 7, 1, seats=3 if before is stopped else 2)
            self.assertEqual(self.rounds_and_time([*before, *again, *new_land(2, "l1", 7)])[1:], ("1", "24 h 10 min"))
        self.assertEqual(self.rounds_and_time([{**stopped[1], "run": "unknown"}, *new_land(2, "l1", 7)])[2], "24 h 10 min")      # T3 may not know the run

    def test_a_pr_reviewed_before_the_switch_and_merged_after_it(self):
        old = [land(at(3), "load", "ok", "r1", 7), land(at(3, 5), "review", "written", "r1", 7, pr=7), land(at(3, 9), "result", "refused", "r1", 7, failed_stage="review")]
        self.assertEqual(self.rounds_and_time([*old, *new_land(2, "l1", 7)])[1:], ("1", "24 h 10 min"))
        p, rounds, minutes = self.rounds_and_time([*old, *new_round(2.5, "v1", 7, 1), *new_land(2.25, "l1", 7, "refused", failed_stage="load"), *new_land(2, "l2", 7)])
        self.assertEqual((rounds, minutes), ("2", "24 h 10 min"))
        self.assertEqual([change(p, "— " + pw.STAGES[s])["this"]["value"] for s in ("load", "review")], [1, 1])

    def test_a_week_with_rows_of_both_tools(self):
        new = [*new_round(2, "v1", 20, 1), *new_round(1.5, "v2", 20, 2), *new_round(1.25, "v3", 20, 3), *new_land(1, "l1", 20)]
        p, _ = section({**full_logs(), "land": full_logs()["land"] + new})
        self.assertEqual((change(p, "PRs merged by land")["this"]["value"], change(p, "Review rounds per merged PR")["this"], change(p, "Time to merge")["this"]["value"]), (3, pw.cell("2"), "1 h 30 min"))
        self.assertEqual(change(p, "Review rounds per merged PR")["last"], change(section(full_logs())[0], "Review rounds per merged PR")["last"])

    def test_a_try_at_landing_before_the_first_review_starts_the_clock(self):
        self.assertEqual(self.rounds_and_time([*new_land(3, "l0", 7, "refused", failed_stage="load"), *new_round(2.5, "v1", 7, 1), *new_land(2, "l1", 7)])[2], "24 h 10 min")

    def test_the_small_model_has_one_row_for_both_tools(self):
        hints = [review(at(1), "checked", "v1", 7, stage="hint", positive=True, cost_usd=0.25), review(at(1), "checked", "v1", 7, stage="hint", cost_usd=0.25),
                 review(at(1), "abstain", "v1", 7, stage="hint"), {k: v for k, v in review(at(1), "abstain", "v1", 7, stage="hint", reason="oversized", hunks=["a.py"]).items() if k not in ("positive", "cost_usd")}]
        p, _ = section({"land": [*self.OLD, *hints]})
        row = rail(p, pw.FLAGGER)
        self.assertEqual((counts(p, pw.FLAGGER), row["cost"]["this"], row["right"]), ((0, 1, None), pw.cell("$0.50"), "not measured"))
        self.assertEqual(change(p, "Cost of the small models")["this"]["value"], "$0.50")
        p, _ = section({**full_logs(), "land": full_logs()["land"] + hints})
        self.assertEqual((counts(p, pw.FLAGGER), rail(p, pw.FLAGGER)["cost"]["this"], rail(p, pw.FLAGGER)["right"]), ((0, 2, None), pw.cell("$1.00"), "not measured"))
        p, _ = section({"land": [*self.OLD, review(at(1), "checked", "v1", 7, stage="hint")]})
        self.assertEqual(rail(p, pw.FLAGGER)["cost"]["this"]["gap"], "no price logged for 1 call")      # the command writes 0 when it has no price

    def test_a_row_without_what_it_counts_by_is_skipped(self):
        for row in (review(at(1), "recorded", "v1", 7), review(at(1), "recorded", "v1", 7, 1.5), review(at(1), "recorded", "v1", None, 1), review(at(1), "written", "v1", 7, 1), review(at(1), "looked", "v1", 7, stage="hint"),
                    review(at(1), "checked", "v1", 7, stage="hint", positive=None), review(at(1), "checked", "v1", 7, stage="hint", positive="yes"), review(at(1), "merged", "v1", 7, stage="result")):
            self.assertEqual(section({"land": [*self.OLD, row]})[0]["bad"], ["the landing log: 1"], row)

    def test_the_fields_the_copy_keeps_are_enough(self):
        """README.md, "Two machines", names them."""
        both = ("ts", "action", "repo", "change_id", "run", "stage", "outcome", "duration_ms")
        keep = {"land": (*both, "prs", "merge_sha", "failed_stage", "pr"), "review": (*both, "pr", "round", "cost_usd", "positive")}
        rows = [*self.OLD, *new_round(3, "v1", 7, 1), *new_round(2.5, "v2", 7, 2), review(at(2.1), "checked", "v2", 7, stage="hint", positive=True, cost_usd=0.5), *new_land(2, "l1", 7)]
        cut = [{k: r[k] for k in keep[r["action"]] if k in r} for r in rows]
        self.assertEqual(section({"land": cut})[1], section({"land": rows})[1])


class GapTest(unittest.TestCase):
    def test_a_missing_log_is_named_and_nothing_it_measures_shows_a_number(self):
        for key, (path, name, _) in pw.LOGS.items():
            logs = full_logs()
            del logs[key]
            p, html = section(logs)
            self.assertEqual(p["missing"], ["%s is missing on this machine (%s). Not measured there: %s." % (name.capitalize(), path, pw.LOGS[key][2])])
            self.assertIn(path, html)
        logs = full_logs()
        del logs["land"]
        p, _ = section(logs)
        for label in ("PRs merged by land", "PRs merged by the owner's override", "Review rounds per merged PR", "Time to merge", "Tries at landing that were refused"):
            self.assertEqual({(c["value"], c["gap"]) for c in change(p, label).values()}, {(None, "the landing log is missing on this machine")}, label)

    def test_no_logs_at_all_shows_no_count(self):
        p, html = section({}, pw.Log(pw.REVIEW, [pw.Part(pw.REVIEW[1], "omarchy", problem="is missing on this machine")]))
        self.assertEqual(len(p["missing"]), 6)
        self.assertEqual({c["value"] for _, _, weeks in p["changes"] for c in weeks.values()}, {None})
        self.assertEqual((p["guardrails"], p["proposed"]), ([], []))
        self.assertIn("Not measured: no log here names one.", html)

    def test_a_small_model_still_shows_its_refusals_when_only_its_own_log_is_missing(self):
        logs = full_logs()
        del logs["models"]
        row = rail(section(logs)[0], "unverified-assertion")
        self.assertEqual((row["caught"]["this"]["value"], row["small"], row["cost"]["this"]["value"], row["flagged"]["this"]["value"]), (1, True, None, None))

    def test_a_broken_line_is_counted_and_the_rest_still_read(self):
        logs = full_logs()
        broken = ['{"ts": "2026-11-14T0\n', "[]\n", '{"rule": "stash", "action": "refuse"}\n', refuse(at(1), "poll")]
        p, html = section({**logs, "guard": logs["guard"] + broken + ['{"ts": "2026-11-1']})             # the last one was cut off by a copy
        self.assertEqual(p["bad"], ["the refusal log: 4"])
        self.assertIn("had a wrong shape: the refusal log: 4.", html)
        self.assertEqual(rail(p, "apply")["caught"]["this"]["note"], "4 rows of the refusal log could not be read")
        self.assertEqual(rail(p, "stash")["caught"]["this"]["gap"], "nothing found, but 4 rows of the refusal log could not be read")
        self.assertEqual(rail(p, "stash")["caught"]["last"], pw.cell(0))                                 # all of them came after that week
        self.assertEqual(rail(p, "apply")["caught"]["this"]["value"], 1)

    def test_an_empty_week_inside_the_log_is_zero_and_has_no_median(self):
        logs = full_logs()
        logs["land"] = [r for r in logs["land"] if not at(14) <= r["ts"] < at(7)]          # rows before and after last week, none in it
        p, _ = section(logs)
        self.assertEqual(change(p, "Tries at landing that were refused")["last"], pw.cell(0))
        self.assertEqual(change(p, "Time to merge")["last"]["value"], "no PR merged")

    def test_a_week_before_the_log_started_or_after_it_stopped_is_not_measured(self):
        logs = full_logs()
        logs["land"] = [r for r in logs["land"] if r["ts"] >= at(4)]
        got = change(section(logs)[0], "PRs merged by land")
        self.assertEqual((got["last"]["value"], got["last"]["gap"]), (None, "the landing log starts on 12 Nov"))
        self.assertEqual((got["this"]["value"], got["this"]["note"]), (2, "since 12 Nov, when this log starts"))
        logs["land"] = [r for r in full_logs()["land"] if r["ts"] < at(8)]
        self.assertEqual(change(section(logs)[0], "PRs merged by land")["this"]["gap"], "the landing log stopped on 6 Nov")


class GuardrailTest(unittest.TestCase):
    def setUp(self):
        self.p, self.html = section(full_logs())

    def test_combined_guards_report_the_action_refused(self):
        rows = [{**refuse(at(2), "merge"), "reason": "a commit status written by an agent"},
                {**refuse(at(2), "merge"), "reason": "raw merge outside land"},
                {**refuse(at(2), "pr_body"), "effects": "body issue-create title"},
                {**refuse(at(2), "heavy"), "matched": "docker"},
                {**refuse(at(2), "heavy"), "matched": "docker run"}]
        report, html = section({"guard": rows})
        self.assertEqual({r["name"] for r in report["guardrails"]}, {"status_write", "raw_merge", "issue_body", "docker"})
        self.assertNotIn(SECRET, html)

    def test_code_guardrails(self):
        self.assertEqual([rail(self.p, "apply")["caught"][w]["value"] for w in ("this", "last")], [1, 1])
        self.assertEqual(counts(self.p, "apply"), (1, None, 1))
        self.assertEqual(counts(self.p, "comment-sync"), (1, None, None))                          # a deny is a refusal, an allow is not; it logs no way past: not measured, never 0
        self.assertNotIn("broke", [r["name"] for r in self.p["guardrails"]])                       # an error is not a refusal
        self.assertEqual(counts(self.p, pw.PUBLIC), (1, None, 1))

    def test_notes_are_neither_refusals_nor_unreadable(self):
        notes = [{"ts": at(1), "action": action, "door": "brief", "outcome": action, "tool": None, "rule": rule} for action, rule in (("told", "a"), ("reseat", None), ("unsourced", None))]
        notes.append({"ts": at(1), "action": "slow", "rule": "slow-check", "check": "page check", "took_s": 11.2, "limit_s": 35})
        refused = {"ts": at(1), "action": "refuse", "door": "launch", "outcome": "refuse", "tool": "delegate_task", "rule": None}
        p, _ = section({"guard": [*notes, refused]})
        self.assertEqual((p["bad"], [(r["name"], r["caught"]["this"]["value"]) for r in p["guardrails"]]), ([], [("launch", 1)]))
        logs = evidence()
        logs["guard"] = [*logs["guard"], *notes]
        self.assertEqual(proposed(section(logs)[0]), proposed(section(evidence())[0]))
        self.assertTrue(proposed(section(logs)[0]))

    def test_a_call_that_no_guard_judged_is_a_note(self):
        note = {"ts": at(1), "action": "not-judged", "rule": "browse-only-adapter", "tool": "antigravity", "reason": "unknown tool name: made_up"}       # as executable_browse_only_antigravity.py writes it
        p, html = section({"guard": [refuse(at(10), "stash"), refuse(at(2), "apply"), note]})
        self.assertEqual((p["bad"], [(r["name"], r["caught"]["this"]["value"]) for r in p["guardrails"]]), ([], [("apply", 1), ("stash", 0)]))
        self.assertNotIn("could not be read", html)

    def test_a_rule_with_no_description_keeps_its_row_under_its_raw_name(self):
        self.assertIn("<code>brand-new-rule</code>", self.html)
        self.assertEqual(rail(self.p, "brand-new-rule")["caught"]["last"]["gap"], "no record before 14 Nov")

    def test_small_models(self):
        row = rail(self.p, "unverified-assertion")
        self.assertEqual(row["caught"]["this"]["value"], 1)                                        # in both logs, counted once
        self.assertEqual(sum(r["name"] == "unverified-assertion" for r in self.p["guardrails"]), 1)
        self.assertEqual((row["right"], row["cost"]["this"]), ("10 of 40, from 7 Nov to 14 Nov", pw.cell("$0.25", note="shared by all the reply checks")))
        self.assertEqual(rail(self.p, "unlinked-report")["off"], "switched off")
        self.assertEqual(rail(self.p, "quiet-judge")["caught"]["this"]["value"], "it sorts, it does not refuse")
        flagger = rail(self.p, pw.FLAGGER)
        self.assertEqual((counts(self.p, pw.FLAGGER), flagger["right"], flagger["cost"]["this"]["value"]), ((0, 1, None), "not measured", "$0.50"))
        self.assertNotIn("all", [r["name"] for r in self.p["guardrails"]])

    def test_every_outcome_the_small_models_log_has_its_own_count(self):
        ways = [("stop", "a", "refused"), ("stop", "a", "counted"), ("stop", "a", "counted"), ("stop", "a", "let-through"), ("stop", "a", "error-let-through"), ("stop", "a", "pass"),
                ("churn", "churn-judge", "churn"), ("churn", "churn-judge", "progress"), ("triage", "watchdog-triage", "warn"), ("triage", "watchdog-triage", "critical"),
                ("triage", "", "invalid-arg"), ("pragmatism", "", "reassess"), ("intent", "intent-preservation", "refused"), ("intent", "intent-preservation", "counted")]
        p, _ = section({"models": [check(at(1), *way) for way in ways]})
        self.assertEqual({r["name"]: counts(p, r["name"]) for r in p["guardrails"]}, {"a": (1, 2, 1), "churn-judge": (0, 1, 0), "watchdog-triage": (0, 2, 0),
                                                                                       "pragmatism": (0, 1, 0), "intent-preservation": (1, 1, 0)})

    def test_the_sorter_of_silent_threads_shows_how_many_it_called_stuck(self):
        p, html = section({"models": [check(at(20), "quiet", "quiet-judge", "done"), check(at(9), "quiet", "quiet-judge", "handoff"),
                                      *(check(at(2, i), "quiet", "quiet-judge", outcome) for i, outcome in enumerate(("handoff", "handoff", "done", "waiting", "unclear", "error")))]})
        row = rail(p, "quiet-judge")
        self.assertEqual((row["flagged"], row["caught"]["this"]["value"]), ({"this": pw.cell(2), "last": pw.cell(1)}, "it sorts, it does not refuse"))
        self.assertIn('<td>it sorts, it does not refuse</td><td>2<br><span class="small">last week:</span> 1</td><td>—</td>', html)
        only = section({"models": [check(at(d), "quiet", "quiet-judge", "handoff") for d in (20, 9, 2)]})[0]        # a week of nothing but stuck threads is still sorting
        self.assertEqual((rail(only, "quiet-judge")["caught"]["this"]["value"], only["proposed"]), ("it sorts, it does not refuse", []))

    def test_the_cost_of_each_small_model_is_shown_for_both_weeks(self):
        p, html = section({"models": [check(at(20), "stop", "a", "pass"), check(at(9), "stop", "a", "pass", 0.5), check(at(2), "stop", "a", "pass", 0.25)],
                           "samples": [sample(at(20), "a", 40, 0.9), {**sample(at(9), "a", 40, 0.9), "cost_usd": 0.75}, {**sample(at(2), "a", 40, 0.9), "cost_usd": 1}],
                           "land": [land(at(20), "load", "ok", "r0", 1), *(review(at(d), "checked", "v%d" % d, 7, stage="hint", cost_usd=cost) for d, cost in ((9, 2), (2, 3)))]})
        for name, note, this, last in (("a", "shared by all the reply checks", "$0.25", "$0.50"), (pw.GRADER, "", "$1.00", "$0.75"), (pw.FLAGGER, "", "$3.00", "$2.00")):
            self.assertEqual(rail(p, name)["cost"], {"this": pw.cell(this, note=note), "last": pw.cell(last)}, name)
        self.assertIn('<td>$3.00<br><span class="small">last week:</span> $2.00</td>', html)
        self.assertIn("<th>Estimated cost</th>", html)

    def test_a_switch_is_read_and_never_counted_as_a_check(self):
        logs = full_logs()
        logs["models"].append(check(at(0, -2), "mode", "unverified-assertion", "mode-updated", 5, "off"))
        p, html = section(logs)
        self.assertEqual((rail(p, "unverified-assertion")["off"], proposed(p), rail(p, "unverified-assertion")["cost"]["this"]["value"]), ("switched off", [], "$0.25"))
        self.assertEqual(change(p, "Cost of the small models")["this"]["value"], "$0.76")          # 0.25 + 0.01 and 0 of checks, 0.50 of the flagger, 0.004 of samples
        self.assertIn("unverified-assertion</code> · switched off", html)
        logs["models"].append(check(at(0, -1), "mode", "unverified-assertion", "mode-reset", 0, "once"))
        p, _ = section(logs)
        self.assertEqual((rail(p, "unverified-assertion")["off"], why_not(p, "unverified-assertion")), ("", "it was off for some or all of that time"))
        self.assertEqual(section({"models": [check(at(1), "mode", "a", "mode-updated", 0, "off")]})[0]["guardrails"], [])

    def test_a_refusal_in_both_logs_is_one_only_when_the_twin_exists(self):
        guard = lambda minutes: refuse(at(1, minutes), "a:id", tool="agent-check")  # noqa: E731
        for models, refusals, n in (([check(at(1), "stop", "a", "refused")], [guard(0)], 1), ([check(at(1), "stop", "a", "pass")], [guard(0)], 1),
                                    ([check(at(1), "stop", "a", "refused")], [guard(5)], 2), ([check(at(1), "stop", "a", "refused")] * 2, [guard(0)] * 3, 3)):
            self.assertEqual(rail(section({"models": models, "guard": refusals})[0], "a")["caught"]["this"]["value"], n)

    def test_a_call_with_no_price_is_never_free(self):
        one, two = check(at(1), "intent", "a", "pass", 0.25), check(at(1), "intent", "a", "pass", None)
        del two["cost_usd"]
        p, html = section({"models": [two]})
        self.assertEqual(rail(p, "a")["cost"]["this"], pw.cell(gap="no price logged for 1 call"))
        self.assertIn("no price logged for 1 call", change(p, "Cost of the small models")["this"]["gap"])
        self.assertNotIn("$0.00", html)
        p, html = section({"models": [check(at(8), "intent", "a", "pass"), one, two, two]})
        self.assertEqual(rail(p, "a")["cost"]["this"], pw.cell("$0.25", note="2 calls had no price"))
        self.assertIn("the small-model log: 2 calls had no price", change(p, "Cost of the small models")["this"]["note"])
        self.assertIn("Estimated cost", html)
        p, _ = section({"models": [one]})
        self.assertEqual(rail(p, "a")["cost"]["this"], pw.cell("$0.25", note="since 14 Nov, when this log starts"))       # a log that starts in the week gives part of the total
        self.assertIn("not all of it: the small-model log: since 14 Nov, when this log starts", change(p, "Cost of the small models")["this"]["note"])


class CleaningTest(unittest.TestCase):
    """No odd row can stop the page or put its text on it."""

    def test_no_text_from_a_log_reaches_the_page(self):
        logs = full_logs()
        logs["land"].append(land(at(1), "result", "refused", "z", 11, failed_stage=SECRET + " in a sentence"))
        logs["guard"] += [refuse(at(2), SECRET + " from the message"), refuse(at(2), "x" * 200), refuse(at(2), "line\nbreak"), refuse(at(2), "trailing\n")]
        logs["models"].append(check(at(1), "stop", SECRET + " again", "refused"))
        p, html = section(logs)
        self.assertNotIn(SECRET, html)
        self.assertNotIn(SECRET, repr(p))
        self.assertEqual(change(p, "— " + pw.STAGES["other"])["this"]["value"], 1)
        self.assertEqual({r["small"]: r["caught"]["this"]["value"] for r in p["guardrails"] if r["name"] == "other"}, {True: 1, False: 4})
        self.assertNotIn("other", proposed(p))

    def test_every_field_of_every_log_with_a_wrong_type_is_skipped_and_counted(self):
        good = {"land": land(at(1), "result", "refused", "z", 11, failed_stage="load", pr=11, cost_usd=1, id="F1"), "guard": {**refuse(at(1), "poll"), "session": "s"},
                "models": {**check(at(1), "stop", "a", "pass"), "session": "s", "action_id": "1"}, "samples": sample(at(1), "a", 30, 0.5), "public": public(at(1), "pass")}
        unused = {"reason", "command", "why", "matched", "error", "skip_reason"}
        for key, row in good.items():
            self.assertEqual(section({key: [row]})[0]["bad"], [], key)
            for name in set(row) - unused:
                for wrong in (["PRIVATE"], {"a": [1]}, True, -1, 1.5, "PRIVATE words", "NaN", 10 ** 400):
                    p, html = section({key: [{**row, name: wrong}]})
                    self.assertNotIn("PRIVATE", html, (key, name))
                    if isinstance(wrong, (list, dict)) or wrong is True or wrong == -1 and name != "prs":
                        self.assertEqual(p["bad"], ["%s: 1" % pw.LOGS[key][1]], (key, name, wrong))
        for raw in ("null", "7", '"x"', "[]", "{}", "[" * 100000, '{"ts": "0001-01-01T00:00:00+14:00"}', "\x00", '{"utc": NaN}'):
            for key in pw.LOGS:
                p, _ = section({key: [raw + "\n"]})
                self.assertIn(p["bad"], ([], ["%s: 1" % pw.LOGS[key][1]]))
                self.assertEqual((p["guardrails"], p["proposed"]), ([], []))

    def test_a_row_the_page_could_not_count_or_would_have_to_guess_at_is_skipped(self):
        switch, refusal = check(at(1), "mode", "a", "mode-updated", 0, "off"), refuse(at(1), "a:1", tool="agent-check")
        self.assertIsNone(pw.pick_check({"utc": at(1), "action": "stop", "rule": "a", "outcome": "refused", "mode": "once", "by_hand": True}), "a check run by hand is no stop")
        for pick, row in ((pw.pick_check, switch), (pw.pick_guard, refusal), (pw.pick_guard, {**refusal, "action": "deny"}), (pw.pick_guard, refuse(at(1), "a", "override"))):
            self.assertIsNotNone(pick(row), row)
        for pick, row in ((pw.pick_check, {**switch, "mode": ""}), (pw.pick_check, {k: v for k, v in switch.items() if k != "mode"}), *((pw.pick_guard, {**refusal, "action": action}) for action in ("override", "allow", "error"))):
            self.assertRaises(ValueError, pick, row)

    def test_a_row_from_the_future_does_not_make_a_stopped_log_look_fresh(self):
        p, _ = section({"guard": [refuse(at(40), "stash"), refuse(at(10), "apply"), refuse(at(-300), "apply")]})
        self.assertEqual((p["bad"], proposed(p)), (["the refusal log: 1"], []))


def evidence():
    """All that the four claims need: quiet and wrong (small models), the public-text check, and stash (code), which is named as silent and never proposed."""
    days = (40, 24, 17, 10, 1)
    return {"guard": [refuse(at(40), "stash"), refuse(at(1), "apply")],
            "models": [check(at(d), "stop", name, "pass") for d in days for name in ("quiet", "wrong")] + [check(at(0, -60), "stop", "wrong", "refused")],
            "samples": [sample(at(1), "wrong", 40, 0.1)], "public": [public(at(d), "pass") for d in days]}


RESTS_ON = {"guard": {"stash", "quiet"}, "models": {"quiet", "wrong"}, "samples": {"wrong"}, "public": {pw.PUBLIC}}
CLAIMS = set().union(*RESTS_ON.values())


class SampleTest(unittest.TestCase):
    """What a weekly sample can and cannot say."""

    def quiet_logs(self):
        """`wrong` with no refusal in any log."""
        logs = evidence()
        return {**logs, "models": [r for r in logs["models"] if r["outcome"] != "refused"]}

    def test_a_check_whose_sample_holds_refusals_did_not_catch_nothing(self):
        for got, reason in ((sample(at(1), "wrong", 40, 0.9), "at least half of the refusals in its newest sample were right"),
                            (sample(at(1), "wrong", 5, 0.9), "its newest sample holds fewer than 20 graded refusals"), (sample(at(20), "wrong", 40, 0.9), "it has no sample from the last 2 weeks")):
            p = section({**self.quiet_logs(), "samples": [got]})[0]
            self.assertEqual((proposed(p).count("wrong"), why_not(p, "wrong")), (0, reason))
        for got in ({**sample(at(1), "wrong", 0, None), "unmatched": 0}, sample(at(30), "wrong", 40, 0.9)):                                     # nothing to grade, or too long ago
            self.assertIn("nothing refused", dict(section({**self.quiet_logs(), "samples": [got]})[0]["proposed"])["wrong"])

    def test_a_row_of_the_sample_log_that_is_no_sample_is_skipped_and_counted(self):
        newer = {k: v for k, v in sample(at(0, -60), "wrong", 40, 0.9).items() if k != "action"}
        p = section({**evidence(), "samples": [*evidence()["samples"], newer]})[0]
        self.assertEqual((p["bad"], why_not(p, "wrong")), (["the weekly sample log: 1"], "1 row of the weekly sample log could not be read"))

    def test_an_old_sample_does_not_stop_a_proposal(self):
        p = section({**self.quiet_logs(), "samples": [sample(at(30), "wrong", 40, 0.9)]}, copy=evidence())[0]
        self.assertIn("4 of 40", dict(p["proposed"])["wrong"])

    def test_a_small_sample_shows_refusals_that_the_log_does_not(self):
        for logs in (self.quiet_logs(), evidence()):                                    # its log shows none, or one
            p = section({**logs, "samples": [sample(at(1), "wrong", 5, 0.2)]}, copy=evidence())[0]
            self.assertNotIn("wrong", proposed(p))
            self.assertIn("no usable sample covers its refusals since 7 Nov: its newest sample holds fewer than 20 graded refusals on the pod", why_not(p, "wrong"))

    def test_a_sample_holds_every_refusal_it_saw_graded_or_not(self):
        """Each row once as the only sample, where it decides "caught nothing", and once on a machine beside one with a usable sample, where it decides whether there was nothing to sample."""
        for graded, unmatched, errors, held in ((0, 0, 0, False), (3, 0, 0, True), (0, 2, 0, True), (0, 0, 1, True), (0, None, 0, True), (0, 0, None, True), (0, 30, 0, True)):
            row = {**sample(at(1), "wrong", graded, 0.2 if graded else None), "unmatched": unmatched, "errors": errors}
            self.assertEqual(pw.may_hold(pw.pick_sample(row)), held, row)
            missing = {k: v for k, v in row.items() if v is not None}                                                  # no field at all is the same as null
            for samples in ([row], [missing], [row, {**sample(at(0, -60), "wrong", 0, None), "unmatched": 0}]):          # an empty newer one does not hide it
                alone = section({**self.quiet_logs(), "samples": samples})[0]
                self.assertEqual("wrong" in proposed(alone), not held, samples)
                beside = section({**self.quiet_logs(), "samples": samples}, copy=evidence())[0]
                self.assertEqual(("wrong" in proposed(beside), why_not(beside, "wrong")), (not held, "no usable sample covers its refusals since 7 Nov: its newest sample holds fewer than 20 graded refusals on the pod" if held else None), samples)

    def test_a_sample_that_could_not_be_read_is_not_an_empty_one(self):
        bad = {"samples": [sample(at(30), "quiet", 40, 0.9), "{broken"]}
        for logs, copy, name, reason in (({**evidence(), **bad}, None, "quiet", "1 row of the weekly sample log could not be read"), ({**self.quiet_logs(), **bad}, evidence(), "wrong", "1 row of the weekly sample log could not be read on the pod")):
            p = section(logs, copy=copy)[0]
            self.assertEqual((name in proposed(p), why_not(p, name)), (False, reason))

    def test_what_a_sample_says_of_the_refusals_it_graded(self):
        for n, rate, said in ((40, 0.1, "4 of 40, from 7 Nov to 14 Nov"), (0, None, "nothing graded on 14 Nov"), (40, None, "40 graded, but not how many were right, on 14 Nov")):
            self.assertEqual(pw.sample_text(pw.pick_sample(sample(at(1), "wrong", n, rate))), said)

    def test_a_refusal_belongs_to_the_machine_whose_log_holds_it(self):
        """One refusal is in both logs, one only in the small-model log and one only in the refusal log. Any of them, on the machine without a sample, stops the proposal."""
        both = (check(at(3), "stop", "wrong", "refused"), refuse(at(3), "wrong:1", tool="agent-check"))
        for models, guard in (([both[0]], [both[1]]), ([both[0]], []), ([], [both[1]])):
            quiet = self.quiet_logs()
            del quiet["samples"]
            more = {**quiet, "models": quiet["models"] + models, "guard": quiet["guard"] + guard}
            p, html = section(more, copy=evidence())
            self.assertIn("<li>wrong: no usable sample covers its refusals since 7 Nov: ", html)
            self.assertEqual((proposed(p).count("wrong"), why_not(p, "wrong")), (0, "no usable sample covers its refusals since 7 Nov: the weekly sample log is missing on the pod"))
            p = section(quiet, copy={**more, "samples": evidence()["samples"]})[0]
            self.assertIn("It refused nothing on the pod since 7 Nov", dict(p["proposed"])["wrong"])


class ProposalTest(unittest.TestCase):
    """The table under "Removal proposals" in the README, row by row. Each fault is in omarchy's copy only, and stops exactly the claims that rest on it."""

    def stopped(self, copy, names, reason, clock=at(0)):
        p, _ = section(evidence(), copy=copy, copy_clock=clock)
        self.assertEqual(set(proposed(p) + p["silent"]), CLAIMS - set(names), reason)
        for name in names:
            self.assertEqual(why_not(p, name), reason)

    def changed(self, key, change):
        logs = evidence()
        logs[key] = change(logs[key])
        return logs

    def test_full_evidence_supports_every_claim(self):
        p, html = section(evidence())
        self.assertEqual((set(proposed(p)), p["silent"], why_not(p, "stash")), (CLAIMS - {"stash"}, ["stash"], None))
        self.assertIn("<p>Caught nothing in 4 weeks, but not proposed: <code>stash</code>. Their log gets a row only when they stop something, so it cannot show that they ran.</p>", html.split("<details>")[0])
        self.assertNotIn("Caught nothing in 4 weeks", section({k: v for k, v in evidence().items() if k != "guard"})[1])
        self.stopped(evidence(), (), "")
        p, html = section(full_logs())
        self.assertEqual(sorted(p["proposed"]), [("unverified-assertion",
            "too few of its sampled refusals were right: 10 of 40, from 7 Nov to 14 Nov. They were not picked at random: the weekly check takes every refusal of those days for which it can "
            "find the corrected reply that followed. It could not find one for 2. A small model graded the refused replies, not a person")])
        self.assertIn("Nothing is removed unless you decide it.", html)

    def test_the_clock_is_fresh(self):
        self.stopped(evidence(), (), "", at(0, -35 * 60))
        self.stopped(evidence(), CLAIMS, "the logs of omarchy are old", at(0, -37 * 60))
        self.stopped(evidence(), CLAIMS, "the logs of omarchy have no clock", None)

    def test_each_log_is_there_covers_the_period_and_is_readable(self):
        for key, names in RESTS_ON.items():
            if key == "samples":
                continue                                                          # test_a_sample_is_recent_...
            log = pw.LOGS[key][1]
            self.stopped({k: v for k, v in evidence().items() if k != key}, names, log + " is not copied from omarchy")
            self.stopped(self.changed(key, lambda rows: rows + ['{"ts": "2026-11-1']), names, "1 row of %s could not be read on omarchy" % log)            # cut off
            self.stopped(self.changed(key, lambda rows: rows[:-1] + ["{broken\n"] + rows[-1:]), names, "1 row of %s could not be read on omarchy" % log)
            self.stopped({**evidence(), key: []}, names, log + " has no rows for this on omarchy")
            self.stopped(self.changed(key, lambda rows: rows[:1] + ["{broken\n"] + rows[:1] + rows[1:]), (), "")                                            # skipped before the period
        for bad in (["{broken\n"], ['{"ts": "2026-11-1']):
            p = section(evidence(), copy=self.changed("samples", lambda rows: rows + bad))[0]                   # noqa: B023
            unread = "1 row of the weekly sample log could not be read on omarchy"                             # it may have been a sample of either check
            self.assertEqual((set(proposed(p) + p["silent"]), why_not(p, "quiet"), why_not(p, "wrong")), (CLAIMS - {"quiet", "wrong"}, unread, "no usable sample covers its refusals since 7 Nov: " + unread))
        for key, start, names in (("guard", 14, ("stash", "quiet")), ("models", 5, ("quiet", "wrong")), ("public", 5, (pw.PUBLIC,))):
            late = self.changed(key, lambda rows: [r for r in rows if r.get("ts", r.get("utc")) >= at(start)])                                             # noqa: B023
            first = pw.day(pw.when(late[key][0].get("ts", late[key][0].get("utc"))))
            self.stopped(late, names, "%s starts only on %s on omarchy" % (pw.LOGS[key][1], first))
        for key, names in (("guard", ("stash", "quiet")), ("models", ("quiet", "wrong")), ("public", (pw.PUBLIC,))):
            extra = [refuse(at(3), "apply")] if key == "guard" else []
            old = self.changed(key, lambda rows: [r for r in rows + extra if r.get("ts", r.get("utc")) < at(1, -12 * 60 - 1)])                              # noqa: B023
            last = pw.day(pw.when(old[key][-1].get("ts", old[key][-1].get("utc"))))
            self.stopped(old, names, "%s has nothing newer than %s on omarchy" % (pw.LOGS[key][1], last))

    def test_the_check_has_a_record_from_before_the_period_on_every_machine(self):
        self.stopped(self.changed("guard", lambda rows: [refuse(at(40), "apply")] + rows[1:]), ("stash",), "it has no record before 18 Oct on omarchy")    # it runs on one machine only
        other = check(at(40), "stop", "b", "pass")
        self.stopped(self.changed("models", lambda rows: [other] + [r for r in rows if r["rule"] != "quiet" or r["utc"] > at(30)]), ("quiet",), "it has no record before 18 Oct on omarchy")
        p, _ = section({"guard": [refuse(at(40), "not a name"), refuse(at(40), "apply"), refuse(at(1), "apply")]})
        self.assertEqual((proposed(p), p["silent"]), ([], []))                                                   # rows with no usable name are never proposed or named
        p, _ = section({**evidence(), "models": [{**r, "rule": "not a name"} for r in evidence()["models"] if r["rule"] == "quiet"]})
        self.assertEqual((rail(p, "other")["small"], "other" in proposed(p)), (True, False))

    def test_a_small_model_was_on_for_the_whole_period(self):
        off = "it was off for some or all of that time on omarchy"
        for days, back in ((35, None), (9, None), (9, 8), (35, 27)):
            switches = [check(at(days), "mode", "quiet", "mode-updated", 0, "off")] + ([check(at(back), "mode", "quiet", "mode-reset", 0)] if back else [])
            self.stopped(self.changed("models", lambda rows: switches + rows), ("quiet",), off)                  # noqa: B023
        self.stopped(self.changed("models", lambda rows: [check(at(9), "stop", "wrong", "skipped-off", 0, "off")] + rows), ("wrong",), off)
        switches = [check(at(39), "mode", "quiet", "mode-updated", 0, "off"), check(at(38), "mode", "quiet", "mode-reset", 0)]
        self.stopped(self.changed("models", lambda rows: switches + rows), (), "")                               # on again before the period

    def test_it_answered_in_each_week_of_the_period(self):
        for key, name, sort in (("models", "quiet", "rule"), ("public", pw.PUBLIC, None)):
            for day, week in ((24, "18 Oct to 25 Oct"), (17, "25 Oct to 1 Nov"), (10, "1 Nov to 8 Nov")):
                mine = lambda r: r["utc"] == at(day) and (not sort or r[sort] == name)                           # noqa: B023, E731
                self.stopped(self.changed(key, lambda rows: [r for r in rows if not mine(r)]), (name,), "it gave no answer from %s on omarchy" % week)      # noqa: B023
                failed = {"outcome": "error" if key == "models" else "failed"}
                self.stopped(self.changed(key, lambda rows: [{**r, **failed} if mine(r) else r for r in rows]), (name,), "it gave no answer from %s on omarchy" % week)      # noqa: B023
        self.stopped(self.changed("models", lambda rows: [r for r in rows if r["utc"] != at(10) or r["rule"] != "wrong"]), ("wrong",), "it gave no answer from 1 Nov to 8 Nov on omarchy")

    def test_a_sample_is_recent_large_and_says_how_it_was_chosen(self):
        old, new = sample(at(13), "wrong", 40, 0.1), sample(at(1), "wrong", 40, 0.1)
        none, few, how = "it has no sample from the last 2 weeks", "its newest sample holds fewer than 20 graded refusals", "its newest sample does not say how it was chosen"
        for rows, reason in (([sample(at(14, -1), "wrong", 40, 0.1)], none), ([sample(at(1), "quiet", 40, 0.1)], none), ([], "the weekly sample log has no rows for this"),
                             ([old, sample(at(1), "wrong", 19, 0.0)], few), ([old, sample(at(1), "wrong", 0, None)], few), (None, "the weekly sample log is not copied from omarchy"),
                             *(([old, {k: v for k, v in new.items() if k != field}], how) for field in ("window_days", "unmatched", "errors", "upheld_rate"))):
            samples = {} if rows is None else {"samples": rows}
            on = "" if rows is None else " on omarchy"
            rest = {k: v for k, v in evidence().items() if k != "samples"}
            self.stopped({**rest, **samples}, ("wrong",), "no usable sample covers its refusals since 7 Nov: " + reason + on)       # omarchy refused, and has no sample that counts
            p, _ = section(rest, copy={**rest, **samples})
            if rows and rows[0]["rule"] == "wrong":
                self.assertEqual(why_not(p, "wrong"), "the weekly sample log is missing on the pod; " + reason + on)                # no machine has one that counts
            self.assertNotIn("wrong", proposed(p))
        for rows, reason in (([old, sample(at(1), "wrong", 40, 0.5)], "at least half of the refusals in its newest sample were right"), ([sample(at(2), "wrong", 40, 0.9), new], None)):
            self.stopped({**evidence(), "samples": rows}, ("wrong",) if reason else (), reason)
        p, _ = section(evidence(), copy={**evidence(), "samples": [sample(at(1), "wrong", 20, 0.45)]})
        self.assertEqual(rail(p, "wrong")["right"], "4 of 40, from 7 Nov to 14 Nov on the pod; 9 of 20, from 7 Nov to 14 Nov on omarchy")      # never added up
        self.assertIn("wrong", proposed(p))
        for days in (0, 10 ** 9):
            self.assertEqual(section({"samples": [{**new, "window_days": days}]})[0]["bad"], ["the weekly sample log: 1"])

    def test_a_machine_that_refused_nothing_needs_no_sample(self):
        quiet = self.changed("models", lambda rows: rows[:-1] + [check(at(9), "stop", "wrong", "refused")])       # its last refusal is older than the days the sample covers
        del quiet["samples"]
        p, _ = section(quiet, copy=evidence())
        self.assertIn("too few of its sampled refusals were right: 4 of 40, from 7 Nov to 14 Nov on omarchy. It refused nothing on the pod since 7 Nov, so there was nothing to sample. They were not picked", dict(p["proposed"])["wrong"])
        self.assertIn("wrong", proposed(section({**quiet, "samples": [sample(at(30), "wrong", 40, 0.1)]}, copy=evidence())[0]))       # an old sample there takes nothing away
        half = section({**quiet, "samples": [sample(at(9), "wrong", 40, 0.9)]}, copy=evidence())[0]
        self.assertEqual(why_not(half, "wrong"), "at least half of the refusals in its newest sample were right")
        for rows, reason in (([check(at(8, 1), "stop", "wrong", "refused")], "no usable sample covers its refusals since 7 Nov: the weekly sample log is missing on the pod"),
                             ([check(at(3), "stop", "wrong", "refused"), check(at(2), "stop", "wrong", "refused")], "no usable sample covers its refusals since 7 Nov: the weekly sample log is missing on the pod"),
                             ([check(at(3), "mode", "wrong", "mode-updated", 0, "off")], "it was off for some or all of that time on the pod"), (["{cut off"], "1 row of the small-model log could not be read on the pod")):
            p, _ = section({**quiet, "models": quiet["models"] + rows}, copy=evidence())
            self.assertEqual((why_not(p, "wrong"), "wrong" in proposed(p)), (reason, False))
        for action in ("refuse", "deny"):                                                                          # a refusal that only the refusal log has
            p, _ = section({**quiet, "guard": quiet["guard"] + [refuse(at(1), "wrong:1", action, tool="agent-check")]}, copy=evidence())
            self.assertEqual(why_not(p, "wrong"), "no usable sample covers its refusals since 7 Nov: the weekly sample log is missing on the pod")
        p, _ = section({**quiet, "models": [r for r in quiet["models"] if r["rule"] != "wrong"]}, copy=evidence())
        self.assertEqual(why_not(p, "wrong"), "it has no record before 1 Nov on the pod")

    def test_a_sample_of_a_check_done_by_code_proposes_nothing(self):
        for name, key, row in (("stash", "guard", refuse(at(1), "stash")), (pw.PUBLIC, "public", public(at(1), "refused"))):
            p, _ = section({**evidence(), key: evidence()[key] + [row], "samples": [sample(at(1), name, 40, 0.1)]})
            self.assertEqual((name in proposed(p), p["silent"] == ["stash"]), (False, name != "stash"))

    def test_a_shared_newest_sample_does_not_bring_back_an_older_one(self):
        old, new = sample(at(8), "wrong", 20, 1.0), sample(at(1), "wrong", 40, 0.25)
        p, _ = section({**evidence(), "samples": [new]}, copy={**evidence(), "samples": [old, new]})
        self.assertEqual(rail(p, "wrong")["right"], "10 of 40, from 7 Nov to 14 Nov on omarchy")
        self.assertIn("wrong", proposed(p))

    def test_any_catch_in_the_period_stops_the_no_catch_proposal(self):
        self.stopped(self.changed("models", lambda rows: rows + [check(at(29), "stop", "quiet", "refused")]), (), "")
        for outcome in ("refused", "counted", "let-through"):
            p, _ = section(self.changed("models", lambda rows: rows + [check(at(27), "stop", "quiet", outcome)]))        # noqa: B023
            self.assertNotIn("quiet", proposed(p), outcome)
            self.assertEqual(p["thin"], ["2 guardrails: " + pw.CAUGHT])                                          # and apply
        for row, key, name in ((refuse(at(3), "stash", "override"), "guard", "stash"), (refuse(at(3), "quiet:1", tool="agent-check"), "guard", "quiet"), (public(at(3), "skipped"), "public", pw.PUBLIC)):
            self.assertNotIn(name, proposed(section(self.changed(key, lambda rows: rows + [row]))[0]))           # noqa: B023

    def test_the_flagger_is_never_proposed(self):
        """No log says whether a flag was right. Here it answered in every week and flagged nothing, in the rows of either tool."""
        for row in (lambda d: land(at(d), "flag", "checked", "f", 7, pr=7, cost_usd=0.1), lambda d: review(at(d), "checked", "f", 7, stage="hint", cost_usd=0.1)):
            p, _ = section({**evidence(), "land": [row(d) for d in (40, 24, 17, 10, 1)], "samples": [sample(at(1), pw.FLAGGER, 40, 0.1)]})
            self.assertEqual((counts(p, pw.FLAGGER), pw.FLAGGER in proposed(p), why_not(p, pw.FLAGGER)), ((0, 0, None), False, "no log says whether its flags were right"))


class FormTest(unittest.TestCase):
    """What the page says when a log is cut off, half copied, switched off or in a form it does not know."""

    def test_a_final_row_that_does_not_say_what_landed_is_skipped_and_never_proves_no_merge(self):
        base = [land(at(20), "load", "ok", "r0", 1), land(at(1), "load", "ok", "r1", 5)]
        merged = land(at(1), "result", "merged", "r1", 5)
        for row in ({**merged, "prs": []}, {**merged, "prs": None}, {**merged, "repo": ""}, {**merged, "outcome": "landed"}, {**merged, "action": "owner-override", "outcome": "merged"}, {**merged, "stage": ""}):
            p, _ = section({"land": [*base, row]})
            self.assertEqual(p["bad"], ["the landing log: 1"], row)
            for label in ("PRs merged by land", "Time to merge", "Tries at landing that were refused"):
                self.assertEqual(change(p, label)["this"]["gap"], "nothing found, but 1 row of the landing log could not be read", row)
            self.assertEqual(change(p, "PRs merged by land")["last"], pw.cell(0))
        for row in (land(at(1), "review", "wrote", "r1", 5, pr=5), land(at(1), "flag", "looked", "r1", 5, pr=5), {**land(at(1), "review", "dismissed", "r1", 5, id="F1"), "action": "flag-ruling"},
                    {**land(at(1), "review", "new", "r1", 5, pr=5, id="F1"), "action": "flag-ruling"}, {**land(at(1), "review", "dismissed", "r1", 5, pr=5), "action": "flag-ruling"}):
            self.assertEqual(section({"land": [*base, row]})[0]["bad"], ["the landing log: 1"], row)

    def test_a_review_of_a_batch_with_no_pr_counts_for_nobody_and_is_said(self):
        batch = {**land(at(2), "review", "written", "r1", 5), "prs": [5, 16]}
        rows = [land(at(20), "load", "ok", "r0", 1), land(at(2, 1), "review", "written", "r2", 5), {**batch, "run": "r3"}, batch, {**land(at(1), "result", "merged", "r3", 5), "prs": [5, 16]}]
        got = change(section({"land": rows})[0], "Review rounds per merged PR")["this"]
        note = "2 tries with a review that does not say which PR of its batch it was for, not counted"
        self.assertEqual((got["value"], got["note"]), ("1", "1 of 2 PRs; the logs do not have the others; " + note))          # r2 is of one PR
        got = change(section({"land": [rows[0], *rows[2:]]})[0], "Review rounds per merged PR")["this"]
        self.assertEqual(got["gap"], "the logs do not have it for any of the 2 merged PRs; " + note)
        named = [{**r, "pr": 16} if r["stage"] == "review" and len(r["prs"]) == 2 else r for r in rows]
        self.assertEqual(change(section({"land": named})[0], "Review rounds per merged PR")["this"], pw.cell("1.5"))

    def test_rounds_say_when_the_review_log_was_not_read(self):
        gone = pw.Log(pw.REVIEW, [pw.Part(pw.REVIEW[1], "both machines", clock=NOW, problem="is missing on this machine")])
        self.assertEqual(change(section(full_logs(), gone)[0], "Review rounds per merged PR")["this"], pw.cell("1.5", note="the review log is missing on this machine"))

    def test_on_off_rows_and_skipped_checks_are_not_calls(self):
        switch, skipped = check(at(1), "mode", "a", "mode-updated", 0, "off"), check(at(1), "stop", "a", "skipped-off", 0, "off")
        call = check(at(1), "stop", "a", "pass", None)
        p, html = section({"models": [check(at(8), "stop", "a", "pass"), switch, skipped, call]})
        self.assertEqual((rail(p, "a")["cost"]["this"]["gap"], change(p, "Cost of the small models")["this"]["value"]), ("no price logged for 1 call", None))
        self.assertNotIn("$0.00", html.split("What each guardrail")[0].split("Last week")[0])
        p, _ = section({"models": [check(at(20), "stop", "a", "pass"), check(at(8), "stop", "a", "pass"), switch, skipped]})
        self.assertEqual((rail(p, "a")["caught"]["this"]["gap"], rail(p, "a")["caught"]["last"]), ("it gave no answer in that time", pw.cell(0)))       # off for the week is not "refused nothing"

    def test_a_small_amount_is_not_shown_as_nothing(self):
        for cost, shown in ((0.004, "under $0.01"), (0.0099, "under $0.01"), (0.01, "$0.01"), (0, "$0.00")):
            self.assertEqual(rail(section({"models": [check(at(8), "stop", "a", "pass"), check(at(1), "stop", "a", "pass", cost)]})[0], "a")["cost"]["this"]["value"], shown)

    def test_a_zero_from_a_stale_copy_is_not_a_zero(self):
        logs = {"guard": [refuse(at(40), "stash"), refuse(at(9), "apply"), refuse(at(5), "poll")]}
        p, _ = section(logs, copy=logs, copy_clock=at(3))
        self.assertEqual((rail(p, "stash")["caught"]["this"]["gap"], rail(p, "stash")["caught"]["last"]["value"]), ("nothing found, but the logs of omarchy are old", 0))
        self.assertEqual(rail(p, "poll")["caught"]["this"], pw.cell(1, note="the logs of omarchy are old"))


class TwoMachinesTest(unittest.TestCase):
    """The page on the pod: its own logs and the copy of omarchy's."""

    def test_a_landing_without_its_evidence_is_a_skipped_row_and_said(self):
        """The shared reader counts no landing without it. Here it must not vanish: the page would say that nothing was merged."""
        merged, passed = land(at(1), "result", "merged", "r1", 5), override(at(1), "o1", 6)
        for good, bad in ((merged, {"merge_sha": None}), (merged, {"merge_sha": "c" * 39}), (passed, {"merge_sha": ""}), (passed, {"card": ""}), (passed, {"reason": None})):
            for row, skipped in ((good, 0), ({**good, **bad}, 1)):
                rows = [land(at(20), "load", "ok", "r0", 1), row, land(at(0, -5), "load", "ok", "r9", 1)]
                p, html = section({"land": rows})
                label = "PRs merged by the owner's override" if good is passed else "PRs merged by land"
                self.assertEqual((change(p, label)["this"]["value"], p["bad"]), (None if skipped else 1, ["the landing log: 1"] * skipped), bad)
                self.assertNotIn(SECRET, html)

    def test_an_override_and_its_copy_with_a_fixed_word_for_the_reason_are_one(self):
        full = [land(at(20), "load", "ok", "r0", 1), override(at(1), "o1", 6)]
        cut = [{**row, "reason": "given"} for row in full]
        self.assertEqual(change(section({"land": full}, copy={"land": cut})[0], "PRs merged by the owner's override")["this"]["value"], 1)
        self.assertNotIn(SECRET, repr(pw.pick_land(full[1])))          # nothing after this step holds the text

    def test_both_are_counted_and_a_row_in_both_files_counts_once(self):
        logs = full_logs()
        copy = {"land": [override(at(30), "c0", 1), land(at(30), "load", "ok", "c0", 1), land(at(1), "load", "ok", "c1", 20), land(at(1, 2), "flag", "checked", "c1", 20, pr=20, cost_usd=0.25), land(at(1, 5), "review", "written", "c1", 20, pr=20), land(at(1, 50), "result", "merged", "c1", 20),
                         land(at(1, 51), "result", "refused", "c2", 21, failed_stage="load")],
                "guard": [refuse(at(40), "stash"), refuse(at(3), "apply")],
                "models": [check(at(30), "stop", "unverified-assertion", "pass"), check(at(3), "stop", "unverified-assertion", "refused", 0.5)],
                "samples": [sample(at(1), "unverified-assertion", 10, 0.5)], "public": [public(at(9), "pass"), public(at(1), "refused")]}
        alone, _ = section(logs)
        p, html = section(logs, copy=copy, copy_clock=at(0, -450))
        self.assertEqual([change(p, "PRs merged by land")[w] for w in ("this", "last")], [pw.cell(3), pw.cell(1)])
        self.assertEqual(change(p, "Tries at landing that were refused")["this"], pw.cell(2))
        self.assertEqual([rail(p, n)["caught"]["this"] for n in ("apply", "unverified-assertion", pw.PUBLIC)], [pw.cell(2)] * 3)
        self.assertEqual(rail(p, "unverified-assertion")["cost"]["this"], pw.cell("$0.75", note="shared by all the reply checks"))
        self.assertEqual(rail(p, pw.FLAGGER)["cost"]["this"]["value"], "$0.75")
        self.assertEqual(rail(p, "unverified-assertion")["right"], "10 of 40, from 7 Nov to 14 Nov on the pod; 5 of 10, from 7 Nov to 14 Nov on omarchy")
        self.assertNotIn("only</span>", html)
        self.assertEqual(p["missing"], [])
        self.assertIn("The logs of the pod run up to 10 min ago. The logs of omarchy run up to 7 h ago.", html)
        same, _ = section(logs, copy=logs, copy_clock=at(0))
        numbers = lambda p: ([weeks[w]["value"] for _, _, weeks in p["changes"] for w in weeks],  # noqa: E731
                             [(r["name"], [c and [x["value"] for x in c.values()] for c in (r["caught"], r["flagged"], r["passed"])], r["cost"] and [x["value"] for x in r["cost"].values()]) for r in p["guardrails"]])
        self.assertEqual(numbers(same), numbers(alone))

    def test_equal_rows_within_one_file_are_all_kept(self):
        twice = [refuse(at(2), "poll")] * 2
        p, _ = section({"guard": twice}, copy={"guard": twice + twice[:1]})
        self.assertEqual(rail(p, "poll")["caught"]["this"]["value"], 3)

    def test_a_landing_row_and_its_cut_down_copy_are_one_event(self):
        old = [land(at(30), "load", "ok", "r0", 1)]
        hint = review(at(2), "checked", "v1", 7, stage="hint", cost_usd=0.5, positive=True)
        flag = land(at(2), "flag", "checked", "r1", 7, pr=7, cost_usd=0.25)
        full = [*old, hint, flag, flag, land(at(1), "result", "refused", "r1", 7, failed_stage="load")]                              # two equal calls in one file are two
        for pod, copy in ((with_ids(full), cut_down(full)), (cut_down(full), with_ids(full))):
            p = section({"land": pod}, copy={"land": copy})[0]
            row = rail(p, "land-flagger")
            self.assertEqual((row["flagged"]["this"], row["cost"]["this"], change(p, "Tries at landing that were refused")["this"]), (pw.cell(1), pw.cell("$1.00"), pw.cell(1)))

    def test_two_events_that_look_alike_on_two_machines_are_two(self):
        """The public-text log has no ids and its time has no fraction: here only a field the page does not use tells the two apart."""
        logs = [{"public": [public(at(30), "pass"), {**public(at(2), "refused"), "duration_s": n}]} for n in (1, 2)]
        self.assertEqual(rail(section(logs[0], copy=logs[1])[0], pw.PUBLIC)["caught"]["this"], pw.cell(2))

    def test_one_event_in_both_files_is_one_whatever_the_order_of_its_keys(self):
        for key, rows in full_logs().items():
            logs = {**full_logs(), key: [json.dumps(dict(reversed(r.items()))) + "\n" for r in rows]}
            p, _ = section(full_logs(), copy=logs, copy_clock=at(0))
            alone, _ = section(full_logs())
            self.assertEqual([(counts(p, r["name"]), r["cost"] and [x["value"] for x in r["cost"].values()]) for r in p["guardrails"]], [(counts(alone, r["name"]), r["cost"] and [x["value"] for x in r["cost"].values()]) for r in alone["guardrails"]], key)
        one = {**check(at(1), "stop", "a", "refused"), "action_id": "7"}
        self.assertEqual(rail(section({"models": [one]}, copy={"models": [{**one, "extra": 1}]})[0], "a")["caught"]["this"]["value"], 1)

    def test_a_guard_refusal_counts_when_its_machine_has_no_small_model_log(self):
        p, _ = section({"models": [check(at(15), "stop", "a", "pass"), check(at(2), "stop", "a", "pass")]}, copy={"guard": [refuse(at(15), "b"), refuse(at(1), "a:abc", tool="agent-check")]}, copy_clock=at(0))
        self.assertEqual((rail(p, "a")["caught"]["this"], rail(p, "a")["flagged"]["this"]), (pw.cell(1), pw.cell(0, note="the pod only")))

    def test_an_override_alone_is_coverage_of_its_machine(self):
        passed = override(at(1), "o1", 1)
        for logs, copy, note in (({"land": [passed]}, None, ""), ({"land": [passed]}, {}, "the pod only; "), ({}, {"land": [passed]}, "omarchy only; ")):
            got = change(section(logs, copy=copy)[0], "PRs merged by the owner's override")["this"]
            self.assertEqual(change(section(logs, copy=copy)[0], "Time to merge")["this"]["gap"], "the logs do not have it for any of the 1 merged PRs")       # it was never a try at landing
            self.assertEqual((got["value"], got["note"]), (1, note + "since 14 Nov, when this log starts" + ("" if copy is None else " on " + note.split(" only")[0])))

    def test_a_log_not_in_the_copy_names_the_machine_each_number_covers(self):
        copy = full_logs()
        for key in ("land", "guard", "samples", "public"):
            del copy[key]
        p, html = section(full_logs(), copy=copy, copy_clock=at(0))
        self.assertEqual(p["missing"][1], "The refusal log is not copied from omarchy (agent-harness/guard.jsonl). Not measured there: refusals by code guardrails.")
        self.assertEqual(len(p["missing"]), 4)
        self.assertEqual(change(p, "PRs merged by land")["this"], pw.cell(2, note="the pod only"))
        self.assertEqual(rail(p, "apply")["caught"]["this"], pw.cell(1, note="the pod only"))
        self.assertEqual(rail(p, pw.FLAGGER)["cost"]["this"], pw.cell("$0.50", note="the pod only"))
        self.assertIn("the landing log: the pod only", change(p, "Cost of the small models")["this"]["note"])
        self.assertNotIn("stash", [n for n, _ in p["proposed"]])              # omarchy may have caught some: no proposal from half the picture
        self.assertIn("omarchy: not read", html)

    def test_a_cut_down_copy_gives_the_same_numbers_as_the_full_log(self):
        whole, _ = section(full_logs())
        own = {k: v for k, v in full_logs().items() if k != "land"}
        p, _ = section(own, copy={**own, "land": cut_down(full_logs()["land"])})
        for label in ("PRs merged by land", "PRs merged by the owner's override", "Review rounds per merged PR", "Time to merge", "Tries at landing that were refused", "— " + pw.STAGES["review"]):
            self.assertEqual([change(p, label)[w]["value"] for w in ("this", "last")], [change(whole, label)[w]["value"] for w in ("this", "last")], label)
        for part in ("flagged", "cost"):
            self.assertEqual([rail(p, pw.FLAGGER)[part][w]["value"] for w in ("this", "last")], [rail(whole, pw.FLAGGER)[part][w]["value"] for w in ("this", "last")], part)

    def test_refusals_with_no_stage_or_another_one_read_plainly(self):
        logs = full_logs()
        logs["land"] += [land(at(1), "result", "refused", "x1", 40), land(at(1), "result", "refused", "x2", 41, failed_stage="other")]
        p, html = section(logs)
        self.assertEqual([change(p, "— " + pw.STAGES[stage])["this"]["value"] for stage in ("", "other", "review")], [1, 1, 1])
        self.assertIn("the log does not say where", html)

    def test_only_the_copy_has_a_log(self):
        logs = full_logs()
        del logs["guard"]
        p, _ = section(logs, copy=full_logs(), copy_clock=at(0))
        self.assertEqual(p["missing"], ["The refusal log is missing on the pod (agent-harness/guard.jsonl). Not measured there: refusals by code guardrails."])
        self.assertEqual(rail(p, "apply")["caught"]["this"], pw.cell(1, note="omarchy only"))
        self.assertEqual(rail(p, "apply")["passed"]["this"], pw.cell(1, note="omarchy only"))

    def test_no_copy_at_all_is_not_zero(self):
        p, html = section({}, copy={}, copy_clock=None)
        self.assertEqual(change(p, "PRs merged by land")["this"]["gap"], "the landing log is missing on the pod; the landing log is not copied from omarchy")
        self.assertIn("The logs of omarchy have no clock", html)

    def test_an_old_copy_is_said_and_a_quiet_log_is_not_called_old(self):
        for clock, alarm in ((at(1, -719), False), (at(1, -721), True), (at(5), True)):
            p, html = section(full_logs(), copy=full_logs(), copy_clock=clock)
            self.assertEqual([a for _, a in p["clocks"]], [False, alarm, False], clock)          # the pod, omarchy, and the copy of its landing log
        self.assertIn("The logs of omarchy are old: the newest row is from 5 days ago.", html)
        p, html = section(full_logs(), copy={**full_logs(), "public": [public(at(20), "pass")]}, copy_clock=at(0))
        self.assertNotIn("Logs this page could not read in full, or that are old", html)
        self.assertIn("The public-text log. the pod: last row 24 h ago, omarchy: last row 20 days ago", html)
        self.assertEqual(rail(p, pw.PUBLIC)["caught"]["this"]["note"], "the pod only")

    LAND_FIGURES = ("PRs merged by land", "Review rounds per merged PR", "Time to merge", "Tries at landing that were refused")
    WARNING = "Logs this page could not read in full, or that are old"

    def test_a_landing_log_that_is_no_longer_copied_is_said_although_the_other_logs_are_fresh(self):
        p, html = section(evidence(), copy={**evidence(), **{"land": full_logs()["land"]}}, copy_made=at(0, -40 * 60))
        for label in self.LAND_FIGURES:
            self.assertIn("the landing log was last copied from omarchy on 13 Nov", change(p, label)["this"]["note"], label)
            self.assertNotIn("copied", change(p, label)["last"]["note"], label)          # it was made after last week ended
        self.assertEqual(p["clocks"][1:], [("The logs of omarchy run up to 0 min ago.", False),
                                           ("The landing log of omarchy was last copied 40 h ago: what landed or was reviewed there since is not counted.", True)])
        self.assertIn("<li>The landing log of omarchy was last copied 40 h ago", html.split(self.WARNING)[1])
        self.assertNotIn("the logs of omarchy are old", html)
        self.assertEqual(set(proposed(p) + p["silent"]), CLAIMS)                            # none of today's claims rests on the landing log
        zero = section(full_logs(), copy={"land": [land(at(30), "load", "ok", "r0", 1), land(at(4), "load", "ok", "r0", 1)]}, copy_made=at(3))[0]
        self.assertEqual(change(zero, "PRs merged by the owner's override")["this"]["gap"], "nothing found, but the landing log was last copied from omarchy on 12 Nov")

    def test_a_claim_that_rests_on_the_landing_log_needs_a_fresh_copy(self):
        quiet = [land(at(40), "load", "ok", "r0", 1), land(at(3), "load", "ok", "r1", 1)]
        for made, missing in ((at(0, -35 * 60), ""), (at(0, -37 * 60), "the landing log was last copied from omarchy on 13 Nov")):
            log = pw.read_process([pw.Machine("omarchy", "", True)], NOW, lambda m, name, tail=None: [json.dumps({**r, "utc": at(0)}) for r in quiet], lambda m, name: pw.when(made))["land"]
            row = {"seen": {"omarchy": [(pw.when(at(40)), False, True)]}, "each": False}
            self.assertEqual(pw.lacking(row, NOW - pw.QUIET, NOW, [log]), missing)

    def test_a_fresh_landing_copy_is_not_called_old_when_the_other_logs_are(self):
        for clock, said in ((at(5), "the logs of omarchy are old"), (None, "the logs of omarchy have no clock")):
            p, _ = section(full_logs(), copy=full_logs(), copy_clock=clock, copy_made=at(0, -450))
            for label in self.LAND_FIGURES:
                self.assertNotIn("omarchy", change(p, label)["this"]["note"], label)
            self.assertIn(said, rail(p, "apply")["caught"]["this"]["note"])
            self.assertEqual([alarm for _, alarm in p["clocks"]], [False, True, False])

    def test_a_quiet_landing_log_that_is_still_copied_is_no_warning(self):
        rows = [land(at(30), "load", "ok", "r0", 1), *new_land(3, "r1", 7)]
        p, html = section(full_logs(), copy={**full_logs(), "land": rows}, copy_made=at(0, -450))
        self.assertNotIn(self.WARNING, html)
        self.assertEqual(html.count("The landing log of omarchy was last copied 7 h ago: what landed or was reviewed there since is not counted."), 1)
        self.assertEqual(change(p, "PRs merged by the owner's override")["this"], pw.cell(0))

    def test_omarchy_itself_has_no_copy_to_date(self):
        for logs in (full_logs(), {"land": [land(at(30), "load", "ok", "r0", 1), *new_land(3, "r1", 7)]}):
            p, html = section(logs, copy_made=at(5))
            self.assertEqual(p["clocks"], [("The logs of omarchy run up to 10 min ago.", False)])
            self.assertNotIn("last copied", html)

    def test_a_rule_is_off_only_when_every_machine_switched_it_off(self):
        p, html = section(full_logs(), copy={"models": [check(at(3), "stop", "unlinked-report", "refused")]})
        self.assertIn("unlinked-report</code> · switched off on the pod<", html)
        self.assertNotIn("unlinked-report", proposed(p))

    def test_the_copy_is_skipped_only_on_omarchy_and_only_by_default(self):
        desktop, pod = {"STEWARD_HOSTNAME": "omarchy", "HOME": "/h"}, {"STEWARD_HOSTNAME": "agent-host", "HOME": "/h"}
        self.assertEqual([m.name for m in pw.machines("/own", env=desktop)], ["omarchy"])
        self.assertEqual([(m.name, m.root) for m in pw.machines("/own", "/copy", desktop)], [("the pod", "/own"), ("omarchy", "/copy")])
        self.assertEqual([(m.name, m.root, m.copied) for m in pw.machines("/own", env=pod)], [("the pod", "/own", False), ("omarchy", "/h/omarchy-state", True)])


@unittest.skipUnless(sys.platform.startswith("linux"), "the report is installed on Linux only")
class CommandTest(unittest.TestCase):
    """The installed layout under a scratch home, through the real command. No finding needs a class, so no model is called."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, share = Path(tmp.name), Path(tmp.name) / ".local/share"
        self.state, self.now = self.home / ".local/state", datetime.now(timezone.utc)
        (self.home / ".local/bin").mkdir(parents=True)
        shutil.copy(REPO / "dot_local/bin/executable_mistakes-report", self.home / ".local/bin/mistakes-report")
        shutil.copytree(REPORT, share / "mistakes-report", ignore=shutil.ignore_patterns("__pycache__"))
        self.reader = share / "agent-harness/workflow_clients/fleet_sources.py"
        self.reader.parent.mkdir(parents=True)
        shutil.copy(REPO / "dot_local/share/agent-harness/workflow_clients/fleet_sources.py", self.reader)

    def ago(self, minutes):
        return (self.now - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def run_command(self):
        """-> (the page as plain text, the last run record)."""
        env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "STEWARD_HOSTNAME": "agent-host"}
        done = subprocess.run(["sh", str(self.home / ".local/bin/mistakes-report"), "--no-publish"], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        page = (self.state / "mistakes-report/page.html").read_text()
        return htmllib.unescape(re.sub(r"<[^>]+>", " ", page)), json.loads((self.state / "mistakes-report/runs.jsonl").read_text().splitlines()[-1])

    def test_the_command_writes_the_section_and_a_run_record(self):
        write_logs(self.state, {"land": [land(self.ago(50), "load", "ok", "r1", 7), land(self.ago(40), "review", "written", "r1", 7, pr=7), land(self.ago(30), "result", "merged", "r1", 7)]})
        write_logs(self.home / "omarchy-state", {"models": [check(self.ago(400), "stop", "unlinked-report", "refused")]}, self.ago(420))
        with open(self.home / "omarchy-state" / pw.CLOCK, "a") as fh:
            fh.write('{"utc": "2026-11-1')                                    # cut off by the copy: the row before it tells the time
        text, record = self.run_command()
        self.assertIn("20 min", text)
        self.assertIn("The logs of omarchy run up to 7 h ago.", text)
        self.assertRegex(text, r"unlinked-report\s+1\s+omarchy only")
        self.assertIn("The refusal log is not copied from omarchy (agent-harness/guard.jsonl).", text)
        self.assertEqual((len(record["logs_missing"]), len(record["logs_old"]), record["removal_proposals"]), (9, 1, []))      # 4 on each machine and the review log; the pod has no clock

        self.reader.unlink()                                                  # a machine without the shared reader says so and still writes the page
        self.assertIn("the shared reader fleet_sources.py is not installed", self.run_command()[0])

    def test_the_age_of_the_landing_copy_is_the_time_its_file_was_written(self):
        write_logs(self.state, {}, self.ago(1))
        write_logs(self.home / "omarchy-state", {"land": [land(self.ago(5000), "load", "ok", "r1", 7), land(self.ago(4000), "result", "merged", "r1", 7)]}, self.ago(1))
        text, record = self.run_command()
        self.assertIn("The landing log of omarchy was last copied 0 min ago", text)
        self.assertEqual(record["logs_old"], [])
        written = (self.now - timedelta(hours=40, minutes=5)).timestamp()
        os.utime(self.home / "omarchy-state" / pw.LOGS["land"][0], (written, written))
        text, record = self.run_command()
        self.assertEqual(text.count("The landing log of omarchy was last copied 40 h ago"), 2)          # in the sentence and in the warning box
        self.assertEqual(len(record["logs_old"]), 1)

    def test_an_empty_clock_file_is_no_clock(self):
        write_logs(self.home / "omarchy-state", {}, self.ago(1))
        (self.home / "omarchy-state" / pw.CLOCK).write_text("")
        where = [pw.Machine("the pod", str(self.state)), pw.Machine("omarchy", str(self.home / "omarchy-state"), True)]
        self.assertEqual({p.clock for log in pw.read_process(where, self.now).values() for p in log.parts}, {None})
        text, record = self.run_command()
        self.assertIn("The logs of omarchy have no clock", text)
        self.assertEqual(len(record["logs_old"]), 2)

    def test_odd_rows_in_every_log_do_not_stop_the_command(self):
        rows = ["null", "[1]", '{"ts": 5, "utc": 5}', {"utc": self.ago(1), "action": "stop", "rule": [1], "outcome": "pass"}, {"ts": self.ago(1), "action": "refuse", "rule": {"a": 1}},
                {**sample(self.ago(1), "a", 30, 0.1), "upheld_rate": "low"}, land(self.ago(1), "flag", "checked", "r1", 7, pr=7, cost_usd="cheap")]
        write_logs(self.state, {key: rows for key in pw.LOGS})
        folder = self.home / ".local/share/agent-traces/emitted/review/app#1"
        folder.mkdir(parents=True)
        (folder / "findings.jsonl").write_text('{"event": "finding", "effective": "blocking", "at": "%s"}\n{"event": "escape", "at": "%s", "text": [1]}\nnull\n' % (self.ago(1), self.ago(1)))
        text, record = self.run_command()
        self.assertIn("Rows skipped because they could not be read or had a wrong shape", text)
        self.assertIn("the review log: 3", record["rows_skipped"])
        self.assertEqual(len(record["rows_skipped"]), 6)

    def test_confirm_selected_row_is_clean_and_not_damaged(self):
        row = {"action_id": "89ad648f1fe0", "utc": at(1), "action": "confirm", "rule": "empty-promise",
               "playbook_id": "9a4c2e17", "model": "", "mode": "", "outcome": "selected", "confidence": None,
               "duration_ms": 5, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0,
               "session": "s1", "error": None, "invocation_id": "inv1", "detail": "record=1"}
        part = pw.parse([json.dumps(row), json.dumps({**row, "rule": "", "outcome": "invalid-arg"})], pw.pick_check, pw.Part("the small-model log", "omarchy", clock=NOW), NOW)
        self.assertEqual((len(part.bad), len(part.rows)), (0, 0))
        bad_part = pw.parse([json.dumps({**row, "outcome": "unexpected"})], pw.pick_check, pw.Part("the small-model log", "omarchy", clock=NOW), NOW)
        self.assertEqual(len(bad_part.bad), 1)

    def test_a_fault_in_the_section_leaves_the_other_tables_and_is_recorded(self):
        with open(self.home / ".local/share/mistakes-report/process_week.py", "a") as fh:
            fh.write("\ndef build(*args):\n    raise ZeroDivisionError('boom')\n")
        text, record = self.run_command()
        self.assertIn("This section could not be made this week.", text)
        self.assertIn("3. Tool calls that fail the same way", text)
        self.assertEqual(record["process_error"], "ZeroDivisionError: boom")


if __name__ == "__main__":
    unittest.main()
