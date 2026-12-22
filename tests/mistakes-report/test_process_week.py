"""The "How the process did" section on small made-up logs: a missing file, a broken line, an empty week, two machines, and the command run as it is installed.

Run: python3 tests/mistakes-report/test_process_week.py
"""
import html as htmllib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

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
            "duration_ms": 0, "reason": SECRET, **extra}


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
        "models": [check(at(40), "stop", "unverified-assertion", "pass"), check(at(2), "stop", "unverified-assertion", "refused", 0.25),
                   check(at(2), "stop", "quantitative-show-work", "pass", 0), check(at(2), "stop", "all", "pass-retry", 0),
                   check(at(40), "stop", "unlinked-report", "pass"), check(at(1), "stop", "unlinked-report", "skipped-off", 0, "off"),
                   check(at(2), "quiet", "quiet-judge", "handoff"), check(at(2), "mode", "unlinked-report", "mode-updated", 0)],
        "samples": [sample(at(1), "unverified-assertion", 40, 0.25), sample(at(1), "quantitative-show-work", 5, 0.2)],
        "public": [public(at(9), "pass"), public(at(2), "refused"), public(at(2), "skipped"), public(at(1), "failed")]}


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
    got = [(NOW - timedelta(days=d), kind, item, n) for d, kind, item, n in rows]
    return pw.Log(pw.REVIEW, [pw.Part(pw.REVIEW[1], "both machines", rows=got, first=min(got)[0], last=max(got)[0])])


REVIEW = review_log((10, "escape", "app#3", 1), (4, "round", "app#8", 1), (2, "escape", "app#5", 2), (1, "round", "app#6", 1))


def section(logs, review=REVIEW, now=NOW, copy=None, copy_clock=None):
    """logs: this machine's. copy: the copy of omarchy's; None builds the page as omarchy itself does, from one machine."""
    with tempfile.TemporaryDirectory() as tmp:
        write_logs(tmp + "/own", logs, at(0, -10))
        where = [pw.Machine("omarchy", tmp + "/own")]
        if copy is not None:
            write_logs(tmp + "/copy", copy, copy_clock)
            where = [pw.Machine("the pod", tmp + "/own"), pw.Machine("omarchy", tmp + "/copy", True)]
        p = pw.build(*pw.read_process(where), review, mr.windows(now), now)
    return p, pw.render(p)


def change(p, label):
    return next(weeks for name, _, weeks in p["changes"] if name == label)


def rail(p, name):
    return next(r for r in p["guardrails"] if r["name"] == name)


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
        logs["land"] += [land(at(1), "load", "ok", "r5", 11), {**land(at(1, 40), "result", "approved", "o1", 11), "action": "owner-override"}]
        p, _ = section(logs)
        self.assertEqual([change(p, label)["this"]["value"] for label in ("PRs merged by land", "PRs merged by the owner's override", "Time to merge")], [2, 1, "40 min"])
        self.assertEqual(change(self.p, "PRs merged by the owner's override")["this"], pw.cell(0))

    def test_refusals_by_stage(self):
        self.assertEqual(change(self.p, "Tries at landing that were refused")["this"]["value"], 1)
        self.assertEqual([change(self.p, "— review")[w]["value"] for w in ("this", "last")], [1, 0])

    def test_escaped_bugs(self):
        self.assertEqual([change(self.p, "Escaped bugs")[w]["value"] for w in ("this", "last")], [1, 1])

    def test_a_long_silence_about_escapes_is_not_zero(self):
        for review, why in ((review_log((31, "escape", "app#3", 1), (1, "round", "app#6", 1)), "nobody has recorded one since 15 Oct"),
                            (review_log((20, "round", "app#3", 1), (1, "round", "app#6", 1)), "nobody has recorded one in the review log")):
            got = change(section(full_logs(), review)[0], "Escaped bugs")
            self.assertEqual([(got[w]["value"], got[w]["gap"]) for w in ("this", "last")], [(None, why)] * 2)

    def test_a_merged_pr_with_no_review_in_the_logs_is_named_not_counted_as_zero(self):
        logs = full_logs()
        logs["land"] += [land(at(1), "load", "ok", "r5", 11), land(at(1, 1), "result", "merged", "r5", 11)]
        got = change(section(logs)[0], "Review rounds per merged PR")["this"]
        self.assertEqual((got["value"], got["note"]), ("2", "2 of 3 PRs; the logs do not have the others"))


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
        self.assertEqual((row["caught"]["this"]["value"], row["small"], row["cost"]), (1, True, "not measured"))

    def test_a_broken_line_is_counted_and_the_rest_still_read(self):
        logs = full_logs()
        logs["guard"] += ['{"ts": "2026-11-14T0', "[]", '{"rule": "stash", "action": "refuse"}', refuse(at(1), "poll"), '{"ts": "2026-11-1']      # the last one was cut off: skipped
        p, html = section(logs)
        self.assertEqual(p["bad"], ["the refusal log: 3"])
        self.assertIn("Lines that could not be read: the refusal log: 3.", html)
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

    def test_code_guardrails(self):
        row = rail(self.p, "apply")
        self.assertEqual([row["caught"][w]["value"] for w in ("this", "last")], [1, 1])
        self.assertEqual((row["bypassed"], row["cost"], row["small"]), (1, None, False))
        self.assertEqual(rail(self.p, "comment-sync")["caught"]["this"]["value"], 1)              # a deny is a refusal, an allow is not
        self.assertIsNone(rail(self.p, "comment-sync")["bypassed"])                                # it logs no way past: not measured, never 0
        self.assertNotIn("broke", [r["name"] for r in self.p["guardrails"]])                       # an error is not a refusal
        self.assertEqual((rail(self.p, pw.PUBLIC)["caught"]["this"]["value"], rail(self.p, pw.PUBLIC)["bypassed"]), (1, 1))

    def test_a_rule_with_no_description_keeps_its_row_under_its_raw_name(self):
        self.assertIn("<code>brand-new-rule</code>", self.html)
        self.assertEqual(rail(self.p, "brand-new-rule")["caught"]["last"]["gap"], "no record before 14 Nov")

    def test_small_models(self):
        row = rail(self.p, "unverified-assertion")
        self.assertEqual(row["caught"]["this"]["value"], 1)                                        # in both logs, counted once
        self.assertEqual(sum(r["name"] == "unverified-assertion" for r in self.p["guardrails"]), 1)
        self.assertEqual((row["right"], row["cost"]), ("10 of 40 sampled, 14 Nov", "$0.25 shared by all the reply checks"))
        self.assertTrue(rail(self.p, "unlinked-report")["off"])
        self.assertEqual(rail(self.p, "quiet-judge")["caught"]["this"]["value"], "it sorts, it does not refuse")
        flagger = rail(self.p, pw.FLAGGER)
        self.assertEqual((flagger["caught"]["this"]["value"], flagger["right"], flagger["cost"]), (1, "1 of 1 found something the reviewers had not", "$0.50"))
        self.assertNotIn("all", [r["name"] for r in self.p["guardrails"]])

    def test_no_text_from_a_log_reaches_the_page(self):
        self.assertNotIn(SECRET, self.html)
        self.assertNotIn(SECRET, repr(self.p))

    def test_removal_rule(self):
        # stash: nothing in 4 weeks of a log that covers them. unverified-assertion: 10 of 40 right. unlinked-report is off. A sample of 5 is too small.
        self.assertEqual(sorted(self.p["proposed"]), [("stash", "no catch in 4 weeks"), ("unverified-assertion",
            "only 10 of 40 sampled refusals were right. They were not picked at random: the weekly check takes every refusal of the last 7 days for which it can find the corrected "
            "reply that followed. It could not find one for 2. A small model graded the refused replies, not a person")])
        thin = " ".join(self.p["thin"])
        self.assertIn("Too few sampled refusals to judge: quantitative-show-work.", thin)
        self.assertIn("land-flagger has checked 1 PRs; its own rule needs 50.", thin)
        self.assertIn("Nothing is removed unless you decide it.", self.html)

    def test_a_sample_that_does_not_say_how_it_was_chosen(self):
        logs = full_logs()
        for r in logs["samples"]:
            del r["unmatched"]
        self.assertIn("only 10 of 40 sampled refusals were right. The log does not say how they were chosen.</li>", section(logs)[1])

    def test_a_log_younger_than_four_weeks_proposes_nothing_for_no_catch(self):
        logs = full_logs()
        logs["guard"] = [r for r in logs["guard"] if r["rule"] != "stash" and r["ts"] >= at(20)] + [refuse(at(16), "poll", "allow")]
        p, _ = section(logs)
        self.assertNotIn("poll", [n for n, _ in p["proposed"]])
        self.assertIn("do not have 4 full weeks of log from every machine, so the no-catch rule does not apply yet: poll, quantitative-show-work.", " ".join(p["thin"]))

    def test_the_flagger_is_proposed_by_its_own_rule(self):
        logs = full_logs()
        logs["land"] += [land(at(2), "flag", "checked", "f%d" % n, n, pr=n) for n in range(100, 150)]
        self.assertIn((pw.FLAGGER, "1 new findings in 51 PRs"), section(logs)[0]["proposed"])


class TwoMachinesTest(unittest.TestCase):
    """The page on the pod: its own logs and the copy of omarchy's."""

    def test_both_are_counted_and_a_row_in_both_files_counts_once(self):
        logs = full_logs()
        copy = {"land": [{**land(at(30), "result", "approved", "c0", 1), "action": "owner-override"}, land(at(30), "load", "ok", "c0", 1), land(at(1), "load", "ok", "c1", 20), land(at(1, 2), "flag", "checked", "c1", 20, pr=20, cost_usd=0.25), land(at(1, 5), "review", "written", "c1", 20, pr=20), land(at(1, 50), "result", "merged", "c1", 20),
                         land(at(1, 51), "result", "refused", "c2", 21, failed_stage="load")],
                "guard": [refuse(at(40), "stash"), refuse(at(3), "apply")],
                "models": [check(at(30), "stop", "unverified-assertion", "pass"), check(at(3), "stop", "unverified-assertion", "refused", 0.5)],
                "samples": [sample(at(1), "unverified-assertion", 10, 0.5)], "public": [public(at(9), "pass"), public(at(1), "refused")]}
        alone, _ = section(logs)
        p, html = section(logs, copy=copy, copy_clock=at(0, -450))
        self.assertEqual([change(p, "PRs merged by land")[w] for w in ("this", "last")], [pw.cell(3), pw.cell(1)])
        self.assertEqual(change(p, "Tries at landing that were refused")["this"], pw.cell(2))
        self.assertEqual([rail(p, n)["caught"]["this"] for n in ("apply", "unverified-assertion", pw.PUBLIC)], [pw.cell(2)] * 3)
        self.assertEqual(rail(p, "unverified-assertion")["cost"], "$0.75 shared by all the reply checks")
        self.assertEqual(rail(p, pw.FLAGGER)["cost"], "$0.75")
        self.assertEqual(rail(p, "unverified-assertion")["right"], "15 of 50 sampled, 14 Nov")
        self.assertNotIn("only</span>", html)
        self.assertEqual(p["missing"], [])
        self.assertIn("The logs of the pod run up to 10 min ago. The logs of omarchy run up to 7 h ago.", html)
        same, _ = section(logs, copy=logs, copy_clock=at(0))
        numbers = lambda p: ([weeks[w]["value"] for _, _, weeks in p["changes"] for w in weeks],  # noqa: E731
                             [(r["name"], [c["value"] for c in r["caught"].values()], r["right"], r["bypassed"], r["cost"]) for r in p["guardrails"]])
        self.assertEqual(numbers(same), numbers(alone))

    def test_equal_rows_within_one_file_are_all_kept(self):
        twice = [refuse(at(2), "poll")] * 2
        p, _ = section({"guard": twice}, copy={"guard": twice + twice[:1]})
        self.assertEqual(rail(p, "poll")["caught"]["this"]["value"], 3)

    def test_a_log_not_in_the_copy_names_the_machine_each_number_covers(self):
        copy = full_logs()
        for key in ("land", "guard", "samples", "public"):
            del copy[key]
        p, html = section(full_logs(), copy=copy, copy_clock=at(0))
        self.assertEqual(p["missing"][1], "The refusal log is not copied from omarchy (agent-harness/guard.jsonl). Not measured there: refusals by code guardrails.")
        self.assertEqual(len(p["missing"]), 4)
        self.assertEqual(change(p, "PRs merged by land")["this"], pw.cell(2, note="the pod only"))
        self.assertEqual(rail(p, "apply")["caught"]["this"], pw.cell(1, note="the pod only"))
        self.assertEqual(rail(p, pw.FLAGGER)["cost"], "$0.50, the pod only")
        self.assertIn("the landing log covers the pod only", change(p, "Cost of the small models")["this"]["note"])
        self.assertNotIn("stash", [n for n, _ in p["proposed"]])              # omarchy may have caught some: no proposal from half the picture
        self.assertIn("omarchy: not read", html)

    def test_a_landing_log_cut_down_to_landings_gives_the_changes_table_and_nothing_about_the_flagger(self):
        keep = ("ts", "action", "repo", "prs", "change_id", "run", "stage", "outcome", "duration_ms", "merge_sha", "failed_stage")
        cut = [{k: r[k] for k in keep if k in r} for r in full_logs()["land"] if r["action"] == "land"]
        whole, _ = section(full_logs())
        own = {k: v for k, v in full_logs().items() if k != "land"}
        p, html = section(own, copy={**own, "land": cut}, copy_clock=at(0))
        for label in ("PRs merged by land", "PRs merged by the owner's override", "Review rounds per merged PR", "Time to merge", "Tries at landing that were refused", "— review"):
            self.assertEqual([change(p, label)[w]["value"] for w in ("this", "last")], [change(whole, label)[w]["value"] for w in ("this", "last")], label)
        self.assertNotIn(pw.FLAGGER, [r["name"] for r in p["guardrails"]])
        self.assertIn("the landing log has no land-flagger costs on omarchy", change(p, "Cost of the small models")["this"]["note"])
        p, _ = section(full_logs(), copy={**full_logs(), "land": cut}, copy_clock=at(0))
        self.assertEqual((rail(p, pw.FLAGGER)["caught"]["this"], rail(p, pw.FLAGGER)["cost"]), (pw.cell(1, note="the pod only"), "$0.50, the pod only"))

    def test_refusals_with_no_stage_or_another_one_read_plainly(self):
        logs = full_logs()
        logs["land"] += [land(at(1), "result", "refused", "x1", 40), land(at(1), "result", "refused", "x2", 41, failed_stage="other")]
        p, html = section(logs)
        self.assertEqual([change(p, label)["this"]["value"] for label in ("— stage not logged", "— other", "— review")], [1, 1, 1])
        self.assertIn("the log does not say at which stage", html)
        self.assertIn("at a step the log does not name", html)

    def test_only_the_copy_has_a_log(self):
        logs = full_logs()
        del logs["guard"]
        p, _ = section(logs, copy=full_logs(), copy_clock=at(0))
        self.assertEqual(p["missing"], ["The refusal log is missing on the pod (agent-harness/guard.jsonl). Not measured there: refusals by code guardrails."])
        self.assertEqual(rail(p, "apply")["caught"]["this"], pw.cell(1, note="omarchy only"))
        self.assertIn("1, omarchy only", pw.render(p))                         # logged ways past it

    def test_no_copy_at_all_is_not_zero(self):
        p, html = section({}, copy={})
        self.assertEqual(change(p, "PRs merged by land")["this"]["gap"], "the landing log is missing on the pod; the landing log is not copied from omarchy")
        self.assertIn("The logs of omarchy have no clock", html)

    def test_an_old_copy_is_said_and_a_quiet_log_is_not_called_old(self):
        for clock, alarm in ((at(1, -719), False), (at(1, -721), True), (at(5), True)):
            p, html = section(full_logs(), copy=full_logs(), copy_clock=clock)
            self.assertEqual([a for _, a in p["clocks"]], [False, alarm], clock)
        self.assertIn("The logs of omarchy are old: the newest row is from 5 days ago.", html)
        p, html = section(full_logs(), copy={**full_logs(), "public": [public(at(20), "pass")]}, copy_clock=at(0))
        self.assertNotIn("Logs this page could not read, or that are old", html)
        self.assertIn("The public-text log. the pod: last row 24 h ago, omarchy: last row 20 days ago", html)
        self.assertEqual(rail(p, pw.PUBLIC)["caught"]["this"]["note"], "the pod only")

    def test_a_clock_with_a_cut_off_last_line_uses_the_line_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "clock.jsonl"
            path.write_text(json.dumps({"utc": at(1)}) + "\n" + '{"utc": "2026-11-1')
            self.assertEqual(pw.last_time(path), NOW - timedelta(days=1))
            path.write_text("")
            self.assertIsNone(pw.last_time(path))

    def test_a_rule_is_off_only_when_every_machine_switched_it_off(self):
        self.assertFalse(rail(section(full_logs(), copy={"models": [check(at(3), "stop", "unlinked-report", "refused")]})[0], "unlinked-report")["off"])

    def test_the_copy_is_skipped_only_on_omarchy_and_only_by_default(self):
        with mock.patch.dict(os.environ, {"STEWARD_HOSTNAME": "omarchy"}):
            self.assertEqual([m.name for m in pw.machines("/own")], ["omarchy"])
            self.assertEqual([(m.name, m.root) for m in pw.machines("/own", "/copy")], [("the pod", "/own"), ("omarchy", "/copy")])
        with mock.patch.dict(os.environ, {"STEWARD_HOSTNAME": "agent-host", "HOME": "/h"}):
            self.assertEqual([(m.name, m.root, m.copied) for m in pw.machines("/own")], [("the pod", "/own", False), ("omarchy", "/h/omarchy-state", True)])


@unittest.skipUnless(sys.platform.startswith("linux"), "the report is installed on Linux only")
class CommandTest(unittest.TestCase):
    """The installed layout under a scratch home, through the real command. No finding needs a class, so no model is called."""

    def run_command(self, home):
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "STEWARD_HOSTNAME": "agent-host"}
        return subprocess.run(["sh", str(home / ".local/bin/mistakes-report"), "--no-publish"], env=env, capture_output=True, text=True, timeout=60)

    def test_the_command_writes_the_section_and_a_run_record(self):
        import shutil
        with tempfile.TemporaryDirectory() as tmp:
            home, share = Path(tmp), Path(tmp) / ".local/share"
            (home / ".local/bin").mkdir(parents=True)
            shutil.copy(REPO / "dot_local/bin/executable_mistakes-report", home / ".local/bin/mistakes-report")
            shutil.copytree(REPORT, share / "mistakes-report", ignore=shutil.ignore_patterns("__pycache__"))
            reader = share / "agent-harness/workflow_clients/fleet_sources.py"
            reader.parent.mkdir(parents=True)
            shutil.copy(REPO / "dot_local/share/agent-harness/workflow_clients/fleet_sources.py", reader)
            now = datetime.now(timezone.utc)
            stamp = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
            state = home / ".local/state"
            write_logs(state, {"land": [land(stamp(50), "load", "ok", "r1", 7), land(stamp(40), "review", "written", "r1", 7, pr=7), land(stamp(30), "result", "merged", "r1", 7)]})
            write_logs(home / "omarchy-state", {"models": [check(stamp(400), "stop", "unlinked-report", "refused")]}, stamp(420))
            done = self.run_command(home)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            text = htmllib.unescape(re.sub(r"<[^>]+>", " ", (state / "mistakes-report/page.html").read_text()))
            self.assertIn("20 min", text)
            self.assertIn("The logs of omarchy run up to 7 h ago.", text)
            self.assertRegex(text, r"unlinked-report\s+1\s+omarchy only")
            self.assertIn("The refusal log is not copied from omarchy (agent-harness/guard.jsonl).", text)
            record = json.loads((state / "mistakes-report/runs.jsonl").read_text())
            self.assertEqual((len(record["logs_missing"]), len(record["logs_old"]), record["removal_proposals"]), (9, 1, []))      # 4 on each machine and the review log; the pod has no clock

            reader.unlink()                                   # a machine without the shared reader says so and still writes the page
            self.assertEqual(self.run_command(home).returncode, 0)
            self.assertIn("the shared reader fleet_sources.py is not installed", (state / "mistakes-report/page.html").read_text())


if __name__ == "__main__":
    unittest.main()
